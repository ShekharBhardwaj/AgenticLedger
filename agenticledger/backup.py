"""`agenticledger backup` and `agenticledger restore`: one file that proves it holds every record.

A backup is a copy of the SQLite database with a list of its own contents inside: each table, how
many rows it has, and a digest of them. Every backup is opened as a ledger before it is called
done, and a restore is compared with the same list, so neither ever succeeds on trust.
"""
import asyncio
import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import uuid
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

CONTENTS = "agenticledger_backup"


class Refused(Exception):
    """Said to the person as it is."""


def _version():
    try:
        return version("agentic-ledger")
    except PackageNotFoundError:
        return "an unpackaged version"


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _open(path):
    # Read only, and never created by looking at it.
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def contents(path):
    """{table: (rows, digest)} for every table of a database."""
    found = {}
    with contextlib.closing(_open(path)) as db:
        db.text_factory = bytes     # compared as stored, whether or not it is valid text
        names = [n.decode() for (n,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for name in names:
            if name == CONTENTS:
                continue
            digest, rows = hashlib.sha256(), 0
            digest.update(repr([c[1] for c in db.execute(f"PRAGMA table_info({_quoted(name)})")]).encode())
            for row in db.execute(f"SELECT * FROM {_quoted(name)}"):
                digest.update(repr(row).encode())
                rows += 1
            found[name] = (rows, digest.hexdigest())
    return found


def _copy(source, target):
    """SQLite's own online copy: one consistent moment, also while a ledger is writing."""
    with contextlib.closing(_open(source)) as old, contextlib.closing(sqlite3.connect(target)) as new:
        old.backup(new)


def _private_file(folder):
    # Made readable by its owner only, before any record is in it.
    handle, name = tempfile.mkstemp(prefix=".ledger-", suffix=".partial", dir=folder)
    os.close(handle)
    return Path(name)


def _clear(path):
    for end in ("", "-journal", "-wal", "-shm"):
        Path(f"{path}{end}").unlink(missing_ok=True)


def _settle(path):
    """Have the disk hold it before anything relies on it."""
    with open(path, "rb+") as file:
        os.fsync(file.fileno())


def read_list(path):
    """(when, version, {table: (rows, digest)}) as written into a backup."""
    if not Path(path).is_file():
        raise Refused(f"There is no file at {path}.")
    try:
        with contextlib.closing(_open(path)) as db:
            rows = db.execute(f"SELECT name, rows, digest FROM {CONTENTS}").fetchall()
    except sqlite3.DatabaseError:
        raise Refused(f"{path} is not a backup made by `agenticledger backup`, or it is damaged.") from None
    listed = {name: (count, digest) for name, count, digest in rows}
    made = listed.pop("", None)
    if made is None:
        raise Refused(f"{path} is not complete.")
    return made[0], made[1], listed


def _compare(path, listed):
    """Raise unless the file holds exactly what the list says."""
    try:
        with contextlib.closing(_open(path)) as db:
            health = db.execute("PRAGMA integrity_check").fetchone()[0]
        found = contents(path) if health == "ok" else {}
    except sqlite3.DatabaseError:
        health, found = "unreadable", {}
    if health != "ok":
        raise Refused(f"{path} is damaged. SQLite says: {health}")
    wrong = sorted(name for name in listed.keys() | found.keys() if listed.get(name) != found.get(name))
    if wrong:
        raise Refused(f"{path} does not hold what was backed up. Different: {', '.join(wrong)}")


async def _as_a_ledger(path):
    """Open it the way the ledger does and read it back. Returns what to say about the audit trail."""
    from .proxy.auth import secret_env
    from .proxy.store import Store
    key = secret_env("AGENTICLEDGER_AUDIT_HMAC_KEY")
    store = await Store.connect(f"sqlite:///{path}")
    try:
        store.audit_hmac_key = key
        rows = await store.audit_rows_ascending()
        keyed = any((r.get("row_hash") or "").startswith("hmac-") for r in rows)
        if keyed and not key:
            return "not checked, because AGENTICLEDGER_AUDIT_HMAC_KEY is not set here"
        result = await store.verify_audit_chain()
    finally:
        await store.close()
    if not result["ok"]:
        return f"BROKEN at entry {result['first_break']['seq']}. The database already had this"
    return f"unbroken, {result['checked']:,} entries"


def prove(path):
    """Restore a backup into a throwaway folder and start from it. The backup itself is not touched."""
    made, by, listed = read_list(path)
    _compare(path, listed)
    with tempfile.TemporaryDirectory(prefix="ledger-check-") as folder:
        trial = Path(folder) / "trial.db"
        _unpack(path, trial, listed)
        audit = asyncio.run(_as_a_ledger(trial))
    return made, by, listed, audit


def _unpack(path, target, listed):
    """The database inside a backup, without the list, compared once more."""
    _copy(path, target)
    with contextlib.closing(sqlite3.connect(target)) as db:
        db.execute(f"DROP TABLE {CONTENTS}")
        db.commit()
    _compare(target, listed)


def back_up(source, target):
    """Write a backup of `source` at `target`, and return what proving it showed."""
    source, target = Path(source), Path(target)
    if not source.is_file():
        raise Refused(f"There is no database at {source}.")
    if target.exists():
        raise Refused(f"{target} already exists. A backup never replaces a file.")
    if not target.parent.is_dir():
        raise Refused(f"There is no folder {target.parent}.")
    draft = _private_file(target.parent)
    try:
        _copy(source, draft)
        listed = contents(draft)
        with contextlib.closing(sqlite3.connect(draft)) as db:
            db.execute(f"CREATE TABLE {CONTENTS} (name TEXT PRIMARY KEY, rows, digest TEXT)")
            db.executemany(f"INSERT INTO {CONTENTS} VALUES (?,?,?)",
                           [("", time.time(), _version()), *((n, r, d) for n, (r, d) in listed.items())])
            db.commit()
        proof = prove(draft)
        _settle(draft)
        try:
            os.link(draft, target)      # unlike a rename, this cannot replace a file made meanwhile
        except FileExistsError:
            raise Refused(f"{target} already exists. A backup never replaces a file.") from None
        except OSError:                 # a disk without hard links
            os.rename(draft, target)
        return proof
    except sqlite3.Error as error:
        raise Refused(f"The backup was not made: {error}") from None
    finally:
        _clear(draft)


async def _since(old, made):
    """What was taken away after the backup: people removed, keys ended, users and sessions erased."""
    from .proxy.store import Store
    store = await Store.connect(f"sqlite:///{old}")     # a copy, brought up to date like any ledger
    await store.close()
    with contextlib.closing(_open(old)) as db:
        def ask(sql):
            return db.execute(sql, (made,)).fetchall()
        return (ask("SELECT id, removed_at FROM people WHERE removed_at >= ?"),
                ask("SELECT token_id, revoked_at FROM api_tokens WHERE revoked_at >= ?"),
                [t for (t,) in ask("SELECT DISTINCT target FROM audit_log WHERE action='erase_user' AND timestamp >= ?")],
                [t for (t,) in ask("SELECT DISTINCT target FROM audit_log WHERE action='delete_session' AND timestamp >= ?")],
                ask("SELECT id, role, projects FROM people WHERE id IN "
                    "(SELECT target FROM audit_log WHERE action='person_access' AND timestamp >= ?)"))


async def _carry(draft, path, made, listed, gone):
    """A restore must not bring back access or records that were taken away since."""
    from .proxy.auth import secret_env
    from .proxy.store import Store
    people, keys, erased, sessions, access = gone
    store = await Store.connect(f"sqlite:///{draft}")
    try:
        store.audit_hmac_key = secret_env("AGENTICLEDGER_AUDIT_HMAC_KEY")
        done = {"people": 0, "keys": 0, "erased": 0}
        for person, when in people:
            if await store.get_person(person):
                await store.remove_person(person, when)
                done["people"] += 1
        for person, role, projects in access:
            await store.set_access(person, role, json.loads(projects) if projects else None)
        for invite in await store.list_invites():       # a link used since would work a second time
            await store.end_invite(invite["id"], time.time())
        for key, when in keys:
            done["keys"] += await store.revoke_token(key, when)
        for user in erased:
            done["erased"] += any((await store.delete_user_records(user)).values())
        for session in sessions:
            done["erased"] += any((await store.delete_sessions([session])).values())
        await store.add_audit({
            "id": str(uuid.uuid4()), "timestamp": time.time(), "actor_role": "admin", "actor_source": "command",
            "actor": "command line", "action": "restore_backup", "target": Path(path).name, "client": None,
            "details": f"backup of {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(made))}; "
                       f"{sum(rows for rows, _ in listed.values())} rows; applied again since then: "
                       f"{done['people']} people removed, {done['keys']} keys ended, {done['erased']} users or sessions erased"})
        return done
    finally:
        await store.close()


def restore(path, target, *, replace=False):
    """Put a backup in place. The database it replaces is kept beside it."""
    target = Path(target)
    made, by, listed, audit = prove(path)
    if target.exists() and not replace:
        raise Refused(f"{target} already holds a ledger. Add --replace to put the backup in its place. "
                      "The present one is kept beside it.")
    target.parent.mkdir(parents=True, exist_ok=True)
    draft, old, gone, aside = _private_file(target.parent), _private_file(target.parent), ((), (), (), (), ()), None
    try:
        _unpack(path, draft, listed)
        if target.exists():
            try:
                _copy(target, old)
                gone = asyncio.run(_since(old, made))
            except Exception:       # a damaged ledger is a good reason to restore one
                gone = None
        done = asyncio.run(_carry(draft, path, made, listed, gone or ((), (), (), (), ())))
        _settle(draft)
        if target.exists():
            aside = target.with_name(f"{target.name}.before-restore-{time.strftime('%Y%m%d-%H%M%S')}")
            if aside.exists():
                raise Refused(f"{aside} already exists. Try again in a second.")
            for end in ("-journal", "-wal", "-shm", ""):    # what SQLite keeps beside it belongs to it
                if Path(f"{target}{end}").exists():
                    os.rename(f"{target}{end}", f"{aside}{end}")
        os.rename(draft, target)
        return {"made": made, "version": by, "listed": listed, "audit": audit, "aside": aside,
                "again": None if gone is None else done}
    except sqlite3.Error as error:
        raise Refused(f"Nothing was restored: {error}") from None
    finally:
        _clear(draft)
        _clear(old)


def _sqlite_file(dsn):
    if not dsn.startswith("sqlite:///"):
        raise Refused("This ledger keeps its records in PostgreSQL. Use pg_dump and pg_restore: "
                      "see \"Test a restore before upgrading\" in docs/deployment.md.")
    return Path(dsn.split("sqlite:///", 1)[1])


def _describe(listed):
    rows = {name: count for name, (count, _) in listed.items()}
    return (f"{sum(rows.values()):,} rows in {len(rows)} tables "
            f"({rows.get('llm_calls', 0):,} model calls, {rows.get('audit_log', 0):,} audit entries)")


def command(args):
    from .mcp_stdio import _dsn
    try:
        if args.subcommand == "backup" and args.check:
            made, by, listed, audit = prove(args.check)
            print(f"This backup restores. Every record matches: {_describe(listed)}.")
            print(f"  made:         {time.strftime('%Y-%m-%d %H:%M', time.localtime(made))} by version {by}")
            print(f"  audit trail:  {audit}")
            return 0
        if args.subcommand == "backup":
            source = _sqlite_file(_dsn(args.name))
            target = Path(args.file or time.strftime("ledger-%Y%m%d-%H%M%S.backup"))
            _, _, listed, audit = back_up(source, target)
            print(f"Backed up to {target.resolve()}")
            print(f"  from:         {source}")
            print(f"  proved:       restored to a temporary folder and compared, {_describe(listed)}")
            print(f"  audit trail:  {audit}")
            print("It holds everything the ledger recorded, so keep it private. "
                  "Your settings file and keys are not in it.")
            return 0
        if args.to:
            target = Path(args.to)
            if target.exists():
                raise Refused(f"{target} already exists. Name a new file.")
        else:
            target = _sqlite_file(_dsn(args.name))
            from . import service
            if service._alive(service._read_pid()) or service._health(service.effective_port()):
                raise Refused("The ledger is running. Stop it first: agenticledger stop"
                              + (f" --name {args.name}" if args.name else ""))
        done = restore(args.file, target, replace=args.replace)
        print(f"Restored to {target}. Every record matches the backup: {_describe(done['listed'])}.")
        print(f"  audit trail:  {done['audit']}")
        if done["aside"]:
            print(f"  before this:  kept at {done['aside']}")
            again = done["again"]
            if again is None:
                print("  CHECK THIS:   the earlier database could not be read, so people removed, keys ended and "
                      "records erased after the backup may be back.")
            elif any(again.values()):
                print(f"  since then:   {again['people']} people removed, {again['keys']} keys ended and "
                      f"{again['erased']} users or sessions erased after the backup stay that way")
        else:
            print("  CHECK THIS:   people removed, keys ended and records erased after the backup was made "
                  "are back. Remove them again.")
        return 0
    except (Refused, ValueError, OSError) as error:
        print(f"error: {error}")
        return 1

"""Check that a ledger written by an older release keeps every record under this one.

    git archive v0.18.0 | tar -x -C /tmp/old
    python scripts/upgrade_check.py /tmp/old

Fills a made-up SQLite ledger with the older release, opens a copy with this one,
and compares every row of every table. Then goes back to the older release, as
someone would after a bad upgrade. Models are simulated and nothing leaves this machine.
"""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from live_test import ADMIN, CLAUDE, OPENAI, Gate, Ledger, Purse, http  # noqa: E402

KEYS = {}      # no managed routes: 0.18.0 does not know every setting of one
READS = ("/api/sessions?limit=200", "/api/runs?limit=200", "/api/tokens", "/api/projects", "/session/smoke-loop-s3",
         "/api/traces/smoke-loop-s3/steps", "/api/sessions/tool-gateway-s1/gateway-calls", "/api/sessions/upgrade/tools",
         "/api/replay/jobs/delivery", "/api/search?q=smoke")


def rows(file):
    """Every table as a list of rows, each a set of column and value pairs."""
    with sqlite3.connect(file) as db:
        db.row_factory = sqlite3.Row
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {n: [dict(r) for r in db.execute(f'SELECT * FROM "{n}"')] for n in names}


def lost(before, after):
    """Rows of the older ledger that are missing or changed. A new column is no change."""
    found = {}
    for table, old in before.items():
        columns = list(old[0]) if old else []
        now = {repr([r.get(c) for c in columns]) for r in after.get(table, [])}
        gone = [r for r in old if repr(list(r.values())) not in now]
        if gone or table not in after:
            found[table] = gone[:2]
    return found


def call(ledger, token, session):
    status, _, raw = http(ledger.url + "/v1/chat/completions", {
        "model": OPENAI, "max_completion_tokens": 50, "messages": [{"role": "user", "content": "order 7332"}]},
        {"authorization": "Bearer simulated-key-1", "x-agenticledger-ingest-key": token, "x-agenticledger-session-id": session})
    return status, raw


def get(ledger, path, token=None):
    status, _, raw = http(ledger.url + path, headers={"x-agenticledger-api-key": token} if token else ADMIN)
    return status, json.loads(raw)


def main(old):
    failed, gate = [], Gate(Purse(1.0), True)

    def check(claim, held, shown=""):
        print(f"{'ok ' if held else 'NOT'}  {claim}" + (f"\n       {str(shown)[:1500]}" if not held else ""))
        if not held:
            failed.append(claim)

    with tempfile.TemporaryDirectory() as folder:
        first, second = Path(folder, "old"), Path(folder, "new")
        first.mkdir()
        file = first / "ledger.db"
        subprocess.run([sys.executable, str(old / "scripts/seed_smoke_ledger.py"), str(file)], check=True, capture_output=True)
        with Ledger(str(first), gate, KEYS, root=old) as ledger:
            made = {}
            for role, more in (("viewer", {}), ("ingest", {"budget_daily": 5, "models": [OPENAI, CLAUDE]})):
                _, _, raw = http(ledger.url + "/api/tokens", {"name": "Team " + role, "role": role, **more}, ADMIN)
                made[role] = json.loads(raw)["token"]
            http(ledger.url + "/api/projects", {"name": "Shop"}, ADMIN)
            for _ in range(3):
                check("The older release records calls.", call(ledger, made["ingest"], "upgrade")[0] == 200)
            before = {path: get(ledger, path) for path in READS}
        held = rows(file)
        print(f"     {sum(map(len, held.values()))} rows in {sum(bool(r) for r in held.values())} tables that hold any")

        shutil.copytree(first, second)
        copy = second / "ledger.db"
        with Ledger(str(second), gate, KEYS) as ledger:
            after = {path: get(ledger, path) for path in READS}
            check("Every page of data reads as before.", all(after[p][0] == before[p][0] for p in READS),
                  {p: (before[p][0], after[p][0]) for p in READS})
            check("The sessions are the same ones.", [s["session_id"] for s in _list(after[READS[0]][1])]
                  == [s["session_id"] for s in _list(before[READS[0]][1])], after[READS[0]])
            check("A person's token still works.", get(ledger, "/api/sessions", made["viewer"])[0] == 200)
            check("A team's key still works.", call(ledger, made["ingest"], "upgrade")[0] == 200)
            status, chain = get(ledger, "/api/audit/verify")
            check("The audit chain still verifies.", status == 200 and (chain.get("ok") or chain.get("valid")), chain)
        now = rows(copy)
        # Counters move because calls were made. Records do not.
        moving = {t for t in held if t.startswith("governance") or t in ("api_tokens", "meta")}
        check("No record is missing or changed.", not (gone := lost({t: r for t, r in held.items() if t not in moving}, now)), gone)
        check("Keys and settings are all there.", all(len(now[t]) >= len(held[t]) for t in moving),
              {t: (len(held[t]), len(now[t])) for t in moving})
        print("     new tables:", ", ".join(sorted(set(now) - set(held))) or "none")
        print("     counted only:", ", ".join(sorted(t for t in moving if held[t])) or "none")

        with Ledger(str(second), gate, KEYS, root=old) as ledger:
            check("The older release still opens the upgraded ledger.", get(ledger, READS[0])[0] == 200)
            check("It still records calls there.", call(ledger, made["ingest"], "upgrade")[0] == 200)
        check("Going back loses nothing.", not (gone := lost({t: r for t, r in now.items() if t not in moving}, rows(copy))), gone)
    print("Every check passed." if not failed else "Not passed: " + "; ".join(failed))
    return 1 if failed else 0


def _list(answer):
    return answer if isinstance(answer, list) else answer.get("sessions") or answer.get("items") or []


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.exit(main(Path(sys.argv[1]).resolve()))

# Set up a ledger for a team

One server, one address, and each person under their own name. This takes one
machine that everyone can reach, a domain name for it, and
[Caddy](https://caddyserver.com/) for https.

When you are done:

- each person signs in as themself and sees their own work and their projects;
- a call is recorded under the person whose key made it, whatever the call says;
- removing a person ends everything of theirs at once;
- a backup is made and proved.

## 1. Two keys

The first is yours, for inviting the first people. The second closes the relay
to anyone without a key. Nobody needs to be given it.

```bash
mkdir -p ~/.agenticledger && cd ~/.agenticledger && umask 077 && openssl rand -hex 32 > admin.key && openssl rand -hex 32 > ingest.key
```

## 2. Settings

Put this in `~/.agenticledger/config.toml`:

```toml
[keys]
api_key_file = "~/.agenticledger/admin.key"
ingest_key_file = "~/.agenticledger/ingest.key"

[auth]
personal_keys = "on"        # people make keys for their own agents
members_see = "own"         # and see only their own work and their projects

[alerts]
public_url = "https://ledger.example.com"
```

To have people sign in with a Google, GitHub or company account, add that now.
See [signing in](../README.md#without-a-company-sign-in-invites-google-and-github).
Without it, an invite link signs a person in by itself.

## 3. A secure address

The ledger listens on its own machine only, and Caddy brings people to it. In
the Caddyfile:

```
ledger.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

```bash
agenticledger start
```

Open `https://ledger.example.com/app`. It asks for a key. Paste the one from
`admin.key`. If it opens without asking, stop and check the settings: the keys
are not in effect.

## 4. Invite people

Under **Settings → People and keys**, make an invite for yourself first, as an
administrator, and open it. From then on you are a person here too, and
`admin.key` can stay in its file.

Then invite the others. Give each a role, and the projects they share. Send
each link privately, to that person only.

## 5. Connect the agents

Each person opens **People and keys**, makes a key, and copies the lines shown
there into Claude Code or Codex. For tools, see
[connecting by signing in](agent-governance.md#by-signing-in).

Work done before a person had their own key belongs to nobody, and only
administrators and people with that project see it.

## 6. Check it

- Ask two people to open each other's trace by its address. It must read as
  not found.
- Remove a test person. Their next call must be refused.

```bash
agenticledger backup
```

It says that the backup was proved. Copy the file to another machine, with your
settings and the two keys. Run this every day, for example from cron, and see
[restoring](deployment.md#test-a-restore-before-upgrading).

## When someone leaves

**People and keys → Remove**. If they signed in through a company account,
remove them here as well: the ledger is not told when an account there is closed.

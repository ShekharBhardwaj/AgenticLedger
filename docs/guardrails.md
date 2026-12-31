# Guardrails

A coding agent that reads a file sends what it read to the model provider,
keys included. Guardrails replace each secret with a stand-in before the
call leaves your machine, and put the real value back in the answer. The
provider sees `AGL_API_KEY_9f3a2c1b7d04`. The agent sees the key, so the
command or edit the model wrote with it still works.

They are off until you configure them.

```toml
[guardrails]
mode = "enforce"
```

Restart the ledger. **Settings → Agent permissions** then shows what is on
and what was found since the start. `GET /api/guardrails` returns the same.
In containers, set `AGENTICLEDGER_GUARDRAILS` to the table as JSON.

Not sure what it would touch? Use `mode = "observe"` first. It counts and
audits what it would have done and changes nothing.

## Settings

| Setting | Values | Default |
|---|---|---|
| `mode` | `enforce`, `observe`, `off` | `enforce` once the section exists |
| `sensitive` | `mask`, `block` (refuse the call), `allow` | `mask` |
| `categories` | `api_key`, `private_key`, `credit_card`, `ssn`, `email`, `ip` | the first four |
| `patterns` | your own: `{ customer_id = "CUST-[0-9]{6}" }` | none |
| `restore` | put real values back in answers | `true` |
| `deny` | terms that must never go out. The call is refused | none |
| `tool_results` | what tool servers answer: `mask`, `block`, `allow` | `mask` |
| `tool_arguments` | what agents send to tools: `allow`, `block` | `allow` |
| `injection` | text in a tool's answer that gives the model orders: `flag`, `block`, `off` | `flag` |

## How stand-ins work

- The same secret always gets the same stand-in while the ledger runs, so
  the provider's prompt cache keeps working. Set
  `AGENTICLEDGER_GUARDRAIL_KEY` to a long random value to keep them the
  same across restarts and replicas.
- Nothing is written to disk. An agent usually sends its whole conversation
  with each call, so the secret and its stand-in are in the same request.
- When the provider keeps the conversation instead (`previous_response_id`
  or `conversation` in OpenAI's Responses API), the ledger remembers its
  stand-ins in memory, for the same credentials only. A restart or another
  replica forgets them, and the agent then sees the stand-in.
- Streamed answers are restored as they arrive, also when a stand-in is
  split across several events and inside the arguments of a tool call.
- Secrets masked in the answer of a tool server are not put back. The model
  sees the stand-in and so does the agent.

## What it does not do

- It recognises patterns. A password with no recognisable shape passes.
  Add a pattern for the shapes you use.
- Images, audio and uploaded files are not looked at.
- Batches, embeddings and other JSON calls are masked on the way out. The
  results of a batch keep the stand-ins.
- A compressed request cannot be read, so with guardrails on it is refused.
- Bedrock's binary streams are masked on the way out. The stand-in is not
  replaced in the streamed answer. Ordinary Bedrock answers are.
- Detecting text that gives the model orders is a heuristic. It misses
  some and flags some innocent text.
- What the ledger itself stores follows its own
  [capture and redaction settings](../README.md#what-gets-captured).

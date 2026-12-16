# Agentic Ledger + LiteLLM

LiteLLM plays either role:

## LiteLLM as your gateway (ledger in front)

```bash
AGENTICLEDGER_HOST=127.0.0.1 AGENTICLEDGER_UPSTREAM_URL=http://127.0.0.1:4000 agenticledger start
```

Point OpenAI clients at `http://127.0.0.1:8000/v1` using your gateway key
and model name. The ledger records [supported requests](../../README.md#how-it-works)
sent through this proxy. Cost estimates depend on the usage data LiteLLM
forwards and the configured model prices.

## LiteLLM as a library

```python
import litellm
litellm.api_base = "http://localhost:8000/v1"
```

Either way the ledger's budgets and loop guards sit in the request path.

# Azure OpenAI

Azure speaks OpenAI's wire format under a deployment path, so the ledger
records it with zero code changes on the agent side. Three things differ
from plain OpenAI, and the ledger handles all three:

- Calls go to `openai/deployments/<deployment>/chat/completions`, so the
  path names your deployment, not a model.
- Request bodies usually carry no `model`; the real model id arrives in
  the response. The ledger prices each call from the response's model id,
  so a deployment called `prod-chat` running `gpt-4o` is billed as gpt-4o.
- Records wear their own `azure-openai` label, so Reports separate Azure
  spend from OpenAI spend.

## Setup

Set `AZURE_OPENAI_ENDPOINT` to your resource URL, then configure and
restart the proxy.

```bash
agenticledger config set proxy.upstream_url "${AZURE_OPENAI_ENDPOINT:?Set AZURE_OPENAI_ENDPOINT first}"
agenticledger stop && AGENTICLEDGER_HOST=127.0.0.1 agenticledger start
```

Set `AZURE_OPENAI_API_KEY`, `OPENAI_API_VERSION` and `AZURE_OPENAI_DEPLOYMENT`
in the client environment. Use a deployment that supports Chat Completions.
The following request uses your Azure account and may incur charges.

```python
import os

from openai import AzureOpenAI

client = AzureOpenAI(
    azure_endpoint="http://localhost:8000",   # the ledger
    api_key=os.environ["AZURE_OPENAI_API_KEY"],
    api_version=os.environ["OPENAI_API_VERSION"],
    default_headers={"x-agenticledger-session-id": "nightly-1"},
)
response = client.chat.completions.create(
    model=os.environ["AZURE_OPENAI_DEPLOYMENT"],
    messages=[{"role": "user", "content": "Reply with the word ready."}],
)
print(response.choices[0].message.content)
```

`agenticledger run` works unchanged: the runner's `/r/<run>/<iter>` tag
rides in front of the deployment path.

## If you forget the upstream

With no upstream configured, the ledger refuses Azure calls with a 502
naming the fix instead of forwarding them to api.openai.com and handing
back a baffling 404:

```
upstream_not_configured: Azure OpenAI calls need an explicit upstream ...
```

## Pricing

The ledger works out each call's cost from the OpenAI price pack. If your region
or contract differs, override rates with `AGENTICLEDGER_PRICING` (inline
JSON) or `AGENTICLEDGER_PRICING_FILE`. See [pricing](../pricing.md).

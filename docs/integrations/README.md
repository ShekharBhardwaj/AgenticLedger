# Integrations

Start with the [quick start](../../README.md#quick-start). The default proxy
routes OpenAI and Anthropic requests side by side. For another provider or a
gateway, set `AGENTICLEDGER_UPSTREAM_URL` on the proxy process and restart it.
The value overrides `upstream_url` under `[proxy]` in the
[configuration file](../../README.md#configuration).

- **Base URL**: route supported model requests through the ledger for
  prompt and tool capture, usage estimates, budgets and loop guards.
- **OTLP**: export trace metadata such as model, token counts and latency.
  The ledger can record these spans without seeing the request bodies.

- **Tool gateway**: point the agent's MCP client at
  `/agents/mcp/{server}` with the agent's own credential. The ledger
  allows or refuses each tool call and records it. It is built for any client that
  speaks MCP over HTTP and has been checked with Claude Code and Codex CLI. See [agent governance](../agent-governance.md#connect-a-tool-client).

| Framework | Style | Guide |
|---|---|---|
| Claude Code | base URL (+ OTel logs for the on-machine audit trail), tools through the tool gateway | [claude-code.md](claude-code.md) |
| Codex CLI | base URL or OTel, tools through the tool gateway | [codex-cli.md](codex-cli.md) |
| opencode | base URL | [opencode.md](opencode.md) |
| OpenClaw | base URL (provider override) | [openclaw.md](openclaw.md) |
| BMAD-METHOD | rides its host tool; personas auto-detected | [bmad.md](bmad.md) |
| LangGraph / LangChain | client base_url | [langgraph.md](langgraph.md) |
| CrewAI | client base_url | [crewai.md](crewai.md) |
| OpenAI Agents SDK | client base_url | [openai-agents.md](openai-agents.md) |
| Gemini CLI | OTLP | [gemini-cli.md](gemini-cli.md) |
| AutoGen / AG2 | base_url or OTLP | [autogen.md](autogen.md) |
| Pydantic AI | base_url or OTLP | [pydantic-ai.md](pydantic-ai.md) |
| Vercel AI SDK | OTLP (or provider baseURL) | [vercel-ai-sdk.md](vercel-ai-sdk.md) |
| LiteLLM | upstream gateway or library base_url | [litellm.md](litellm.md) |
| Azure OpenAI | library azure_endpoint | [azure-openai.md](azure-openai.md) |
| AWS Bedrock | direct InvokeModel capture (the ledger signs with its own AWS credentials), or via gateway | [bedrock.md](bedrock.md) |
| OpenRouter | upstream gateway | [openrouter.md](openrouter.md) |
| LM Studio | local upstream (fully offline stack) | [lm-studio.md](lm-studio.md) |

## OTLP protocol note

The ledger accepts both OTLP/HTTP encodings on `/v1/traces` and `/v1/logs`:
**JSON** always, and **protobuf** when installed with the `[otel]` extra
(`pip install "agentic-ledger[otel]"` - the Docker image includes it).
That covers JavaScript tools (JSON) and Python SDKs (protobuf) directly.
Exporters speaking **gRPC** should switch to HTTP
(`OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`), or bridge through a minimal
OpenTelemetry Collector:

```yaml
receivers:
  otlp:
    protocols:
      grpc:
      http:
exporters:
  otlphttp:
    endpoint: http://localhost:8000
    encoding: json
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [otlphttp]
    logs:
      receivers: [otlp]
      exporters: [otlphttp]
```

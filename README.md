# Kitefin

**Kitefin** is a standalone, self-hosted, AI-powered autonomous browser automation and structured web extraction library. Automate any website using natural language, enforce strict JSON `output_schema` contracts, stream live SSE progress, reuse authenticated browser profiles, and inject credentials securely from an isolated vault — in-process as a Python SDK or over HTTP via its built-in REST + SSE server.

## Capabilities

- **Execution Modes**:
  - **Sync** (`engine.run` / `POST /v1/automation/run`) — blocking run returning the final `RunRecord`
  - **Async** (`engine.run_async` / `POST /v1/automation/run-async`) — returns `run_id` immediately
  - **Batch** (`engine.run_batch` / `POST /v1/automation/run-batch`) — launch 1–100 concurrent runs in one call with shared `output_schema` and `profile_id`
  - **SSE Stream** (`engine.stream_run` / `POST /v1/automation/run-sse`) — live `STARTED`, `STREAMING_URL`, `PROGRESS`, `HEARTBEAT`, and `COMPLETE` events
- **Browser Runtime, Stealth & Resilience**:
  - Playwright Chromium runtime supporting `lite` and `stealth` anti-detection profiles (auto-discovers system Chrome/Edge if Playwright binaries aren't installed)
  - Live `data-kf-id` DOM tagging on visible interactive elements (clicks/types cleanly on complex React/Vue/Tailwind SPAs with zero `id`/`name` attributes)
  - Automatic JS `alert()`/`confirm()` dialog dismissal, common cookie-banner dismissal (`auto_dismiss_popups`), new-tab (`target="_blank"`) auto-switching, and optional heavy resource blocking (`block_heavy_resources`)
  - Bot-challenge detection with automatic `lite -> stealth` escalation (`auto_stealth_fallback`) and exponential-backoff navigation retries
  - Custom proxy routing (`ProxyConfig`) and SSRF/domain enforcement (`SecurityConfig`: `allow_private_networks`, `allowed_domains`, `blocked_domains`)
  - Reusable persistent session profiles (`ProfileStore` + `/v1/profiles`) persisting cookies and `localStorage` across runs
  - Graceful automatic fallback to an async HTTP + BeautifulSoup runtime when running browserless
- **Autonomous Multi-Step Agent**:
  - Observe -> Decide -> Act loop supporting `navigate`, `click`, `hover`, `type`, `select_option`, `press_key`, `wait_for_selector`, `scroll`, `go_back`, `wait`, `finish`, and `fail`
  - `default` (adaptive) and `strict` (fail-fast) modes, `max_steps` (1–500), `max_duration_seconds`, and optional multimodal vision (`use_vision`)
  - Markdown `<table>` distillation for structured tabular pages
  - Secure `CredentialVault` (`/v1/vault/items`): LLMs see only opaque `{{vault:<id>:<field>}}` tokens; secrets are resolved only at browser input time and domain-checked
- **Structured Output & Pluggable LLMs**:
  - Full `output_schema` validator (`type`, `properties`, `required`, `propertyOrdering`, `items`, `minItems`/`maxItems`, `enum`, `format`, `minimum`/`maximum`, `nullable`, `anyOf`, depth/size bounds), result validation, and automatic LLM JSON repair
  - Pluggable `LLMBackend` adapters (`OpenAICompatibleLLM`, `OllamaLLM`, `CallableLLM`, `MultiLLMBackend` with retries & failover, plus optional multimodal vision) and a domain-agnostic, schema-driven `HeuristicFallbackExtractor` when running without an LLM key
- **Observability, Video & Operations**:
  - Crash-safe SQLite-backed `RunStore` (`storage_dir`) with WAL mode, orphaned-run recovery on restart, cursor pagination (`GET /v1/runs`), batch lookup (`POST /v1/runs/batch`), idempotent single/batch cancellation, and TTL pruning (`POST /v1/runs/prune`)
  - Per-step `html`, `screenshots` (`url` | `base64` | `none`), `snapshots`, `elements`, and Playwright `.webm` run video recording (`GET /v1/runs/{id}/video`) + auto-refreshing live frame viewer (`GET /v1/runs/{id}/live`, `GET /v1/runs/{id}/latest-frame`)
  - Signed HTTPS lifecycle webhooks (`webhook_url`) with HMAC-SHA256 verification

## Installation

```bash
pip install -e .
# With browser and REST server extras:
pip install -e ".[all]"
```

## Quick Start

### Python SDK

```python
import asyncio
from kitefin import KitefinEngine, OpenAICompatibleLLM, RunRequest

async def main():
    engine = KitefinEngine(
        llm=OpenAICompatibleLLM(api_key="...", model="gpt-4o-mini"),
        max_concurrency=4,
    )
    record = await engine.run(
        RunRequest(
            url="https://example.com/pricing",
            goal="Extract all pricing tiers with name and monthly price.",
            output_schema={
                "type": "object",
                "properties": {
                    "plans": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "price": {"type": "number", "minimum": 0},
                            },
                            "required": ["name", "price"],
                        },
                    }
                },
                "required": ["plans"],
            },
        )
    )
    print(record.status, record.result)

asyncio.run(main())
```

### Self-Hosted Web Playground + REST/SSE Server

```bash
kitefin serve --host 0.0.0.0 --port 8100 --web-username admin --web-password "your-strong-password"
```

Open `http://localhost:8100/` to sign into the Kitefin Web Playground, enter any target URL and extraction goal, watch real Playwright Chromium screenshots and live SSE actions stream step by step, inspect structured results in Table or JSON view, and export `.json` or `.csv`.

### Minimum-Cost Azure Deployment (Scale-to-Zero)

Kitefin ships with a production `Dockerfile`, `deploy-azure.ps1`, and `.github/workflows/ci-cd.yml` configured for **Azure Container Apps (Consumption plan, `min-replicas: 0`)** so compute scales to zero when idle and every push to `main` automatically runs tests, builds the container in ACR, and updates the live deployment.

### CLI

```bash
kitefin run https://example.com "Extract the page title and summary"
kitefin profile create my-session
kitefin profile open <profile_id> https://example.com
```

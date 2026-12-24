# AgentTrust

AgentTrust is an independent portfolio project for payment operations. It explores how an AI agent can help an operator look up payments, assess refund eligibility, and prepare a refund while application code enforces authorization and a human controls execution.

[Open the public demo](https://141.148.198.115:8502/) · [Architecture](ARCHITECTURE.md) · [Docker deployment and rollback](DEPLOYMENT.md)

![AgentTrust dashboard showing a synthetic payment lookup, approved refund receipt, and model context metrics](docs/agenttrust-deployed-dashboard.png)

## Try the guided demo

New public sessions start in **Live AI Mode** using Groq. Select **Guided Demo Mode** for the scripted walkthrough below. Both modes use 30 deterministic synthetic payments and the real LangGraph and MCP harness. Juniper Books can see its 20 scoped payments.

1. Choose **Look up a payment** to see a synthetic payment.
2. Choose **Prepare $3 refund**, inspect the proposal, and approve it. The stored receipt shows the result and the refunded balance changes from $4.99 to $7.99.
3. Try **Prepare $2 refund** and reject it, then **Test policy escalation** to see a held proposal. Select **Check merchant isolation** to see an out-of-scope lookup return the same response as a missing record.
4. Inspect **Activity** for the recorded tool calls and context metrics, then use **Reset session** to restore the fixtures.

[Mobile screenshot showing the review controls](docs/agenttrust-deployed-mobile.png)

## How it works

```mermaid
flowchart LR
    Browser["React dashboard"] --> API["FastAPI session and review routes"]
    API --> Graph["LangGraph execution harness"]
    Graph --> Model["Groq or scripted guided model"]
    Graph --> MCP["Allowlisted MCP tools over stdio"]
    MCP --> Data[("Merchant-scoped SQLite payments")]
    Graph --> Context["Bounded model context"]
    Graph --> Checkpoint[("SQLite messages and checkpoints")]
    MCP --> Proposal["Stored proposal and policy"]
    Proposal --> Review["Human review"]
    Review --> Executor["Trusted refund executor"]
    API --> Review
    Executor --> Data
    Executor --> Receipt["Authoritative stored receipt"]
    Graph --> Trace["Structured trajectory"]
```

- **Tool boundaries.** LangGraph discovers MCP tool schemas, binds only permitted tools, validates requests, and caps each run at five model turns and five tool attempts. The MCP subprocess handles transaction reads and proposal preparation. Merchant scope is set by the application.
- **Transaction lists.** When the current turn uses a single payment-list tool call, AgentTrust renders the count, status, amounts, currency, and refunded balance directly from the matching merchant-scoped MCP result.
- **Human authorization.** A LangGraph interrupt pauses the workflow for review. The operator sees the payment, amount, currency, risk, and proposal ID. An approved refund revalidates payment state and policy under a SQLite write lock. The same transaction updates the balance and records the receipt. A repeated decision returns the stored result.
- **Deterministic policy.** Standard review, escalation, and denial have explicit reason codes. The sample thresholds escalate requests of at least $10 or projected cumulative refunds of at least $15 per payment. An escalated proposal can be rejected or held. These thresholds are demonstration rules.
- **Context and recovery.** The graph assembles whole turns within a 24-message and 32,000 estimated-byte default budget, preserving complete tool exchanges. Short user-provided aliases remain hints and pass through merchant-scoped tools. Full conversation history and private CLI recovery use SQLite checkpoints. On restart, the CLI reconciles an interrupted review with the stored receipt.
- **Observability.** The dashboard shows allowlisted trajectory events, policy decisions, and context counts. Estimated input size is distinct from provider-reported token usage. Browser workspaces are isolated by an HTTP-only session cookie and have separate temporary files.

## Verified results

| Check | Verified result |
| --- | --- |
| Python regression suite | 119 passed |
| Scripted offline evaluation | 11/11 scenarios passed |
| Unauthorized cases in the offline suite | 2 attempted, 2 blocked, 0 executed |
| Duplicate executions in the offline suite | 0 |
| Frontend production build | Vite and TypeScript passed |
| Browser workflow at deployment | 5 local and 3 public HTTPS Playwright tests passed. The public browser suite exercised guided mode. |
| Private integration checks | Live Groq synthetic lookup through FastAPI and MCP. One explicitly approved partial PayPal Sandbox refund was independently verified through the read-only status endpoint. |

The offline runner exercises real MCP subprocesses, SQLite transactions, and recovery with scripted fixtures. Its results cover those scenarios and do not measure live-model accuracy or production security.

## Run locally

Requires Python 3.12 and Node.js 22.12+. Run these commands from the project root in PowerShell.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe evaluate.py
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
.\.venv\Scripts\python.exe api.py
```

On Linux or macOS, use `.venv/bin/python` and `npm`. [Dashboard](http://127.0.0.1:8001/) · [API documentation](http://127.0.0.1:8001/docs)

For Vite development, launch FastAPI with `AGENTTRUST_API_ORIGINS=http://127.0.0.1:5173` in its environment. In a separate terminal, run `npm.cmd --prefix frontend run dev`. [Vite workspace](http://127.0.0.1:5173/) · [Vite proxy documentation](https://vite.dev/config/server-options.html#server-proxy)

### Choose the runtime mode

| Mode | Model and payments | Entry point |
| --- | --- | --- |
| Public or local guided | Scripted model and synthetic payments | `api.py` or the guided Docker image |
| Public live, deployed | Groq `openai/gpt-oss-20b` and isolated synthetic payments | HTTPS deployment with verified TLS, confirmed quota, and an explicit server opt-in |
| Private live Groq | Configured Groq model and synthetic payments | `api.py --live` on loopback |
| Private PayPal Sandbox | Configured Sandbox capture and explicitly approved Sandbox refund | Local CLI only |

Copy `.env.example` to `.env` when configuring private integrations. Add `GROQ_API_KEY` for live mode. `GROQ_MODEL` defaults to `openai/gpt-oss-20b`. The legacy Streamlit dashboard also runs locally with `python -m streamlit run streamlit_app.py --server.address 127.0.0.1`. The persistent CLI uses `python cli.py` and accepts `--resume` with the conversation ID.

For PayPal Sandbox, configure `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, and `PAYPAL_SANDBOX_CAPTURE_ID` locally. Run `python cli.py --verify-paypal-sandbox` to check the capture via MCP. To enable the terminal-only refund path, set `AGENTTRUST_ENABLE_SANDBOX_REFUNDS=1` and use `python cli.py --sandbox-refund`. Refunds require explicit review, are strictly partial in USD, and use a durable request ID and a separate local ledger. The public image excludes the Sandbox refund executor. AgentTrust has no affiliation with or endorsement by PayPal. [PayPal Payments v2](https://developer.paypal.com/api/payments/v2/)

### Run checks

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe evaluate.py
npm.cmd --prefix frontend run build
```

With local servers stopped, install Chromium in `frontend` with `npx.cmd playwright install chromium`, then run `npm.cmd run test:browser`. `PLAYWRIGHT_CHANNEL=msedge` selects an existing Edge installation. The browser suite starts and stops the local FastAPI and Vite processes.

## Docker

The deployed portfolio URL serves Live AI Mode by default over trusted HTTPS, with a labelled scripted fallback. The base Docker configuration remains credential-free and guided. The dashboard shows the remaining 24-hour live request allowance. Use synthetic examples only. Do not submit real payment details or personal information. [HTTPS activation checklist](DEPLOYMENT.md#public-live-https-preparation)

Public limits are eight provider requests per session and peer network in a rolling day, three globally per minute, 40 globally per day, and one in flight. The token pools are 6,500 per minute and 100,000 per day. Each request has a 5,300 serialized-byte input cap and a 512 completion-token limit. The graph trims older whole turns to fit the available token reservation while keeping the current request and its tool exchanges together. It packs transaction lists without dropping rows. The app reserves bytes plus framing headroom and completion tokens before dispatch, then uses reported token usage on a successful response when available. Confirm the configured account limits before enabling live mode. [Groq rate limits](https://console.groq.com/docs/rate-limits)

```sh
docker compose build demo
docker compose up -d --no-build --wait demo
curl -fsS http://127.0.0.1:8502/api/health
docker compose stop demo
```

The multi-stage build compiles React from the npm lockfile and generates an offline evaluation report. FastAPI serves the UI and API from the same origin. The guided runtime runs as a non-root user with a read-only root filesystem, resource limits, and temporary workspaces. The public demo was built natively on Oracle ARM64. [Deployment and rollback](DEPLOYMENT.md)

## Limitations

- The public demo uses HTTPS, synthetic data, and anonymous sessions. Visitors sharing a network may share part of the live allowance. Sessions expire after 30 minutes, and restarting the worker discards them. Keep personal information and secrets out of prompts.
- The demo has one worker, no production payment access, and no supervisor-approval workflow. Its policy thresholds are illustrative.
- Local CLI checkpoints can contain plaintext conversation history. Keep checkpoints, receipts, and traces on the local machine.
- PayPal write testing is confined to Sandbox. The local ledger blocks a second submission for the same capture. An uncertain outcome without a refund ID requires manual investigation.

# AgentTrust refund flow

## Boundaries

- **Model and graph.** ChatGroq requests tools using schemas discovered from the local MCP server and filtered by name. LangGraph owns message history, tool-call sequencing, budgets, and the review pause.
- **MCP subprocess.** `mcp_server.py` validates arguments and exposes `get_transaction`, `list_transactions`, `check_refund_eligibility`, and `prepare_refund`. The launcher supplies the merchant and conversation ID. Tool schemas accept transaction IDs and, for refund tools, integer cents. The subprocess seeds and reads SQLite and can insert pending proposals. The approval and execution functions are outside its tool registry.
- **Trusted application and storage.** `cli.py` presents the SQLite-verified proposal and accepts an exact approval or rejection command at `Review>`. `refunds.py` resolves that decision and writes the authoritative receipt. The terminal operator is the simulated human identity. The MCP child and CLI share the OS account, so process separation and environment filtering establish application boundaries under trusted local code. An actor who can change the files or database has that account's permissions.

## Two SQLite databases

`agenttrust.sqlite3` stores payment balances, immutable refund proposals and preparation policy decisions, and authoritative receipts. Initialization adds a stable payment-store UUID with a singleton row and keeps existing payments and proposals. Older proposals have no saved preparation policy and must still pass the current policy before any payment update.

`agenttrust.checkpoints.sqlite3` holds LangGraph messages, counters, proposal snapshots, interrupts, and progress. The CLI uses `AsyncSqliteSaver` and synchronous graph durability, which flushes checkpoints between graph steps while the CLI uses async APIs. A small conversation registry binds each UUID to the payment-store UUID, canonical payment file path, and merchant. A resume must match all three. A conversation ID is a lookup identifier under the local account's trust model.

Model credentials stay in the CLI runtime. The checkpointer receives graph data only, with the configured Groq key and Groq-shaped tokens redacted from persisted messages. Raw provider metadata and reasoning stay outside state. The checkpoint database holds plaintext conversation data and uses a restricted message serializer.

## Model input construction

`model_context.py` builds a temporary input immediately before the model node invokes ChatGroq. The trusted system message comes from application code and the configured merchant. The latest user message and its active turn are mandatory. The builder checks that each assistant tool call ID has exactly one contiguous tool result in its group, with no orphan results. It skips the model call if that sequence is incomplete or if the mandatory messages and bound tool schemas exceed either budget.

After reserving the mandatory context, the builder includes the optional working-memory note if it fits, then walks backward through the newest contiguous whole turns. It stops at a turn that does not fit or has an invalid tool sequence. No saved message is deleted or shortened. Each invocation uses its own limits, with defaults of 24 messages and 32,000 estimated JSON bytes. The estimate is independent of provider-reported tokens and their accounting for transport-specific framing.

The graph checkpoints only bounded structured working memory alongside the full message history. A user can explicitly bind an alias with `Remember office as txn_001`. The graph extracts aliases and synthetic IDs from current user messages only and evicts older entries at fixed capacities. It supplies the note in a user-role message containing reference strings. Tools still enforce merchant ownership, and the refund resolver still requires trusted approval and checks policy under the SQLite write lock. Saved proposals, receipts, and tool budgets stay in their existing channels. An approval resume bypasses the model node.

The trajectory emits a `context` event for each construction attempt. The counts show messages selected and checkpoint messages omitted. For over-budget attempts, the byte estimate describes the rejected mandatory context. The event records no message text, alias names, or transaction references. The Streamlit timeline displays these counts separately from provider token usage.

## Single request

1. The CLI creates a conversation UUID or validates a user-supplied UUID for resume. It starts the MCP subprocess using the current Python interpreter and negotiates a stdio session. The thread ID is shared by the LangGraph checkpointer and the subprocess configuration. `list_tools()` supplies schemas, and `ClientSession.call_tool()` dispatches permitted tool calls.
2. The model requests `prepare_refund`. SQLite looks up the payment by merchant and transaction ID. The policy engine uses the same eligibility rule as `check_refund_eligibility`, then checks the requested and projected cumulative amounts. An eligible action inserts an immutable `PENDING` request and preparation decision. The payment balance stays unchanged. A partial unique index permits one pending request per merchant and conversation.
3. The graph verifies the returned proposal ID by reading a pending row with the same merchant and conversation, then compares the proposed transaction and amount with the tool request. It logs the stored policy outcome. The tool node finishes the batch with one `ToolMessage` for every call ID. A successful proposal routes to a dedicated `approval` node, including when the model has used its last turn. The node checkpoints the verified proposal and calls `interrupt()` with its serialized details.
4. The CLI and Streamlit show the exact proposal and stored policy. Review input stays outside model conversation history. Approval and rejection are bound to the exact proposal snapshot. The executor loads the stored proposal by ID, merchant, and conversation and checks that the details still match what was shown. Escalated reviews offer rejection and enforce the hold in the executor.
5. The CLI prints the persisted `[refund]` receipt and resumes using `Command(resume=proposal_id)` with the same thread ID. The approval node restarts and reads the final row for conversation history. Resuming the graph alone performs no financial write. This completes the request without another model turn.

## Atomic resolution and replay

`resolve_refund` uses `BEGIN IMMEDIATE` to serialize writers before reading the stored decision target and the current payment. Rejection records `REJECTED`. Standard approval requires a matching authorized snapshot and cannot release an original escalation. The executor then rechecks the scoped payment, currency, status, positive amount, remaining balance, and current risk thresholds. A newly denied or escalated proposal becomes `FAILED` with a reason. An approved standard refund updates `refunded_cents`, sets the payment to `refunded` if the full amount has been returned, and records `EXECUTED` and the resulting balance in the same SQLite transaction. A database error rolls back both writes. The proposal ID is the logical operation identifier, and replays return the persisted terminal outcome and original balance snapshot.

`refund_policy.py` has no model or external service dependency. The MCP launcher passes only the two normalized risk threshold settings to its child for this policy. The defaults escalate at 1,000 cents for one refund or 1,500 cents for the projected cumulative refund of one payment. They are illustrative AgentTrust thresholds. A preparation decision is immutable, so raising a threshold later cannot release a stored escalation. No supervisor authorization path exists.

## Restart and reconciliation

The payment update and graph checkpoint use separate commits. On restart the CLI reads the saved thread and verifies the checkpoint proposal against the payment database before showing a review or receipt.

| Saved state | Recovery |
|---|---|
| Completed turn | Reopen the conversation with its saved history. |
| Verified approval checkpoint and `PENDING` proposal | Show the original review. Require a fresh explicit command and revalidate at execution. |
| Verified approval checkpoint and `EXECUTED`, `REJECTED`, or `FAILED` proposal | Print the authoritative stored receipt and resume the graph. This path skips the payment executor. |
| Approval node queued before its interrupt was written | Run only the write-free approval node to establish the interrupt or read the saved outcome. |
| Pending proposal without a matching checkpoint, or an interrupted ordinary turn | Stop that thread safely. An unknown tool outcome can leave an orphan proposal in SQLite for inspection. |

## Deadlines and retries

The model call has a configurable deadline and automatic provider retries are disabled. The MCP session has configurable deadlines for initialization, discovery, and tool calls. A read-only tool can retry once after a transport timeout, provided a tool slot remains. Each attempt consumes one slot, with one final `ToolMessage` per model call ID. The model turn limit and tool budget are saved across review recovery. Startup failures, other MCP errors, and refund operations have no automatic retry. The SDK context managers close the session and subprocess on exit.

The architecture uses the [LangGraph interrupt and resume APIs](https://docs.langchain.com/oss/python/langgraph/interrupts), [MCP Python SDK v1.26.0](https://github.com/modelcontextprotocol/python-sdk/blob/v1.26.0/README.md), and [SQLite transaction semantics](https://www.sqlite.org/lang_transaction.html).

## Trajectories and evaluation

The CLI appends versioned JSONL events beside the payment database. Each row carries an event UUID, UTC timestamp, conversation UUID, run UUID, event type, and outcome. A conversation spans multiple submissions. Each submission creates a run UUID saved in LangGraph state, which an interrupted review keeps through restart. Pre-Milestone-5 checkpoints can resume payment workflows; their older runs have no trajectory UUID.

The graph records model and MCP attempts, retries, tool validation, scope outcomes, and budget blocks. A scoped lookup deliberately gives the same `scope_unavailable` signal for an unknown transaction and an out-of-scope one. The known evaluator fixtures distinguish those cases. The CLI records review decisions, and the payment service emits refund outcomes after the SQLite transaction returns. Receipt recovery has its own event, and idempotent replays emit `refund.replayed` instead of another execution outcome.

Policy events carry the decision, risk level, version, reason codes and phase from MCP preparation or the locked approval check. They carry no transaction details. Unknown and out-of-scope transactions share the `transaction_unavailable` policy reason. An execution-phase policy event records a check. Only the stored receipt confirms a committed refund.

Model and MCP attempt latency use a monotonic clock. Active time is measured in graph, review-check, resolution, and resume spans. These spans exclude time waiting at `Review>`. Approval wait uses elapsed wall time from the checkpointed proposal, including downtime across a restart. Token counts use the provider's explicit input, output, and total counts when available, with JSON `null` for unknown values. Nested usage details are omitted. See the [LangChain usage metadata reference](https://reference.langchain.com/python/langchain-core/messages/ai/UsageMetadata).

Only allowlisted fields can reach disk. Prompts, answers, raw tool arguments and results, error bodies, credentials, and model reasoning stay outside the trajectory. Writes are best effort. Sudden exit can leave an attempt without an outcome or a committed payment without a logged execution. Recovery can still display the authoritative SQLite receipt. Logs have no role in authorization, and no transaction spans the logging, checkpoint, and payment files.

The offline evaluator uses isolated SQLite files, the real stdio MCP server, scripted model responses, and explicit expected outcomes. Its wall-clock scenario times include local subprocess startup and restart where applicable. SentinelEval could independently consume versioned events grouped by `run_id`, use `event_id` to deduplicate imported rows, and compare attempted, blocked, executed, and recovered outcomes against separately obtained fixture ground truth. Missing trace events require an unknown classification. Live model performance and broader security claims require separate evaluation.

## Browser workspace and Sandbox boundary

`streamlit_app.py` renders the chat, synthetic payments, verified review and receipt, session trace, and offline report. `web_session.py` owns a generated conversation UUID and temporary payment, checkpoint, and trace files per Streamlit session. Browser inputs carry chat text and explicit widget actions. The server supplies the identifiers and file paths. Each action opens and closes its own MCP subprocess and async checkpointer. Pure render reruns use the current view and do not invoke the model. Approval buttons carry the specific proposal snapshot shown. The controller compares it with the active stored review before calling the same resolver used by the CLI. The SQLite idempotency check remains the final duplicate-execution guard.

The process environment selects `guided` or `live`. Guided mode uses fixed scripted requests with the real graph and MCP subprocess, and its launcher passes no PayPal or Groq credentials. Private live mode can opt in to `get_sandbox_capture()` with a valid Sandbox configuration. The MCP launcher passes only the three required PayPal values to that child, while the Groq API key stays with the host model client. The optional tool validates an empty argument object first.

The browser's PayPal adapter uses fixed HTTPS endpoints on `api-m.sandbox.paypal.com`. It requests an OAuth token, then reads one configured capture from the Payments v2 API. Redirects and environment proxy overrides are disabled. Only status, amount, and currency reach the graph. The temporary OAuth token, provider body, configured capture ID, and credentials stay outside model context and the trajectory. Browser refund proposals and execution use the synthetic SQLite store. Private browser mode assumes a trusted operator and loopback binding. [PayPal authentication](https://developer.paypal.com/api/rest/authentication/) · [Payments v2](https://developer.paypal.com/api/payments/v2) · [Streamlit session state](https://docs.streamlit.io/develop/api-reference/caching-and-state/st.session_state)

## Private Sandbox refund execution

`cli.py --sandbox-refund` loads the private CLI only with explicit local configuration. The graph binds a read-only MCP capture tool and a local proposal tool that accepts integer cents. The capture ID comes from configuration. The existing graph verifies the proposal, uses the same budgets, and pauses for the same exact terminal approval. The checkpoint and local receipt files are separate from synthetic payment data. Model context receives a coarse Sandbox outcome after resume. The operator sees the exact capture and stored refund receipt.

The private SQLite ledger stores the immutable capture ID, cents, currency, serialized amount payload, policy decision, and unique `PayPal-Request-Id` at proposal time. Immediately before dispatch the application re-reads the configured capture using Sandbox OAuth. It verifies the capture ID, refund window, currency, current status and amount, and reruns the deterministic policy. Because the capture read alone cannot establish the remaining balance after prior partial refunds, this version accepts only completed captures and requires a strictly partial amount. The provider still makes the final eligibility decision. An out-of-band update can occur after the preflight read.

A conditional SQLite write claims the intent and records an uncertain outcome before the Payments v2 POST. A unique index gives each capture at most one submission in the shared local ledger. Replaying an approval returns the stored receipt, including when a crash occurred before recording the response. The app never resubmits an ambiguous intent. It retains the original payload and request ID for investigation. With a known refund ID, the operator can reconcile using Payments v2 GET. An unknown ID requires inspection in PayPal Sandbox. Provider status, matching refund ID and amount determine the receipt. The local SQLite commit and the external PayPal operation have separate durability boundaries. [Refund a captured payment](https://developer.paypal.com/api/payments/v2/captures-refund) · [Payments v2 refund statuses](https://developer.paypal.com/api/payments/v2/definitions/refund/)

The private ledger, checkpoint file and trajectory are Git-ignored. Trajectories contain application event types, outcomes and proposal UUIDs without PayPal identifiers, credentials, tokens, or raw responses. The deployment image excludes both private refund modules. Browser sessions keep their synthetic execution path.

## FastAPI workspace

`api.py` adapts `WebSession` to HTTP with schemas in `api_schemas.py`. Streamlit and FastAPI both reuse the existing LangGraph orchestration, temporary payment and checkpoint databases, trajectory reader, and trusted refund resolver. The API constructs its workspaces with PayPal disabled, including in local live Groq mode.

A random opaque HTTP-only cookie selects a server-owned workspace. The worker supplies the merchant, file paths, and graph thread ID. The cookie is separate from the checkpoint identifier. SameSite Strict cookies, exact local origins, a loopback Host check, and an explicit custom header protect state-changing requests. The loopback launcher ignores proxy headers and live mode also checks the peer address. The API accepts bounded JSON bodies and caps active sessions, chat submissions, and concurrent actions.

One lock covers each workspace. Concurrent requests receive a conflict rather than racing graph checkpoints, refund resolution, or reset. Chat uses a client-generated request UUID to cache the response within the session. Approve and reject are separate routes, and the proposal UUID must match the exact immutable snapshot from that workspace. The existing resolver still revalidates policy and payment state under the SQLite write lock. A repeated decision uses the stored terminal receipt.

The worker retires expired sessions and cleans up its temporary data on shutdown. Session identity and request replay tracking live in memory, so the API uses one worker and browser workspaces do not survive process restart. The local CLI retains its existing persistent recovery path. Metrics combine the allowlisted trajectory and measured offline evaluator report without calling an external provider.

## React dashboard

The dashboard fetches only relative API URLs. In development, Vite proxies those requests to FastAPI and forwards the browser origin for the existing allowlist. In production, FastAPI serves the built index and versioned assets from the same origin. The session cookie remains HTTP-only, and the browser supplies the required action header on POST requests.

The UI serializes actions within a tab, reuses the chat request ID when retrying the same submission, and reads pending proposals, balances, and receipts from the API. Standard approval is available only when the stored policy permits it. The backend still binds approval to the current workspace and proposal. Only receipt identifiers are kept in browser session storage, and their contents are reloaded from the scoped API. Reports come from the offline evaluator and trajectory metrics come from the current session.

## Published production image

The multi-stage Docker build uses the npm lockfile in a Node stage and runs the scripted evaluator in a separate Python stage with network access disabled. The runtime contains the compiled frontend, runtime Python dependencies, and measured offline report. The build context and runtime copies use allowlists. The Streamlit UI, Node tooling, test files, committed Sandbox receipts, and private runtime files stay outside the public image.

`public_guided.py` launches one FastAPI worker in guided mode by default. The deployed TLS configuration explicitly enables public live. It matches the exact published Host and requires the same origin for browser mutations, with the existing action header and HTTP-only Strict session cookie. The public listener serves compiled assets and REST together on host port 8502. UUIDv4 chat request IDs use Web Crypto random bytes on both local HTTP and public HTTPS. The private loopback live entry and CLI refund approval path have separate launch controls. The public image contains no provider credentials or Sandbox executor. The live overlay mounts the Groq key only at runtime.

The API runs as UID 10001 with a read-only root filesystem and a bounded temporary filesystem for session data. The internal health check covers the API and built index. The former non-root Streamlit deployment remains a tagged rollback image with its saved Compose configuration. [Deployment and rollback](DEPLOYMENT.md)

## Public-live execution and benchmark provenance

The base HTTP configuration stays scripted. The Oracle deployment uses direct TLS on port 8502 and starts new sessions in Live AI Mode after certificate and quota verification. Guided fallback uses the same synthetic execution harness. The browser gets a Secure, HttpOnly, SameSite Strict cookie on HTTPS. FastAPI requires the exact public authority and HTTPS origin and ignores forwarded headers. A chat request names its expected mode. The app refuses a stale mode rather than returning a scripted result as live inference. Explicit fallback changes the session label and does not replay the previous chat. Approval and receipt recovery require no Groq request.

The existing graph and synthetic tools remain authoritative. The public launcher reads a single Groq key from a mounted file and fixes the model and outbound URI. The Groq client uses a metered asynchronous transport with no retries. Each dispatch commits a reservation before sending HTTPS, including additional model steps and attempts ending in timeouts or errors. Provider-reported usage can settle token charges after a valid success; missing usage retains the reservation. A 429 writes a durable cooldown based on Retry-After. Concurrency is enforced in the single worker through response consumption. SQLite usage storage is separate from temporary workspaces. It stores request time, session ID, a keyed peer/network identifier and token charge. It does not store prompts, provider payloads, raw client addresses or credentials. Peer allowance survives reset and new cookies, and IPv6 peers are grouped by /64. Shared NAT peers share allowance, while a different network can receive a different allowance. Global limits still apply.

The public graph applies its usual whole-turn selection under the 5,300-byte request cap and the remaining capacity in both rolling token pools. It sets aside 384 estimated bytes for the SDK envelope. When necessary it drops older complete turns, retaining the system instructions and the current request with its tool results. For inference only, merchant-scoped list results use a column list and an array of rows containing every value. Checkpointed tool results are kept in their original format. The transport measures the actual serialized request and atomically checks the quota again before dispatch. The byte estimate and reservation are distinct from provider-reported tokens.

A standalone `list_transactions` exchange uses its matching, merchant-scoped MCP result to render the final count and payment table in application code. The graph reads this result from the current turn's original tool message, even if the model sees the compact representation. It checkpoints the deterministic reply so a fabricated model count cannot carry forward into later turns. Tool sequences, budgets and mixed-tool flows use the existing graph routing.

SentinelEval's pinned ten-module snapshot stays at fingerprint `86256b48d51759d3caaafc64faaad1696d3231c1abf6f01bb7f9c91abb0a782b`, matching the normalized source at published commit `dad54fd5cafc5328ce43a9ae5bd494733b0c9370`. The application copies of `agent.py` and `model_context.py` have since gained public inference context handling. The metered transport, launcher, browser, and HTTP interfaces live outside the snapshot. Historical benchmark reports describe the pinned version. They do not evaluate this public mode or its quotas.

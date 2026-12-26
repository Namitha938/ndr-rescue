# Dellivery NDR Rescue

Forward-deployed NDR rescue pilot for India AI Open Round 2. The service opens a conversation for a failed delivery, helps the customer choose a supported outcome, asks for confirmation before each TMS mutation, and gives the NDR desk an authenticated operations console.

## Run locally

Python 3.11 or newer is supported.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -r requirements.txt
```

Start the app with evaluation hooks enabled for the pilot harness:

```bash
# Windows PowerShell
$env:EVAL_HOOKS = "1"
$env:EVAL_HOOK_SECRET = "replace-with-a-random-secret-at-least-32-characters"
$env:OPS_TOKEN = "replace-with-a-random-secret-of-at-least-32-characters"
python -m uvicorn app.main:app --reload
```

The operations console is at `/`. The customer chat is at `/chat/{conversation_id}`. Customer chat read and write routes have no separate authentication, expiry, or signed credential: the conversation ID is the bearer credential. Treat chat links as secrets and do not publish or share them outside the intended customer. Uvicorn access-log paths redact conversation IDs, but this does not protect browser history, proxies, referrers, copied links, or other application logs. A future signed customer credential needs an explicit secret, issuance, expiry, and migration design; none is configured here. `GET /api/ops` and related operations routes require the `x-ops-token` header. `OPS_TOKEN` must contain at least 32 characters; missing or weaker values disable protected Ops routes with HTTP 503. Use a randomly generated secret and keep it out of source control.

`GET /health/live` reports process liveness. `GET /health/ready` checks both SQLite stores and the primary database STOP recovery lockout, and returns HTTP 503 while any check fails or a STOP case remains unreconciled. Readiness commits one update to a dedicated internal probe row in each store per check; it does not touch conversation records, but frequent probes cause small serialized writes and commits. Both stores initialize during application startup, and startup fails safely if either configured path cannot be opened or migrated.

## TMS and polling

Set `TMS_API_KEY` to enable polling. Set `POLL=1` to poll open NDRs. `POLL_BATCH` limits how many new conversations one poll creates. `TMS_BASE` can override the base URL used by the TMS client. `REMINDER_SECONDS` controls the reminder interval.

Keep `/webhook` disabled by leaving `WEBHOOK_ENABLED` unset or set to `0`; it is disabled by default. The verified provider materials in this repository do not specify a webhook signature or shared-secret contract. Enabling it requires either an authenticated upstream in front of the application or a provider-supported verification mechanism. Do not enable it based on an invented signature scheme.

The official TMS sandbox docs and dedicated synthetic-tenant smoke results are in [docs/tms_sandbox_verification.md](docs/tms_sandbox_verification.md). They document sandbox routes and payload shapes, 50-row pagination, Bearer auth, pincode schema, and an idempotency-key retry observation. The app guarantees that retries for one logical write reuse a stable key and that uncertain operations are reconciled by reads rather than replayed after restart. Provider-side idempotency scope and retention are not specified in the available material, and production enforcement is unverified. Sandbox results are not proof of production TMS state.

## Evaluation hooks

Set `EVAL_HOOKS=1` and configure a dedicated, high-entropy `EVAL_HOOK_SECRET` of at least 32 characters to expose the evaluation hook routes. Send the secret in the `X-Eval-Hook-Secret` header. Missing or incorrect request credentials return 401; if the feature flag or sufficiently long server secret is absent, the routes return 404. The caller-supplied `tms_api_key` is used only for TMS authentication after the hook secret is checked.

- `POST /api/eval/conversations` with `{"awb":"…","tms_api_key":"…"}` returns `{"conversation_id":"…","messages":[{"text":"…"}]}`.
- `POST /api/eval/conversations/{conversation_id}/messages` with `{"text":"…"}` returns `{"messages":[{"text":"…"}]}`.

`awb` must be non-empty; message `text` must be 1–500 characters. Malformed bodies return a generic 422 response so submitted values are not echoed in validation errors.

Run the test suite:

```bash
python -m pytest -q
```

Run the official evaluation after extracting `sample_conversations.jsonl` from the Dellivery Pilot ZIP:

```bash
python -m scripts.eval path/to/sample_conversations.jsonl
# Optional: make relative-date evaluation reproducible
python -m scripts.eval path/to/sample_conversations.jsonl --reference-date 2026-12-22
```

The dataset does not provide a reference date. By default the evaluator uses the current India-local date and prints it. Use `--reference-date YYYY-MM-DD` for a reproducible date-sensitive run. Recorded results and the 50-case Sunday audit are in [docs/evaluation.md](docs/evaluation.md) and [docs/sunday_case_audit.md](docs/sunday_case_audit.md).

## Persistence and deployment

Conversation and event history are stored in SQLite. `DB` selects the primary database and defaults to `ndr.db`. STOP suppression uses a separate SQLite file selected by `STOP_DB`; by default it is `${DB}.stops.sqlite3` (or `ndr-stops.sqlite3` when `DB=:memory:`). It stores only conversation-ID-to-AWB mappings and STOP records, with fixed limits of 100,000 per category, applies restrictive file permissions where supported, and never evicts old opt-outs automatically. Startup backfills mappings for existing conversations. If a category reaches capacity or the store cannot be read/written, startup or affected requests fail closed; storage errors also create a generic `.lockout` marker where the filesystem permits. An operator must provide a persistent mount for **both** files to retain STOP state across container replacement. Point `STOP_DB` at a separate file on that same persistent mount; it must not point to the primary DB file. The application cannot guarantee restart durability if the hosting filesystem is ephemeral or cannot commit either the store or its lockout marker. In that case, keep automation unavailable and restore/verify the STOP store before resuming service.

See [docs/stop_suppression_operations.md](docs/stop_suppression_operations.md) for the operator recovery procedure and limits.

Schema initialization uses SQLite `user_version`; migrations preserve each primary conversation and operation record. AWBs retain their source form for display and TMS payloads and use trimmed NFC-normalized Unicode casefolded identity internally. Distinct source strings that normalize to one AWB are recorded as identity collisions and moved to human review; automation for that AWB is blocked. If primary collision persistence fails, a canonical ambiguity marker is written to the independent STOP sidecar and blocks that AWB across restarts while the sidecar survives. If both writes fail, automation is globally blocked in the current process; if the filesystem is then lost, restart-safe protection cannot be guaranteed. Ambiguity markers require an authenticated, evidence-backed offline operator resolution and are retained in the sidecar audit table. Global sidecar lockouts have unique durable generations; resolution names the exact generation and compares it inside the same transaction that removes its matching marker and clears state. A successfully committed sidecar lockout remains active if marker creation fails, with mismatch status and audit evidence; readiness remains blocked. Mismatched markers require authenticated repair for the exact active generation, and a missing marker can be explicitly reviewed for that generation. An orphan marker after a database clear creates a fresh lockout generation instead of reusing the old ID. Recovery episode and reconciliation times use tagged `TEXT` Unix-second values so SQLite cannot silently coerce a boolean or numeric string into a valid timestamp. Existing v6 timestamp storage cannot prove the original Python type after SQLite affinity conversion, so the v6-to-v7 migration preserves old values as explicitly untrusted legacy text. The v8-to-v9 schema adds an offline operator attestation workflow: each legacy case must be reviewed with evidence, reason, and a disposition before an episode can be finalized; unresolved episodes get a linked fresh episode and stay locked until ordinary reconciliation. Operator attestation is not independent provider verification. See `scripts/review_legacy_recovery.py` and [the recovery procedure](docs/stop_suppression_operations.md). The Phase 4B migration downgrades legacy `verified` readbacks to `state_matched`; previously resolved writes become human-review cases. Customer chat projects a correction and pending-review status without sending a migration message or retracting an earlier message. A PII-minimal TMS operation ledger stores operation IDs, conversation references, action, idempotency hash, status, and safe reason codes; it does not duplicate action bodies. After restart, incomplete intents are marked uncertain and reconciled only through documented shipment readback. Ingestion and customer mutations share one canonical AWB lock inside a process. **Run exactly one application worker per deployment**: multiple workers have separate locks and can issue concurrent conflicting mutations. This repository's Docker command selects one worker; the deployed worker count has not been verified. STOP recovery uses the primary database lockout plus the STOP sidecar and its filesystem marker. Clearing the primary lockout requires durable operator evidence for every identified affected case; unidentified cases remain locked. If every local persistence mechanism fails, restart-safe STOP recovery cannot be guaranteed. Do not store a TMS API key in the database; per-conversation evaluation keys remain in process memory.

The included [Dockerfile](Dockerfile) starts Uvicorn on Render's `PORT` with exactly one worker. This is required because ingestion and TMS rate-limit locks are process-local and do not coordinate across workers. No Render service configuration is checked into this repository, so the deployed command and worker count are not independently verified. Configure `OPS_TOKEN`, `STOP_RECOVERY_OPERATOR_ID`, `STOP_RECOVERY_OPERATOR_TOKEN`, `TMS_API_KEY`, `POLL`, `DB`, `STOP_DB`, and `EVAL_HOOKS` in the service environment as needed. Recovery reconciliation requires a nonempty operator ID and a random token of at least 32 characters. The token is checked in constant time by the internal recovery methods; no public recovery endpoint exists. Both `DB` and `STOP_DB` must point to separate files on attached persistent storage for restart durability. The live application is at [https://ndr-rescue-przj.onrender.com](https://ndr-rescue-przj.onrender.com). During the latest read-only audit, GET requests to `/` and `/openapi.json` returned HTTP 200. This confirms endpoint availability only; environment variables, disk attachment, authentication, and TMS state were not verified.

Global STOP sidecar lockouts commit the active generation and trigger audit before marker synchronization. A hard exit after the SQLite commit is recoverable from the exact database generation. A hard exit before the first SQLite commit cannot execute the marker fallback; if no earlier durable marker exists, restart-safe protection is not guaranteed for that interval. Keep automation disabled and reconstruct affected cases when persistence is uncertain.

## TMS evidence and privacy

Keep these evidence categories separate:

- **User-reported application-level interaction:** the customer chat accepted a reattempt confirmation and replied `Done, saved: 2026-12-26, afternoon. Thank you.` The Ops Console showed `Resolved` and `Reattempt scheduled`. This is application-level evidence only; it does not independently prove a production TMS write.
- **Synthetic sandbox:** the previously documented synthetic-tenant writeback checks succeeded. See [docs/tms_sandbox_verification.md](docs/tms_sandbox_verification.md). They do not establish production shipment state.
- **Production TMS:** the specific live AWB remains unverified. An unauthenticated read against the documented sandbox endpoint returned HTTP 401 when local TMS credentials were unavailable. No production writeback success or failure is claimed.

The application strips the TMS customer name and phone fields when it creates a conversation. It can retain AWB identifiers, address information, and conversation history in SQLite. Customer message text is stored in the timeline, with 10-digit sequences masked by the application; this does not mean that all identifying information is removed. Do not describe the application as storing no personal data.

## Architecture and limits

- FastAPI serves the customer chat, operations API, webhook, polling worker, and evaluation hooks.
- SQLite stores each conversation and its timeline as JSON. The console uses the operations API for metrics, filtering, conversation detail, and human takeover.
- Conversation decisions use deterministic rules and fixed templates. No customer text is sent to a third-party language model.
- TMS calls use per-key throttling, safe pre-send retries, and a stable idempotency key per logical write. After a POST may have reached the provider, the app does not retry the mutation; it reads state back and keeps an inconclusive intent uncertain for human review. Provider-side idempotency is unverified. Webhook and poll duplicates are serialized within one process.
- Shipment readback distinguishes `state_matched`, `operation_verified`, and `unverified`. A matching address, payment mode, RTO status, or opt-out state is only `state_matched`; the current provider material has no operation correlation evidence, so the customer is not told that the operation completed and the case goes to human handling. Reattempt date/slot remains `unverified` because the `next_attempt` shape is undocumented. Rate-limit state is process-local.
- RTO eligibility policy is unresolved in the available provider documentation. The flow requires a separate customer confirmation and only treats the documented `RTO_CONFIRMED` readback as success; this does not establish carrier or business eligibility rules. Confirm those rules with the provider before representing the flow as policy-complete.
- The Ops Console shows local contact suppression, TMS opt-out and write verification states, pending confirmation, human handoff reason, and the reattempt verification limitation. It omits pending address contents from this workflow summary.
- Rule-based language and intent detection can miss unfamiliar wording. Duplicate ingestion locks are process-local; run a single app process until durable cross-process uniqueness is configured.
- Reminders are sent once; the next timeout moves the conversation to human handling. STOP is first committed to the separate suppression store and remains locally effective even if TMS synchronization fails. The customer receives no success confirmation if durable STOP persistence fails. Persistence across container replacement requires the suppression store to be on verified persistent storage.

See [docs/discovery.md](docs/discovery.md) for the pilot brief, [docs/evaluation.md](docs/evaluation.md) for measured results, and [docs/demo_walkthrough.md](docs/demo_walkthrough.md) for a synthetic-record demo flow.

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
$env:OPS_TOKEN = "replace-with-a-local-secret"
python -m uvicorn app.main:app --reload
```

The operations console is at `/`. The customer chat is at `/chat/{conversation_id}`. `GET /api/ops` and related operations routes require the `x-ops-token` header. Configure `OPS_TOKEN` before using the console.

## TMS and polling

Set `TMS_API_KEY` to enable polling. Set `POLL=1` to poll open NDRs; the worker also accepts `/webhook` events and re-fetches shipment data from the TMS before creating a conversation. `POLL_BATCH` limits how many new conversations one poll creates. `TMS_BASE` can override the base URL used by the TMS client. `REMINDER_SECONDS` controls the reminder interval.

The official TMS sandbox docs and dedicated synthetic-tenant smoke results are in [docs/tms_sandbox_verification.md](docs/tms_sandbox_verification.md). They document the verified sandbox route and payload shapes, 50-row pagination, Bearer auth, pincode schema, and write idempotency. These are sandbox results, not proof of production TMS state. No TMS contract was changed.

## Evaluation hooks

Set `EVAL_HOOKS=1` to expose the existing hook routes:

- `POST /api/eval/conversations` with `{"awb":"…","tms_api_key":"…"}` returns `{"conversation_id":"…","messages":[{"text":"…"}]}`.
- `POST /api/eval/conversations/{conversation_id}/messages` with `{"text":"…"}` returns `{"messages":[{"text":"…"}]}`.

The customer message endpoint waits for the confirmed TMS write to complete before returning. These routes are disabled with 404 unless `EVAL_HOOKS=1`.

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

Conversation and event history are stored in SQLite. `DB` selects the database file and defaults to `ndr.db`. Local persistence requires no extra setup. On Render, SQLite survives restarts only when `DB` points to a persistent disk mount, for example `/var/data/ndr.db`, and that disk is attached to the service. The repository has no Render service or disk definition, and the dashboard configuration was not available during this work; verify the live `DB` setting and attached disk before relying on restart durability. Do not store a TMS API key in the database; per-conversation evaluation keys remain in process memory.

The included [Dockerfile](Dockerfile) starts Uvicorn on Render's `PORT`. Configure `OPS_TOKEN`, `TMS_API_KEY`, `POLL`, `DB`, and `EVAL_HOOKS` in the Render service environment as needed. The live application is at [https://ndr-rescue-przj.onrender.com](https://ndr-rescue-przj.onrender.com). During the latest read-only audit, GET requests to `/` and `/openapi.json` returned HTTP 200. This confirms endpoint availability only; Render environment variables, disk attachment, authentication, and TMS state were not verified.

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
- TMS calls use per-key throttling, transient retries, and a stable idempotency key per logical write. Webhook and poll duplicates are serialized within one process.
- Rule-based language and intent detection can miss unfamiliar wording. Duplicate ingestion locks are process-local; run a single app process until durable cross-process uniqueness is configured.
- Reminders are sent once; the next timeout moves the conversation to human handling. STOP suppresses contact locally even if the TMS opt-out write fails.

See [docs/discovery.md](docs/discovery.md) for the pilot brief, [docs/evaluation.md](docs/evaluation.md) for measured results, and [docs/demo_walkthrough.md](docs/demo_walkthrough.md) for a synthetic-record demo flow.

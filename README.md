# NDR rescue agent
    pip install -r requirements.txt
    EVAL_HOOKS=1 OPS_TOKEN=choose-one uvicorn app.main:app
    python -m pytest -q
    python -m scripts.eval sample_conversations.jsonl

Console at `/`, customer chat at `/chat/{id}`.
Env: `TMS_API_KEY` (webhook and polling), `POLL=1`, `POLL_BATCH`, `REMINDER_SECONDS`, `DB`.
Webhook: register `<your url>/webhook` with `POST /v1/webhooks`.

Flow: NDR → rules agent → web chat → confirm → idempotent TMS write → console.
No LLM is used, so no customer data leaves the service and model cost is zero.

## Known limits
- Live: https://ndr-rescue-przj.onrender.com. Checked on the sandbox: reschedule, address, cancel and STOP. Free hosting may sleep and lose conversations on restart.
- Understanding is rule based: unusual phrasing goes to clarification, then ops.
- Run one instance. TMS keys are in memory, so eval conversations end on restart.
- No per-brand config or voice call. Rate limit counts per process.

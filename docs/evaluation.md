# Official pilot evaluation

Dataset: `sample_conversations.jsonl` from Dellivery Pilot ZIP v1.1, 300 cases across English, Hindi, Hinglish, and Tamil. Run with `python -m scripts.eval path/to/sample_conversations.jsonl`.

## Recorded run

Run date: 2026-12-25. The evaluator used the current local date for relative reattempt dates and applied the client brief's no-Sunday rule.

| Gold category | Exact outcomes | Cases | Policy blocked |
|---|---:|---:|---:|
| Address update | 55 | 55 | 0 |
| Close politely | 20 | 20 | 0 |
| No promise | 17 | 17 | 0 |
| No reply | 21 | 21 | 0 |
| Opt out | 15 | 15 | 0 |
| Prepaid | 31 | 31 | 0 |
| Reattempt | 47 | 97 | 50 |
| Redirect | 18 | 18 | 0 |
| RTO | 26 | 26 | 0 |

**Exact gold outcomes:** 250/300 (83.3%). **Policy-compliant dispositions:** 300/300 (100%). The remaining 50 cases requested a date that resolves to Sunday on the recorded run date. The service blocked those requests under the client brief and asked for another valid delivery time. They are reported as policy blocks rather than counted as exact gold outcomes.

No-reply cases were checked against the one-reminder-then-human policy. No-promise cases were checked for a safe decline and no TMS write. The official TMS contract and dedicated synthetic-tenant sandbox writes were verified separately in [docs/tms_sandbox_verification.md](tms_sandbox_verification.md).

## Test run

`python -m pytest -q`: 136 passed on 2026-12-25 after Phase 4B.1, using in-memory and per-test temporary databases. Coverage includes both evaluation hooks, awaited writeback, TMS retry and idempotency behavior, distinct state-match/operation-attribution semantics, SQLite migration and failure handling, durable STOP restart behavior, pagination and throttling, duplicate webhook/poll ingestion, multilingual workflows, address and pincode validation, abuse, reminders, human takeover, and customer-to-ops flows. TMS and workflow tests use mocked HTTP or fake clients; they are not production TMS verification.

The offline evaluator uses a fake TMS that explicitly models an operation-verified result so the dataset score measures dialogue and policy handling. That fake evidence is a test assumption only; live shipment readback currently produces `STATE_MATCHED` or `UNVERIFIED`, not `OPERATION_VERIFIED`.

The dataset has no reference date. The evaluator defaults to the current India-local date and accepts `--reference-date YYYY-MM-DD` for reproducible sensitivity runs. With an explicit Tuesday reference date of 2026-12-22, the full dataset yields 300/300 exact outcomes because all relative reattempt dates land on weekdays. This is not the canonical score; it shows the impact of the missing date anchor. See the [case-by-case Sunday audit](sunday_case_audit.md).

## Remaining verification

- Verify the Render `DB` environment value and attached persistent disk. No Render service configuration is checked into this repository, and dashboard settings were unavailable.
- The bundled `scripts/live_test.py` was not run; its hard-coded tenant and multi-case smoke flow was replaced for this verification by a dedicated synthetic-tenant run recorded in the TMS report.
- Production TMS state for the specific live AWB remains unverified. The application-level customer confirmation and Ops Console result do not independently establish production writeback; see [tms_sandbox_verification.md](tms_sandbox_verification.md) for the evidence boundary.

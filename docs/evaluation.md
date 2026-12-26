# Official pilot evaluation

## Dataset and reproducible command

The original dataset is `sample_conversations.jsonl` at the root of Dellivery Pilot ZIP v1.1 (`1797841775583-dellivery_pack_v1.1.zip`). In the supplied workspace it is located at `C:\Users\Namitha\Downloads\1797841775583-dellivery_pack_v1.1.zip`. Extract that member from the ZIP; the evaluator requires the extracted JSONL file and does not need the other archive contents. The original file contains 300 cases across English, Hindi, Hinglish, and Tamil.

From the repository root, run:

```powershell
python -m scripts.eval path/to/sample_conversations.jsonl --reference-date 2026-12-22
```

Replace `path/to/sample_conversations.jsonl` with the extracted file's path. The command uses the explicit Tuesday reference date `2026-12-22`; every relative date in the dataset is calculated from that date, regardless of the machine's local date. The dataset has no date anchor. Omitting `--reference-date` retains the evaluator's system-local-date behavior and is not the reproducible command.

## Result interpretation

The evaluator prints a prominent **OFFLINE / FAKE-TMS EVALUATION** label. It executes the conversation turns against the application rules and a local fake TMS. The fake models successful writes and pincode responses for dialogue evaluation; these results do not verify live TMS writebacks, provider state, or production behavior.

The summary reports total cases executed, exact expected-outcome matches, policy-blocked cases, and mismatches. Per-category rows show exact matches and case totals. A mismatch includes the conversation ID and a reason such as unexpected write actions, incorrect date/slot, or address-field mismatch. Sunday reattempt requests are reported as policy blocks when safely rejected; they are not exact gold outcome matches. The policy-compliant disposition total adds these safely blocked cases to exact matches. Scoring rules distinguish exact expected outcomes from policy blocks and are not adjusted to raise the score.

## Recorded original-dataset run

The original 300-case dataset was run with the command above and reference date `2026-12-22`.

| Gold category | Exact matches | Cases | Policy blocked |
|---|---:|---:|---:|
| Address update | 55 | 55 | 0 |
| Close politely | 20 | 20 | 0 |
| No promise | 17 | 17 | 0 |
| No reply | 21 | 21 | 0 |
| Opt out | 15 | 15 | 0 |
| Prepaid | 31 | 31 | 0 |
| Reattempt | 97 | 97 | 0 |
| Redirect | 18 | 18 | 0 |
| RTO | 26 | 26 | 0 |

**Total cases executed:** 300. **Exact expected-outcome matches:** 300/300 (100%). **Policy-blocked cases:** 0. **Mismatches:** 0. These are offline/fake-TMS results only.

See the [case-by-case Sunday audit](sunday_case_audit.md) for the date-sensitive cases and [TMS sandbox verification](tms_sandbox_verification.md) for the separate sandbox evidence boundary.

## Test-suite interpretation

Run `python -m pytest -q` from the repository root for the configured test suite. Tests that use TMS clients use mocked HTTP or fake clients; they are not production TMS verification. For application tests that initialize persistence, set `DB` and `STOP_DB` to separate fresh temporary paths.

## Remaining verification

- Production TMS state and writebacks are not established by this evaluator.
- Deployed environment settings and persistent storage are separate operational checks; see [TMS sandbox verification](tms_sandbox_verification.md).

# Discovery note
**Users:** NDR desk (40 people, Gurugram), Ops head, COD customers, brands.
**Today:** the desk calls from a spreadsheet, reaches about 35%, often after the return is already marked. About 18% of COD shipments fail first attempt; each RTO costs ₹150-200.
**Metrics (4 weeks):** RTO rate on pilot brands 31% to below 24%; re-attempt success above 70%; median time to resolve under 2 hours; contact within 30 minutes; cost per rescue under ₹10.
**In scope:** chat in English, Hinglish, Hindi, Tamil; re-attempt, address, prepaid, RTO, opt-out; one reminder; human takeover.
**Out of scope:** discounts, refunds, voice calls, payment collection (TMS sends the link).
**Data:** 2,000 events, all COD; 757 unreachable, 462 address issue; 613 with no preferred language.
**Risks:** double booking (idempotency keys); flaky TMS and 30/min limit (backoff, throttle); dropped webhooks (polling); PII (no LLM, name and phone not stored); templated samples overstate accuracy; 30 min reach is at risk when polling is rate limited.
**TMS verification:** the Pilot ZIP links to the official sandbox docs. Read-only pagination and pincode schemas, NDR retrieval, and synthetic reschedule/address/prepaid/RTO/opt-out writes were verified against a dedicated test tenant; see [tms_sandbox_verification.md](tms_sandbox_verification.md). The dataset still has no evaluation reference date; see [sunday_case_audit.md](sunday_case_audit.md).

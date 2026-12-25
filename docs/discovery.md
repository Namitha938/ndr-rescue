# Discovery note
**Users:** NDR desk (40 people, Gurugram), Ops head, COD customers, brands.
**Today:** the desk calls from a spreadsheet, reaches about 35%, often after the return is already marked. About 18% of COD shipments fail first attempt; each RTO costs ₹150-200.
**Metrics (4 weeks):** RTO rate on pilot brands 31% to below 24%; re-attempt success above 70%; median time to resolve under 2 hours; contact within 30 minutes; cost per rescue under ₹10.
**In scope:** chat in English, Hinglish, Hindi, Tamil; re-attempt, address, prepaid, RTO, opt-out; one reminder; human takeover.
**Out of scope:** discounts, refunds, voice calls, payment collection (TMS sends the link).
**Data:** 2,000 events, all COD; 757 unreachable, 462 address issue; 613 with no preferred language.
**Risks:** double booking (idempotency keys); flaky TMS and 30/min limit (backoff, throttle); dropped webhooks (polling); privacy (no LLM; the TMS customer name and phone fields are stripped when a conversation is created, while AWB identifiers, address information, and conversation history may be retained in SQLite); templated samples overstate accuracy; 30 min reach is at risk when polling is rate limited. Customer message text is stored in the conversation timeline and may contain identifying information; 10-digit sequences are masked, but this is not a guarantee that all personal data is removed.
**TMS verification:** the Pilot ZIP links to the official sandbox docs. Read-only pagination and pincode schemas, NDR retrieval, and synthetic reschedule/address/prepaid/RTO/opt-out writes were verified against a dedicated test tenant; see [tms_sandbox_verification.md](tms_sandbox_verification.md). The dataset still has no evaluation reference date; see [sunday_case_audit.md](sunday_case_audit.md).

**Evidence boundary:** the user-reported application-level chat confirmation and Ops Console status do not independently prove a production TMS write. The recorded synthetic sandbox writes are sandbox evidence only. Production TMS state for the specific live AWB remains unverified; the available unauthenticated read returned HTTP 401. No production writeback success or failure is claimed.

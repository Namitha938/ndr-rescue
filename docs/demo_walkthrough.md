# Demo walkthrough

Use only an explicitly identified synthetic sandbox NDR routed to a test tenant. Do not select an Ops Console record unless its synthetic status is confirmed. If no synthetic record is available, stop before sending a customer confirmation. No screenshot or live-record identifier is included in this walkthrough.

## Walkthrough

1. Open the live application at [https://ndr-rescue-przj.onrender.com](https://ndr-rescue-przj.onrender.com). The root path serves the Ops Console. Sign in with the authorized ops credential without putting it in a recording or shared notes.
2. Locate the already-ingested synthetic NDR in the conversation list. Use the console search and filters to find the sandbox record. Do not infer that a record is synthetic from its appearance or AWB format.
3. Select the conversation to inspect its status, outcome, and timeline. Use **Open customer chat** to open `/chat/{conversation_id}`.
4. In the customer chat for that synthetic conversation, send `tomorrow afternoon`. Check the agent's proposed date and slot. If it proposes a Sunday or an unexpected date, stop and do not confirm.
5. If the proposed date and slot are correct and the conversation is connected to the synthetic sandbox tenant, send `yes` once. The expected application reply is a confirmation that the reattempt was saved. Do not repeat the confirmation.
6. Return to the Ops Console and refresh or reopen the conversation. The expected application-level result is status `Resolved`, outcome `Reattempt scheduled`, and a timeline containing the customer confirmation and agent response.
7. To establish sandbox writeback, an authorized tester must separately read the synthetic shipment through the documented TMS GET endpoint and compare its status, `next_attempt`, and timeline with the confirmed conversation. This walkthrough does not claim that any production shipment was verified.

## Evidence boundaries

- **Application-level:** chat response, conversation status/outcome, and Ops Console timeline show what the application recorded.
- **Synthetic sandbox:** a read-only TMS shipment response can independently confirm the sandbox write and timeline event for the same synthetic AWB.
- **Production:** production TMS writeback for the specific live AWB remains unverified. Do not present the application response or Ops Console status as production TMS proof.

The Render root and `/openapi.json` returned HTTP 200 during the latest read-only audit. This confirms endpoint availability only; Render environment variables and persistent-disk configuration remain unverified.

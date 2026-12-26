# TMS sandbox verification

Run date: 2026-12-25. Source documentation: the Dellivery Pilot ZIP points to the TMS sandbox root, which returned the API contract below. All writes used synthetic NDRs created in dedicated sandbox tenants. AWBs are masked to their last three characters. No customer name, phone, address line, API key, or payment link value is recorded.

## Evidence scope

- **User-reported application-level interaction:** the customer chat accepted a reattempt confirmation and replied `Done, saved: 2026-12-26, afternoon. Thank you.` The Ops Console showed `Resolved` and `Reattempt scheduled`. This is evidence of the application conversation and console result only; it does not independently prove production TMS writeback.
- **Synthetic sandbox:** the write operations below were performed against synthetic records in dedicated sandbox tenants. They are sandbox evidence only.
- **Production TMS:** the specific live AWB remains unverified. An unauthenticated read against the documented sandbox endpoint returned HTTP 401 because local TMS credentials were unavailable. No production writeback success or failure is claimed.

## Documented API contract

Authentication is `Authorization: Bearer <key>`. The tenant endpoint is `POST /v1/sandbox/tenants` with `{"name": ...}`; its response included `api_key`, `tenant_id`, and `ndr_events`.

| Operation | Verified path and body |
|---|---|
| Open NDRs | `GET /v1/ndr?status=open&page=1&per_page=50` |
| One NDR | `GET /v1/ndr?awb={awb}` |
| Shipment state | `GET /v1/shipments/{awb}` for shipment status and timeline |
| Pincode | `GET /v1/pincodes/{pincode}` |
| Reattempt | `POST /v1/shipments/{awb}/reattempt` with `date`, `slot`, and `note` |
| Address | `POST /v1/shipments/{awb}/address` with `line1`, `landmark`, `city`, and `pincode` |
| Prepaid | `POST /v1/shipments/{awb}/payment-mode` with `{"mode":"prepaid"}` |
| RTO/cancellation | `POST /v1/shipments/{awb}/rto` with `{"reason": ...}` |
| Opt out | `POST /v1/shipments/{awb}/opt-out` with `{}` |
| Synthetic NDR | `POST /v1/sandbox/ndr` with `reason_code`, `language`, and `customer_name` |

The NDR list response keys were `data`, `next_page`, `page`, `per_page`, and `total`. Pages 1 and 2 each returned 50 rows from a total of 2,000; their `next_page` values were 2 and 3. NDR-by-AWB returned an NDR object with shipment, customer, address, item, and reason fields. Shipment reads returned `address`, `awb`, `brand`, `cod_amount`, `next_attempt`, `opted_out`, `payment_mode`, `status`, and `timeline` (with `payment_link` also present after prepaid conversion).

Pincode `110016` returned `{"pincode":"110016","valid":true,"serviceable":true}`. The official sandbox documentation specifies a limit of 30 requests per minute per key, HTTP 429 with `Retry-After`, retries for 5xx, and `Idempotency-Key` support for writes.

### Reattempt request constraints

- The documented request is `POST /v1/shipments/{awb}/reattempt` with `date`, `slot`, and `note`.
- Allowed slot values are `morning`, `afternoon`, and `evening`.
- The requested date must be today through three days ahead in India Standard Time (IST), excluding Sunday.
- `GET /v1/shipments/{awb}` is the documented shipment readback path for status and timeline.

### Undocumented response semantics

The documentation and sandbox observations available here do not define the JSON structure of `next_attempt`, its date or slot field names/types, or timezone semantics for a returned attempt. The sandbox record below observed `REATTEMPT_SCHEDULED`, but does not establish a complete set of allowed status values. No documented rule establishes how to compare a requested date/slot with `next_attempt`; therefore reattempt date/slot readback remains `UNVERIFIED`.

## Idempotency contract boundary

The application computes one deterministic key for each logical operation and persists it before mutation. Current behavior retries a POST only after connection/pool failures that occur before an HTTP request can be sent. After a potentially delivered POST, it performs readback and does not send another mutation. An earlier sandbox lost-response probe sent two attempts with the same key and observed one timeline mutation; that historical observation is not the current retry policy or proof of provider idempotency.

The available provider material does not specify the key's scope, retention period, collision behavior, or a response field that attributes a state change to one operation. The sandbox observation is not proof of production enforcement. State readback is never treated as operation attribution. When a request may have committed and readback is inconclusive or unavailable, the durable intent stays uncertain and the customer case goes to human review; no second mutation is issued.

## Readback semantics

The app labels evidence as `STATE_MATCHED`, `OPERATION_VERIFIED`, or `UNVERIFIED`. The documented shipment fields listed above can establish that the current state matches a requested state. They do not establish which actor or request caused that state. No documented operation ID or correlated timeline event is available in the reviewed contract, so these readbacks are `STATE_MATCHED`, not `OPERATION_VERIFIED`. Reattempt date and slot remain `UNVERIFIED` because the `next_attempt` object shape is undocumented.

The Phase 4B schema migration changes prior ledger `verified` values to `unverified` and prior conversation labels to `state_matched`; previously resolved write conversations move to human review. The migration preserves existing timeline entries and appends a correction that the customer chat API projects when the customer next opens chat. It does not send customer messages or retract the earlier success message. Operators should reconcile the case and use the approved customer follow-up process.

## Sandbox writes and resulting state

Writes returned JSON shipment objects with keys `address`, `awb`, `next_attempt`, `opted_out`, `payment_link`, `payment_mode`, and `status`. Values that could expose customer/payment details were omitted here.

| Action | Masked AWB | Resulting shipment state |
|---|---|---|
| Reattempt | `***E6A` | `REATTEMPT_SCHEDULED`; next attempt `2026-12-26` afternoon; timeline 1 → 2 events |
| Address | `***DB7` | `NDR`; address keys include city, landmark, line1 and pincode; pincode `110016`; timeline 2 events |
| Prepaid | `***CDF` | `NDR`; payment mode `PREPAID_PENDING`; timeline 2 events |
| RTO | `***6DD` | `RTO_CONFIRMED`; timeline 2 events |
| Opt out | `***A84` | `NDR`; `opted_out=true`; timeline 2 events |

## Lost-response retry

On a separate synthetic AWB (`***381`), a custom HTTP transport let the first reattempt reach and commit at the sandbox, then discarded the response and raised a client-side read timeout. The existing TMS retry path sent a second request. Both requests carried the same `Idempotency-Key`; the retry returned a JSON shipment object. The timeline increased from one event to two, and the resulting next attempt was `2026-12-26` morning. This confirms one mutation despite the response loss.

## Scope

The app’s existing route paths and payload shapes matched the retrieved docs and the successful sandbox writes. No TMS contract was changed. This verifies the listed operations in the sandbox; it does not prove behavior under real carrier traffic or production credentials.

RTO eligibility is not defined by the available provider material or the sandbox result. The customer flow requires an explicit confirmation and reports success only after the documented `RTO_CONFIRMED` shipment status is read back. Eligibility policy remains unresolved and must be confirmed with the provider before treating this flow as policy-complete. The webhook is disabled by default; enabling it requires an authenticated upstream or a provider-supported verification mechanism.

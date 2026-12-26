import asyncio
import hashlib
import json
import math
import os
import random
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from enum import Enum

import httpx
from .identity import canonical_awb


BASE = os.getenv("TMS_BASE", "https://d2fx6o52qv8n2b.cloudfront.net")
MAX_ATTEMPTS = 6
REQUEST_TIMEOUT = 10.0
MAX_CALL_SECONDS = 30.0
MAX_RETRY_DELAY = 8.0

# Rate and lock state is per process. Multiple workers do not share the TMS quota.
CALLS, LOCKS = defaultdict(deque), defaultdict(asyncio.Lock)


def write_idempotency_key(ndr, action, body):
    raw = json.dumps([ndr["ndr_id"], action, body], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


class TMSError(Exception):
    def __init__(self, status, reason="upstream_error", may_have_committed=False):
        self.status = status
        self.reason = reason
        self.may_have_committed = may_have_committed
        super().__init__(f"TMS error {status}: {reason}")


class VerificationStatus(str, Enum):
    STATE_MATCHED = "state_matched"
    OPERATION_VERIFIED = "operation_verified"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, init=False)
class WriteResult:
    verification: VerificationStatus
    reason: str

    def __init__(self, verification: VerificationStatus, reason: str):
        object.__setattr__(self, "verification", VerificationStatus(verification))
        object.__setattr__(self, "reason", reason)

    @property
    def verified(self) -> bool:
        """True only when evidence attributes this operation, not just its state."""
        return self.verification is VerificationStatus.OPERATION_VERIFIED


@dataclass(frozen=True)
class TMSResponse:
    status: int
    body: object | None


async def throttle(key, deadline=None):
    """Allow at most 29 attempts/minute per key in this process."""
    async with LOCKS[key]:
        q = CALLS[key]
        while True:
            now = time.monotonic()
            while q and now - q[0] >= 60:
                q.popleft()
            if len(q) < 29:
                q.append(now)
                return
            wait = 60 - (now - q[0])
            if deadline is not None:
                remaining = deadline - now
                if remaining <= 0:
                    raise TMSError("deadline", "rate_limit_wait_expired")
                wait = min(wait, remaining)
            await asyncio.sleep(wait)


class TMS:
    def __init__(self, key, transport=None, backoff=1.0):
        self.key, self.transport, self.backoff = key, transport, backoff

    def _backoff_delay(self, attempt):
        base = min(0.5 * (2**attempt), MAX_RETRY_DELAY)
        return min(MAX_RETRY_DELAY, (base + random.random() * 0.25) * self.backoff)

    def _retry_after(self, value, fallback):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return fallback
        if not math.isfinite(seconds) or seconds < 0:
            return fallback
        return min(seconds, MAX_RETRY_DELAY)

    async def _request(self, method, path, body=None, idem=None, deadline=None):
        headers = {"Authorization": f"Bearer {self.key}"}
        if idem:
            headers["Idempotency-Key"] = idem
        if deadline is None:
            deadline = time.monotonic() + MAX_CALL_SECONDS
        last_status = "deadline"
        may_have_committed = False

        async with httpx.AsyncClient(
            base_url=BASE, timeout=REQUEST_TIMEOUT, transport=self.transport
        ) as client:
            for attempt in range(MAX_ATTEMPTS):
                try:
                    await throttle(self.key, deadline)
                except TMSError as error:
                    if may_have_committed:
                        raise TMSError(
                            error.status,
                            error.reason,
                            may_have_committed=True,
                        ) from None
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                fallback = self._backoff_delay(attempt)
                try:
                    response = await client.request(
                        method,
                        path,
                        json=body,
                        headers=headers,
                        timeout=min(REQUEST_TIMEOUT, remaining),
                    )
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                    # These failures occur before an HTTP request can be sent.
                    # They are safe to retry, including for a mutation.
                    last_status = "network"
                    delay = fallback
                except httpx.TransportError:
                    last_status = "network"
                    if method.upper() == "POST":
                        raise TMSError("network", "mutation_outcome_uncertain", may_have_committed=True) from None
                    may_have_committed = True
                    delay = fallback
                else:
                    status = response.status_code
                    last_status = status
                    if status == 429:
                        if method.upper() == "POST":
                            raise TMSError(status, "http_error", may_have_committed=False)
                        delay = self._retry_after(response.headers.get("Retry-After"), fallback)
                    elif 500 <= status < 600:
                        if method.upper() == "POST":
                            raise TMSError(status, "mutation_outcome_uncertain", may_have_committed=True)
                        may_have_committed = True
                        delay = fallback
                    elif 400 <= status < 500:
                        may_have_committed = method.upper() == "POST" and status == 408
                        raise TMSError(
                            status,
                            "mutation_outcome_uncertain" if may_have_committed else "http_error",
                            may_have_committed=may_have_committed,
                        )
                    elif 200 <= status < 300:
                        if not response.content:
                            return TMSResponse(status, None)
                        try:
                            data = response.json()
                        except (ValueError, UnicodeDecodeError):
                            raise TMSError(status, "malformed_json", may_have_committed=True) from None
                        if not isinstance(data, (dict, list)):
                            raise TMSError(status, "unexpected_response_shape", may_have_committed=True)
                        return TMSResponse(status, data)
                    else:
                        may_have_committed = method.upper() == "POST"
                        raise TMSError(
                            status,
                            "unexpected_http_status",
                            may_have_committed=may_have_committed,
                        )

                if attempt + 1 >= MAX_ATTEMPTS:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(delay, remaining))

        reason = "retry_deadline" if time.monotonic() >= deadline else "retry_exhausted"
        raise TMSError(last_status, reason, may_have_committed=may_have_committed)

    async def call(self, method, path, body=None, idem=None, deadline=None):
        """Return a parsed object/list, or None for an empty 2xx response."""
        result = await self._request(method, path, body, idem, deadline)
        return result.body

    async def write(self, ndr, action, body):
        """Write then verify only state shapes present in the recorded contract."""
        idem = write_idempotency_key(ndr, action, body)
        deadline = time.monotonic() + MAX_CALL_SECONDS
        try:
            await self._request(
                "POST", f"/v1/shipments/{ndr['awb']}/{action}", body, idem, deadline
            )
        except TMSError as error:
            if not error.may_have_committed:
                raise

        return await self.verify_write(ndr, action, body, deadline)

    async def verify_write(self, ndr, action, body, deadline=None):
        """Read back documented state without issuing a mutation."""
        deadline = deadline or time.monotonic() + MAX_CALL_SECONDS
        try:
            shipment = await self.shipment(ndr["awb"], deadline)
        except TMSError:
            return WriteResult(VerificationStatus.UNVERIFIED, "readback_unavailable")
        if shipment is None or not _same_awb(shipment.get("awb"), ndr["awb"]):
            return WriteResult(VerificationStatus.UNVERIFIED, "readback_awb_mismatch")

        if action == "reattempt":
            # The recorded docs name next_attempt but do not define its wire shape,
            # so date/slot cannot be compared without inventing response fields.
            if shipment.get("status") != "REATTEMPT_SCHEDULED":
                return WriteResult(VerificationStatus.UNVERIFIED, "reattempt_state_not_confirmed")
            if shipment.get("next_attempt") is None:
                return WriteResult(VerificationStatus.UNVERIFIED, "reattempt_time_not_confirmed")
            return WriteResult(VerificationStatus.UNVERIFIED, "reattempt_date_slot_shape_undocumented")
        if action == "address":
            actual = shipment.get("address")
            if not isinstance(actual, dict):
                return WriteResult(VerificationStatus.UNVERIFIED, "address_readback_inconclusive")
            fields = ("line1", "landmark", "city", "pincode")
            if any(actual.get(field) != body.get(field) for field in fields):
                return WriteResult(VerificationStatus.UNVERIFIED, "address_state_not_confirmed")
            return WriteResult(VerificationStatus.STATE_MATCHED, "address_state_matched")
        if action == "payment-mode":
            if shipment.get("payment_mode") == "PREPAID_PENDING":
                return WriteResult(VerificationStatus.STATE_MATCHED, "payment_mode_state_matched")
            return WriteResult(VerificationStatus.UNVERIFIED, "payment_mode_not_confirmed")
        if action == "rto":
            if shipment.get("status") == "RTO_CONFIRMED":
                return WriteResult(VerificationStatus.STATE_MATCHED, "rto_state_matched")
            return WriteResult(VerificationStatus.UNVERIFIED, "rto_state_not_confirmed")
        if action == "opt-out":
            if shipment.get("opted_out") is True:
                return WriteResult(VerificationStatus.STATE_MATCHED, "opt_out_state_matched")
            return WriteResult(VerificationStatus.UNVERIFIED, "opt_out_not_confirmed")
        return WriteResult(VerificationStatus.UNVERIFIED, "operation_readback_unsupported")

    async def ndr(self, awb):
        response = await self.call("GET", f"/v1/ndr?awb={awb}")
        matches = [row for row in rows(response) if _same_awb(row.get("awb"), awb)]
        return validate_ndr(matches[0]) if matches else None

    async def shipment(self, awb, deadline=None):
        response = await self.call("GET", f"/v1/shipments/{awb}", deadline=deadline)
        if not isinstance(response, dict) or not isinstance(response.get("awb"), str):
            raise TMSError(200, "unexpected_shipment_response")
        return response

    async def open_ndrs(self):
        page = 1
        seen_pages = set()
        while page is not None:
            if page in seen_pages:
                raise TMSError(200, "repeated_pagination_page")
            seen_pages.add(page)
            response = await self.call(
                "GET", f"/v1/ndr?status=open&page={page}&per_page=50"
            )
            if not isinstance(response, dict) or not isinstance(response.get("data"), list):
                raise TMSError(200, "unexpected_ndr_page")
            if "next_page" not in response:
                raise TMSError(200, "missing_next_page")
            for row in response["data"]:
                yield validate_ndr(row)
            next_page = response["next_page"]
            if next_page is not None and (type(next_page) is not int or next_page < 1):
                raise TMSError(200, "invalid_next_page")
            page = next_page


def rows(response):
    if isinstance(response, list):
        result = response
    elif isinstance(response, dict) and isinstance(response.get("awb"), str):
        result = [response]
    else:
        raise TMSError(200, "unexpected_ndr_response")
    if any(not isinstance(row, dict) or not isinstance(row.get("awb"), str) for row in result):
        raise TMSError(200, "unexpected_ndr_row")
    return result


def _same_awb(left, right) -> bool:
    try:
        return canonical_awb(left) == canonical_awb(right)
    except (TypeError, ValueError):
        return False


def validate_ndr(row):
    if (
        not isinstance(row, dict)
        or not isinstance(row.get("ndr_id"), str)
        or not row["ndr_id"]
        or not isinstance(row.get("awb"), str)
        or not row["awb"]
        or not isinstance(row.get("reason_code"), str)
        or not isinstance(row.get("customer"), dict)
        or not isinstance(row.get("address"), dict)
    ):
        raise TMSError(200, "unexpected_ndr_row")
    return row

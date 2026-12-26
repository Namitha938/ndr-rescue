import asyncio
import uuid

import httpx
import pytest

from app import tms
from app.tms import TMSError, TMS, VerificationStatus


def no_throttle(monkeypatch):
    async def skip(key, deadline=None):
        return None

    monkeypatch.setattr(tms, "throttle", skip)


def test_retries_429_500_and_network_timeout(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    async def no_wait(_):
        return None

    monkeypatch.setattr(tms.asyncio, "sleep", no_wait)

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        if len(calls) == 2:
            return httpx.Response(500)
        if len(calls) == 3:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0).call(
            "GET", "/v1/ndr"
        )

    assert asyncio.run(scenario()) == {"ok": True}
    assert len(calls) == 4


@pytest.mark.parametrize("status", [401, 403, 404, 422])
def test_permanent_4xx_errors_are_not_retried(monkeypatch, status):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(status)

    async def scenario():
        with pytest.raises(TMSError) as error:
            await TMS("test-key", httpx.MockTransport(respond)).call("GET", "/v1/ndr")
        assert error.value.status == status
        assert error.value.may_have_committed is False

    asyncio.run(scenario())
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("retry_after", "expected_delay"),
    [("999", 8.0), ("not-a-number", 0.05)],
)
def test_retry_after_is_bounded_and_malformed_value_uses_backoff(
    monkeypatch, retry_after, expected_delay
):
    no_throttle(monkeypatch)
    monkeypatch.setattr(tms.random, "random", lambda: 0)
    delays = []

    async def capture(delay):
        delays.append(delay)

    monkeypatch.setattr(tms.asyncio, "sleep", capture)
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": retry_after})
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0.1).call(
            "GET", "/v1/ndr"
        )

    assert asyncio.run(scenario()) == {"ok": True}
    assert delays == [expected_delay]


def test_retry_deadline_bounds_total_retry_wait(monkeypatch):
    no_throttle(monkeypatch)
    clock = [0.0]
    delays = []
    monkeypatch.setattr(tms, "MAX_CALL_SECONDS", 1.0)
    monkeypatch.setattr(tms.time, "monotonic", lambda: clock[0])

    async def advance(delay):
        delays.append(delay)
        clock[0] += delay

    monkeypatch.setattr(tms.asyncio, "sleep", advance)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "600"})

    async def scenario():
        with pytest.raises(TMSError) as error:
            await TMS("test-key", httpx.MockTransport(respond)).call("GET", "/v1/ndr")
        assert error.value.reason == "retry_deadline"

    asyncio.run(scenario())
    assert sum(delays) <= 1.0
    assert len(calls) == 1


def test_retry_exhaustion_after_5xx_is_bounded(monkeypatch):
    no_throttle(monkeypatch)

    async def no_wait(_):
        return None

    monkeypatch.setattr(tms.asyncio, "sleep", no_wait)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(503)

    async def scenario():
        with pytest.raises(TMSError) as error:
            await TMS("test-key", httpx.MockTransport(respond), backoff=0).call(
                "GET", "/v1/ndr"
            )
        assert error.value.status == 503
        assert error.value.may_have_committed is True

    asyncio.run(scenario())
    assert len(calls) == tms.MAX_ATTEMPTS


def test_network_timeout_retry_exhaustion_is_bounded(monkeypatch):
    no_throttle(monkeypatch)

    async def no_wait(_):
        return None

    monkeypatch.setattr(tms.asyncio, "sleep", no_wait)
    calls = []

    def respond(request):
        calls.append(request)
        raise httpx.ReadTimeout("timeout", request=request)

    async def scenario():
        with pytest.raises(TMSError) as error:
            await TMS("test-key", httpx.MockTransport(respond), backoff=0).call(
                "GET", "/v1/ndr"
            )
        assert error.value.status == "network"
        assert error.value.may_have_committed is True

    asyncio.run(scenario())
    assert len(calls) == tms.MAX_ATTEMPTS


def test_open_ndrs_follows_documented_page_contract(monkeypatch):
    no_throttle(monkeypatch)
    calls = []
    def ndr_row(ndr_id, awb):
        return {
            "ndr_id": ndr_id,
            "awb": awb,
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {"preferred_language": "en"},
            "address": {"city": "Pune"},
        }

    def respond(request):
        calls.append(request)
        page = request.url.params["page"]
        if page == "1":
            return httpx.Response(
                200, json={"data": [ndr_row("N1", "A1")], "next_page": 2}
            )
        return httpx.Response(
            200, json={"data": [ndr_row("N2", "A2")], "next_page": None}
        )

    async def scenario():
        return [row async for row in TMS("test-key", httpx.MockTransport(respond)).open_ndrs()]

    rows = asyncio.run(scenario())
    assert [row["ndr_id"] for row in rows] == ["N1", "N2"]
    assert [request.url.params["page"] for request in calls] == ["1", "2"]
    assert all(request.url.params["per_page"] == "50" for request in calls)


def test_unexpected_pagination_shape_fails_instead_of_stopping_silently(monkeypatch):
    no_throttle(monkeypatch)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": []}))

    async def scenario():
        with pytest.raises(TMSError) as error:
            _ = [row async for row in TMS("test-key", transport).open_ndrs()]
        assert error.value.reason == "missing_next_page"

    asyncio.run(scenario())


def test_rate_limiter_waits_at_limit(monkeypatch):
    key = f"limit-{uuid.uuid4()}"
    queue = tms.CALLS[key]
    now = tms.time.monotonic()
    queue.extend([now] * 29)
    waits = []

    async def advance_window(seconds):
        waits.append(seconds)
        queue[0] = tms.time.monotonic() - 60

    monkeypatch.setattr(tms.asyncio, "sleep", advance_window)
    asyncio.run(tms.throttle(key))
    assert len(waits) == 1
    assert waits[0] > 0
    assert len(queue) == 29


def test_empty_and_202_responses_are_not_assumed_to_be_verified():
    async def scenario():
        empty = await TMS(
            "test-key", httpx.MockTransport(lambda request: httpx.Response(204))
        ).call("POST", "/v1/shipments/A1/rto")
        accepted = await TMS(
            "test-key", httpx.MockTransport(
                lambda request: httpx.Response(202, json={"accepted": True})
            )
        ).call("POST", "/v1/shipments/A1/rto")
        return empty, accepted

    empty, accepted = asyncio.run(scenario())
    assert empty is None
    assert accepted == {"accepted": True}


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx.Response(200, text="not json"), "malformed_json"),
        (httpx.Response(200, json="unexpected scalar"), "unexpected_response_shape"),
    ],
)
def test_malformed_json_and_unexpected_json_shape_are_rejected(monkeypatch, response, reason):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request)
        return response

    async def scenario():
        with pytest.raises(TMSError) as error:
            await TMS("test-key", httpx.MockTransport(respond)).call("GET", "/v1/ndr")
        assert error.value.reason == reason

    asyncio.run(scenario())
    assert len(calls) == 1


def shipment(awb="A1", **values):
    return {"awb": awb, **values}


def test_write_reports_rto_state_match_after_empty_response(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(204)
        return httpx.Response(200, json=shipment(status="RTO_CONFIRMED"))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "customer refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.STATE_MATCHED
    assert result.verified is False
    assert [request.method for request in calls] == ["POST", "GET"]
    assert calls[1].url.path == "/v1/shipments/A1"


def test_202_write_reports_state_match_only_after_readback(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"accepted": True})
        return httpx.Response(200, json=shipment(payment_mode="PREPAID_PENDING"))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).write(
            {"ndr_id": "N1", "awb": "A1"}, "payment-mode", {"mode": "prepaid"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.STATE_MATCHED
    assert result.verified is False
    assert [request.method for request in calls] == ["POST", "GET"]


def test_address_write_reports_exact_field_state_match(monkeypatch):
    no_throttle(monkeypatch)
    expected = {"line1": "Example Road", "landmark": "Example Shop", "city": "Pune", "pincode": "560001"}

    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json={})
        return httpx.Response(200, json=shipment(address=expected))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).write(
            {"ndr_id": "N1", "awb": "A1"}, "address", expected
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.STATE_MATCHED
    assert result.verified is False


def test_mismatched_readback_is_unverified(monkeypatch):
    no_throttle(monkeypatch)

    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json={})
        return httpx.Response(200, json=shipment(status="NDR"))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verified is False
    assert result.reason == "rto_state_not_confirmed"


def test_unavailable_readback_is_inconclusive(monkeypatch):
    no_throttle(monkeypatch)

    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json={})
        return httpx.Response(403)

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).write(
            {"ndr_id": "N1", "awb": "A1"}, "opt-out", {}
        )

    result = asyncio.run(scenario())
    assert result.verified is False
    assert result.reason == "readback_unavailable"


@pytest.mark.parametrize("readback", [None, {"status": "RTO_CONFIRMED"}])
def test_unexpected_readback_shapes_are_inconclusive(monkeypatch, readback):
    no_throttle(monkeypatch)

    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json={})
        return httpx.Response(204) if readback is None else httpx.Response(200, json=readback)

    async def scenario():
        result = await TMS("test-key", httpx.MockTransport(respond)).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )
        assert result.verified is False
        assert result.reason == "readback_unavailable"

    asyncio.run(scenario())


def test_opt_out_readback_is_only_a_state_match(monkeypatch):
    no_throttle(monkeypatch)

    def respond(request):
        if request.method == "POST":
            return httpx.Response(202)
        return httpx.Response(200, json=shipment(opted_out=True))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).write(
            {"ndr_id": "N1", "awb": "A1"}, "opt-out", {}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.STATE_MATCHED
    assert result.verified is False
    assert result.reason == "opt_out_state_matched"


def test_preexisting_matching_state_is_not_attributed_to_operation(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request.method)
        return httpx.Response(200, json=shipment(payment_mode="PREPAID_PENDING"))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).verify_write(
            {"ndr_id": "N1", "awb": "A1"}, "payment-mode", {"mode": "prepaid"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.STATE_MATCHED
    assert result.verified is False
    assert calls == ["GET"]


def test_reattempt_remains_unverified_without_documented_next_attempt_shape(monkeypatch):
    no_throttle(monkeypatch)
    methods = []

    def respond(request):
        methods.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json={})
        return httpx.Response(
            200, json=shipment(status="REATTEMPT_SCHEDULED", next_attempt={"opaque": True})
        )

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).write(
            {"ndr_id": "N1", "awb": "A1"},
            "reattempt", {"date": "2031-02-03", "slot": "afternoon", "note": "confirmed"},
        )

    result = asyncio.run(scenario())
    assert result.verified is False
    assert result.reason == "reattempt_date_slot_shape_undocumented"
    assert methods == ["POST", "GET"]


def test_lost_write_response_reads_back_without_second_post(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=shipment(status="RTO_CONFIRMED"))
        raise httpx.ReadTimeout("response lost", request=request)

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.STATE_MATCHED
    assert result.verified is False
    assert [request.method for request in calls] == ["POST", "GET"]


def test_uncertain_write_with_unchanged_state_is_unverified_without_retry(monkeypatch):
    no_throttle(monkeypatch)
    async def no_wait(_delay):
        return None

    monkeypatch.setattr(tms.asyncio, "sleep", no_wait)
    calls = []

    def respond(request):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=shipment(status="IN_TRANSIT"))
        return httpx.Response(503)

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.UNVERIFIED
    assert result.verified is False
    assert result.reason == "rto_state_not_confirmed"
    assert [request.method for request in calls] == ["POST", "GET"]


def test_lost_response_with_inconclusive_readback_has_one_post(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json=shipment(status="IN_TRANSIT"))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.UNVERIFIED
    assert calls == ["POST", "GET"]


def test_readback_failure_keeps_uncertain_result_and_has_one_post(monkeypatch):
    no_throttle(monkeypatch)
    async def no_wait(_delay):
        return None

    monkeypatch.setattr(tms.asyncio, "sleep", no_wait)
    calls = []

    def respond(request):
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("response lost", request=request)
        raise httpx.ConnectError("readback unavailable", request=request)

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.UNVERIFIED
    assert result.reason == "readback_unavailable"
    assert calls.count("POST") == 1
    assert calls.count("GET") == 6


def test_permanent_4xx_does_not_readback_or_retry_post(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request.method)
        return httpx.Response(422)

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    with pytest.raises(TMSError) as error:
        asyncio.run(scenario())
    assert error.value.may_have_committed is False
    assert calls == ["POST"]


def test_post_rate_limit_is_not_retried_without_verified_contract(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request.method)
        return httpx.Response(429)

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    with pytest.raises(TMSError) as error:
        asyncio.run(scenario())
    assert error.value.may_have_committed is False
    assert calls == ["POST"]


def test_connect_failure_before_send_can_retry_post(monkeypatch):
    no_throttle(monkeypatch)
    calls = []

    def respond(request):
        calls.append(request.method)
        if request.method == "POST" and calls.count("POST") == 1:
            raise httpx.ConnectError("connection refused", request=request)
        if request.method == "POST":
            return httpx.Response(200, json={})
        return httpx.Response(200, json=shipment(status="RTO_CONFIRMED"))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond), backoff=0).write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.STATE_MATCHED
    assert calls == ["POST", "POST", "GET"]


@pytest.mark.parametrize("response_awb", [" a1 ", "A1"])
def test_tms_readback_identity_uses_canonical_awb(response_awb, monkeypatch):
    no_throttle(monkeypatch)

    def respond(request):
        return httpx.Response(200, json=shipment(awb=response_awb, status="RTO_CONFIRMED"))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).verify_write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.STATE_MATCHED


def test_tms_readback_rejects_genuinely_different_awb(monkeypatch):
    no_throttle(monkeypatch)

    def respond(request):
        return httpx.Response(200, json=shipment(awb="A2", status="RTO_CONFIRMED"))

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).verify_write(
            {"ndr_id": "N1", "awb": "A1"}, "rto", {"reason": "refusal"}
        )

    result = asyncio.run(scenario())
    assert result.verification is VerificationStatus.UNVERIFIED
    assert result.reason == "readback_awb_mismatch"


def test_ndr_lookup_matches_canonical_awb(monkeypatch):
    no_throttle(monkeypatch)

    def respond(request):
        return httpx.Response(200, json=[{
            "ndr_id": "N1", "awb": " a1 ", "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {}, "address": {},
        }])

    async def scenario():
        return await TMS("test-key", httpx.MockTransport(respond)).ndr("A1")

    result = asyncio.run(scenario())
    assert result["ndr_id"] == "N1"
    assert result["awb"] == " a1 "

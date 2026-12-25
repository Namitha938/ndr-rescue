import asyncio
import uuid

import httpx
import pytest

from app import tms
from app.tms import TMS, TMSError


def test_retries_429_500_and_network_timeout(monkeypatch):
    calls = []

    async def no_throttle(key):
        return None

    monkeypatch.setattr(tms, "throttle", no_throttle)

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
        result = await TMS("retry-key", httpx.MockTransport(respond), backoff=0).call(
            "GET", "/v1/ndr"
        )
        assert result == {"ok": True}

    asyncio.run(scenario())
    assert len(calls) == 4


def test_non_retryable_4xx_returns_without_repeating(monkeypatch):
    calls = []

    async def no_throttle(key):
        return None

    monkeypatch.setattr(tms, "throttle", no_throttle)

    def respond(request):
        calls.append(request)
        return httpx.Response(422)

    async def scenario():
        with pytest.raises(TMSError) as error:
            await TMS("client-error-key", httpx.MockTransport(respond), backoff=0).call(
                "GET", "/v1/pincodes/000000"
            )
        assert error.value.status == 422

    asyncio.run(scenario())
    assert len(calls) == 1


def test_open_ndrs_follows_existing_page_contract(monkeypatch):
    calls = []

    async def no_throttle(key):
        return None

    monkeypatch.setattr(tms, "throttle", no_throttle)

    def respond(request):
        calls.append(request)
        page = request.url.params["page"]
        if page == "1":
            return httpx.Response(
                200, json={"data": [{"ndr_id": "N1", "awb": "A1"}], "next_page": 2}
            )
        return httpx.Response(
            200, json={"data": [{"ndr_id": "N2", "awb": "A2"}], "next_page": None}
        )

    async def scenario():
        return [x async for x in TMS("pages-key", httpx.MockTransport(respond)).open_ndrs()]

    rows = asyncio.run(scenario())
    assert [x["ndr_id"] for x in rows] == ["N1", "N2"]
    assert [x.url.params["page"] for x in calls] == ["1", "2"]
    assert all(x.url.params["per_page"] == "50" for x in calls)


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


def test_write_retry_reuses_idempotency_key_after_lost_response(monkeypatch):
    keys = []
    calls = []

    async def no_throttle(key):
        return None

    monkeypatch.setattr(tms, "throttle", no_throttle)

    def respond(request):
        calls.append(request)
        keys.append(request.headers["Idempotency-Key"])
        if len(calls) == 1:
            raise httpx.ReadTimeout("TMS committed but response was lost", request=request)
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        return await TMS("write-key", httpx.MockTransport(respond), backoff=0).write(
            {"ndr_id": "N1", "awb": "A1"}, "reattempt", {"date": "2030-01-01"}
        )

    assert asyncio.run(scenario()) == {"ok": True}
    assert len(keys) == 2
    assert keys[0] == keys[1]


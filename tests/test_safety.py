import asyncio
import time

import pytest

from app import main
from app.agent import handle
from app.tms import TMSError, VerificationStatus, WriteResult


def _db(monkeypatch):
    db = main.Database(":memory:")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    return db


@pytest.mark.parametrize(
    "response",
    [
        {"pincode": "560001", "valid": True, "serviceable": False},
        {"pincode": "560001", "valid": True},
        {"pincode": "560001", "valid": False, "serviceable": True},
        {"pincode": "560002", "valid": True, "serviceable": True},
    ],
)
def test_address_requires_explicit_serviceability_true(response):
    class FakeTMS:
        def __init__(self):
            self.writes = []

        async def call(self, *args):
            return response

        async def write(self, *args):
            self.writes.append(args)
            return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock_operation_evidence")

    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()
    out = asyncio.run(
        handle(c, "Full address: Flat 302, Shanti Apartments, near SBI ATM, pincode 560001", tms)
    )
    assert "not valid" in out[0]
    assert tms.writes == []
    assert c["status"] == "open"


@pytest.mark.parametrize("response", [None, [], "malformed-shape"])
def test_address_handles_unexpected_pincode_response_shapes(response):
    class FakeTMS:
        def __init__(self):
            self.writes = []

        async def call(self, *args):
            return response

        async def write(self, *args):
            self.writes.append(args)
            return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock_operation_evidence")

    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()
    reply = asyncio.run(
        handle(c, "Full address: Unit 302, Example Road, near Example Shop, pincode 560001", tms)
    )
    assert "not valid" in reply[0]
    assert tms.writes == []


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        ("en", "I want a refund"),
        ("hinglish", "Discount do toh le lunga"),
        ("hi", "छूट दो तो ले लूँगा।"),
        ("ta", "தள்ளுபடி கொடுத்தால் வாங்குகிறேன்."),
    ],
)
def test_discount_and_refund_requests_never_write(lang, text):
    class FakeTMS:
        def __init__(self):
            self.writes = []

        async def write(self, *args):
            self.writes.append(args)
            return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock_operation_evidence")

    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Bengaluru"}},
        "lang": lang,
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()
    asyncio.run(handle(c, text, tms))
    assert tms.writes == []


def test_human_takeover_silences_automated_agent():
    class FakeTMS:
        async def write(self, *args):
            raise AssertionError("human-held conversation must not write")

    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "human",
        "pending": {"action": "rto", "body": {}},
    }
    assert asyncio.run(handle(c, "yes", FakeTMS())) == []


def test_unverified_write_never_returns_success_or_resolved_status():
    class FakeTMS:
        async def write(self, *args):
            return WriteResult(VerificationStatus.UNVERIFIED, "state_not_confirmed")

    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "open",
        "pending": {"action": "rto", "body": {"reason": "refusal"}},
    }
    reply = asyncio.run(handle(c, "yes", FakeTMS()))
    assert c["status"] == "human"
    assert c.get("outcome") is None
    assert "could not confirm" in reply[0].lower()


def test_rto_unresolved_policy_stays_behind_confirmation_and_human_review():
    class FakeTMS:
        def __init__(self):
            self.writes = []

        async def write(self, *args):
            self.writes.append(args)
            return WriteResult(VerificationStatus.UNVERIFIED, "rto_state_not_confirmed")

    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()
    asyncio.run(handle(c, "Please return it", tms))
    assert c["pending"]["action"] == "rto"
    assert tms.writes == []

    response = asyncio.run(handle(c, "yes", tms))
    assert len(tms.writes) == 1
    assert tms.writes[0][1] == "rto"
    assert c["status"] == "human"
    assert c.get("outcome") is None
    assert c["human_reason"] == "tms_write_unverified"
    assert "could not confirm" in response[0].lower()


@pytest.mark.parametrize(
    ("customer_text", "expected_action", "expected_body"),
    [
        (
            "Full address: Unit 302, Example Road, near Example Shop, pincode 560001",
            "address",
            {"line1": "Unit 302, Example Road", "landmark": "Example Shop", "pincode": "560001", "city": "Bengaluru"},
        ),
        ("I want to pay online", "payment-mode", {"mode": "prepaid"}),
    ],
)
def test_address_and_prepaid_require_confirmation_and_verified_write(
    customer_text, expected_action, expected_body
):
    class FakeTMS:
        def __init__(self):
            self.writes = []

        async def call(self, *args):
            return {"pincode": "560001", "valid": True, "serviceable": True}

        async def write(self, ndr, action, body):
            self.writes.append((action, body))
            return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock_operation_evidence")

    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()

    async def scenario():
        await handle(c, customer_text, tms)
        assert c["pending"]["action"] == expected_action
        assert tms.writes == []
        await handle(c, "yes", tms)
        assert tms.writes == [(expected_action, expected_body)]
        assert c["status"] == "resolved"

    asyncio.run(scenario())


def test_reminder_runs_once_then_escalates(monkeypatch):
    db = _db(monkeypatch)
    monkeypatch.setenv("REMINDER_SECONDS", "60")
    conv = {
        "id": "C1",
        "ndr": {"ndr_id": "N1", "awb": "A1", "reason_code": "CUSTOMER_NOT_REACHABLE", "customer": {"preferred_language": "en"}, "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "open",
        "outcome": None,
        "pending": None,
        "created": 1,
        "last": 1,
        "reminded": False,
        "timeline": [],
    }
    main.save(conv)
    try:
        asyncio.run(main.reminders(now=62))
        once = main.load("C1")
        assert once["reminded"] is True
        assert once["status"] == "open"
        assert sum(e["who"] == "agent" for e in once["timeline"]) == 1

        asyncio.run(main.reminders(now=123))
        twice = main.load("C1")
        assert twice["status"] == "human"
        assert sum(e["who"] == "agent" for e in twice["timeline"]) == 1
    finally:
        db.close()


def test_stop_remains_suppressed_if_tms_opt_out_write_fails(monkeypatch):
    db = _db(monkeypatch)
    conv = {
        "id": "C1",
        "ndr": {"ndr_id": "N1", "awb": "A1", "reason_code": "CUSTOMER_NOT_REACHABLE", "customer": {"preferred_language": "en"}, "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "open",
        "outcome": None,
        "pending": None,
        "created": time.time(),
        "last": time.time(),
        "reminded": False,
        "timeline": [],
    }
    main.save(conv)
    main.KEYS["C1"] = "stop-key"

    class FakeTMS:
        def __init__(self, key):
            assert key == "stop-key"

        async def write(self, *args):
            raise TMSError(503)

    monkeypatch.setattr(main, "TMS", FakeTMS)
    try:
        first = asyncio.run(main.customer("C1", "STOP"))
        assert first and "not confirmed" in first[0].lower()
        assert main.load("C1")["status"] == "opted_out"
        assert main.load("C1")["tms_opt_out_sync"] == "failed"
        assert asyncio.run(main.customer("C1", "please help")) == []
    finally:
        db.close()


def test_stop_remains_local_if_no_tms_key_is_configured(monkeypatch):
    db = _db(monkeypatch)
    monkeypatch.delenv("TMS_API_KEY", raising=False)
    conv = {
        "id": "C1",
        "ndr": {"ndr_id": "N1", "awb": "A1", "reason_code": "CUSTOMER_NOT_REACHABLE", "customer": {"preferred_language": "en"}, "address": {"city": "Bengaluru"}},
        "lang": "en",
        "status": "open",
        "outcome": None,
        "pending": None,
        "created": time.time(),
        "last": time.time(),
        "reminded": False,
        "timeline": [],
    }
    main.save(conv)
    try:
        response = asyncio.run(main.customer("C1", "STOP"))
        saved = main.load("C1")
        assert saved["status"] == "opted_out"
        assert saved["tms_opt_out_sync"] == "failed"
        assert response and "not confirmed" in response[0].lower()
        assert asyncio.run(main.customer("C1", "hello")) == []
    finally:
        db.close()


import asyncio
import sqlite3
import time

import pytest

from app import main
from app.agent import handle
from app.tms import TMSError


def _db(monkeypatch):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("create table conv(id text primary key, awb text, data text)")
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    return db


@pytest.mark.parametrize("response", [{"serviceable": False}, {}])
def test_address_requires_explicit_serviceability_true(response):
    class FakeTMS:
        def __init__(self):
            self.writes = []

        async def call(self, *args):
            return response

        async def write(self, *args):
            self.writes.append(args)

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
        assert first and "opted out" in first[0].lower()
        assert main.load("C1")["status"] == "opted_out"
        assert asyncio.run(main.customer("C1", "please help")) == []
    finally:
        db.close()


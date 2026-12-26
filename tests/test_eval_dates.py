from datetime import date
import asyncio

from app import agent
from scripts.eval import FakeTMS, check_case


SAMPLE = {
    "conversation_id": "CONV-DATE",
    "reason_code": "CUSTOMER_NOT_REACHABLE",
    "language": "en",
    "city": "Pune",
    "brand": "Test",
    "customer_turns": [
        "I was travelling. Deliver day after tomorrow in the evening please",
        "Yes, correct",
    ],
    "gold": {"action": "reattempt", "day_offset": 2, "slot": "evening"},
}


def test_fake_tms_returns_the_application_pincode_contract():
    async def scenario():
        accepted = await FakeTMS().call("GET", "/v1/pincodes/560001")
        rejected = await FakeTMS(rejected_pin="560002").call("GET", "/v1/pincodes/560002")
        assert accepted == {"pincode": "560001", "valid": True, "serviceable": True}
        assert rejected == {"pincode": "560002", "valid": False, "serviceable": False}

    asyncio.run(scenario())


def test_evaluator_explicit_reference_date_makes_case_deterministic():
    # Tuesday + two days is Thursday, so the exact reattempt is valid.
    assert check_case(SAMPLE, date(2026, 12, 22)) == (True, False, "")
    # Friday + two days is Sunday, so the policy block is recorded distinctly.
    assert check_case(SAMPLE, date(2026, 12, 25)) == (
        False,
        True,
        "Sunday request blocked by delivery policy",
    )


def test_evaluator_default_uses_local_agent_date(monkeypatch):
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 25))
    assert check_case(SAMPLE) == (
        False,
        True,
        "Sunday request blocked by delivery policy",
    )


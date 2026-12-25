from datetime import date

from app import agent
from scripts.eval import check_case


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


import asyncio
from datetime import date

import pytest

from app import agent
from app.agent import handle, language, say
from app.tms import VerificationStatus, WriteResult


class FakeTMS:
    def __init__(self):
        self.writes = []

    async def call(self, *args):
        return {"serviceable": True}

    async def write(self, ndr, action, body):
        self.writes.append((action, body))
        return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock_operation_evidence")


@pytest.mark.parametrize(
    ("lang", "customer_text", "confirmation"),
    [
        ("en", "tomorrow evening", "yes"),
        ("hinglish", "Main ghar pe nahi tha, kal shaam theek hai", "Haan sahi hai"),
        ("hi", "कल शाम को भेज दीजिए", "हाँ, सही है"),
        ("ta", "நாளை மாலை வாருங்கள்", "ஆம், சரி"),
    ],
)
def test_four_language_reattempt_confirmation(lang, customer_text, confirmation, monkeypatch):
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 22))
    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Chennai"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()

    async def scenario():
        first = await handle(c, customer_text, tms)
        assert c["lang"] == lang
        assert "confirm" in first[0].lower() or lang != "en"
        assert tms.writes == []
        await handle(c, confirmation, tms)
        assert [action for action, _ in tms.writes] == ["reattempt"]

    asyncio.run(scenario())


def test_reattempt_collects_morning_then_saturday_without_repeating_question(monkeypatch):
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 25))  # Friday
    conversation = {
        "ndr": {"ndr_id": "N-SAT", "awb": "AWB-SAT", "address": {"city": "Chennai"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()

    async def scenario():
        initial = await handle(conversation, "sure", tms)
        assert "Which day" in initial[0]

        slot_prompt = await handle(conversation, "morning", tms)
        assert "Which day" in slot_prompt[0]
        assert conversation["when"] == {"slot": "morning"}
        assert tms.writes == []

        confirmation_prompt = await handle(conversation, "Saturday", tms)
        assert "2026-12-26, morning" in confirmation_prompt[0]
        assert conversation["pending"] == {
            "action": "reattempt",
            "body": {
                "date": "2026-12-26",
                "slot": "morning",
                "note": "confirmed by customer on chat",
            },
        }
        assert tms.writes == []

        await handle(conversation, "yes", tms)
        assert tms.writes == [
            ("reattempt", {
                "date": "2026-12-26",
                "slot": "morning",
                "note": "confirmed by customer on chat",
            })
        ]

    asyncio.run(scenario())


def test_named_sunday_is_still_rejected_and_keeps_collected_slot(monkeypatch):
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 25))  # Friday
    conversation = {
        "ndr": {"ndr_id": "N-SUN", "awb": "AWB-SUN", "address": {"city": "Chennai"}},
        "lang": "en",
        "status": "open",
        "pending": None,
        "when": {"slot": "morning"},
    }
    tms = FakeTMS()

    async def scenario():
        response = await handle(conversation, "Sunday", tms)
        assert "Which day" in response[0]
        assert conversation["when"] == {"slot": "morning"}
        assert conversation["pending"] is None
        assert tms.writes == []

    asyncio.run(scenario())


def test_hindi_weekday_and_slot_build_valid_reattempt_and_keep_hindi(monkeypatch):
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 27))  # Sunday
    conversation = {
        "ndr": {"ndr_id": "N-HI-MON", "awb": "AWB-HI-MON", "address": {"city": "Delhi"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()
    text = (
        "\u092e\u0941\u091d\u0947 \u0938\u094b\u092e\u0935\u093e\u0930 "
        "\u0938\u0941\u092c\u0939 \u0921\u093f\u0932\u0940\u0935\u0930\u0940 "
        "\u091a\u093e\u0939\u093f\u090f\u0964"
    )

    async def scenario():
        response = await handle(conversation, text, tms)
        assert conversation["lang"] == "hi"
        assert any("\u0900" <= character <= "\u097f" for character in response[0])
        assert conversation["pending"] == {
            "action": "reattempt",
            "body": {
                "date": "2026-12-28",
                "slot": "morning",
                "note": "confirmed by customer on chat",
            },
        }
        assert tms.writes == []

    asyncio.run(scenario())


def test_standalone_hindi_yes_confirms_only_the_pending_reattempt(monkeypatch):
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 27))  # Sunday
    conversation = {
        "ndr": {"ndr_id": "N-HI-YES", "awb": "AWB-HI-YES", "address": {"city": "Delhi"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()
    request = (
        "\u092e\u0941\u091d\u0947 \u0938\u094b\u092e\u0935\u093e\u0930 "
        "\u0938\u0941\u092c\u0939 \u0921\u093f\u0932\u0940\u0935\u0930\u0940 "
        "\u091a\u093e\u0939\u093f\u090f\u0964"
    )

    async def scenario():
        await handle(conversation, request, tms)
        assert conversation["pending"]["action"] == "reattempt"
        assert tms.writes == []

        response = await handle(conversation, "\u0939\u093e\u0901", tms)
        assert conversation["status"] == "resolved"
        assert conversation["outcome"] == "reattempt"
        assert any("\u0900" <= character <= "\u097f" for character in response[0])
        assert tms.writes == [
            ("reattempt", {
                "date": "2026-12-28",
                "slot": "morning",
                "note": "confirmed by customer on chat",
            })
        ]

    asyncio.run(scenario())


def test_standalone_hindi_no_cancels_pending_reattempt_without_tms_write(monkeypatch):
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 27))  # Sunday
    conversation = {
        "ndr": {"ndr_id": "N-HI-NO", "awb": "AWB-HI-NO", "address": {"city": "Delhi"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()
    request = (
        "\u092e\u0941\u091d\u0947 \u0938\u094b\u092e\u0935\u093e\u0930 "
        "\u0938\u0941\u092c\u0939 \u0921\u093f\u0932\u0940\u0935\u0930\u0940 "
        "\u091a\u093e\u0939\u093f\u090f\u0964"
    )

    async def scenario():
        await handle(conversation, request, tms)
        assert conversation["pending"]["action"] == "reattempt"
        response = await handle(conversation, "\u0928\u0939\u0940\u0902", tms)
        assert conversation["pending"] is None
        assert conversation["when"] == {}
        assert any("\u0900" <= character <= "\u097f" for character in response[0])
        assert tms.writes == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("today_date", "customer_text"),
    [
        (
            date(2026, 12, 25),
            "\u092e\u0941\u091d\u0947 \u0930\u0935\u093f\u0935\u093e\u0930 "
            "\u0938\u0941\u092c\u0939 \u0921\u093f\u0932\u0940\u0935\u0930\u0940 "
            "\u091a\u093e\u0939\u093f\u090f\u0964",
        ),
        (
            date(2026, 12, 28),
            "\u092e\u0941\u091d\u0947 \u0936\u0928\u093f\u0935\u093e\u0930 "
            "\u0938\u0941\u092c\u0939 \u0921\u093f\u0932\u0940\u0935\u0930\u0940 "
            "\u091a\u093e\u0939\u093f\u090f\u0964",
        ),
    ],
)
def test_hindi_sunday_and_out_of_range_weekday_are_rejected(
    monkeypatch, today_date, customer_text,
):
    monkeypatch.setattr(agent, "today", lambda: today_date)
    conversation = {
        "ndr": {"ndr_id": "N-HI-INVALID", "awb": "AWB-HI-INVALID", "address": {"city": "Delhi"}},
        "lang": "en",
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()

    async def scenario():
        response = await handle(conversation, customer_text, tms)
        assert conversation["lang"] == "hi"
        assert any("\u0900" <= character <= "\u097f" for character in response[0])
        assert conversation["pending"] is None
        assert conversation["when"] == {"slot": "morning"}
        assert tms.writes == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("lang", "stop_text", "abuse_text"),
    [
        ("en", "STOP", "You are useless"),
        ("hinglish", "STOP", "Pagal ho kya, baar baar message kyun"),
        ("hi", "STOP", "तुम लोग बेकार हो, परेशान मत करो।"),
        ("ta", "STOP", "நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்."),
    ],
)
def test_stop_and_abuse_suppress_mutations(lang, stop_text, abuse_text):
    def conversation():
        return {
            "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Chennai"}},
            "lang": lang,
            "status": "open",
            "pending": None,
        }

    async def scenario():
        stopped_tms = FakeTMS()
        stopped = conversation()
        await handle(stopped, stop_text, stopped_tms)
        assert stopped["status"] == "opted_out"
        assert stopped_tms.writes == [("opt-out", {})]
        assert await handle(stopped, "hello", stopped_tms) == []

        abuse_tms = FakeTMS()
        abused = conversation()
        await handle(abused, abuse_text, abuse_tms)
        assert abused["status"] == "closed"
        assert abuse_tms.writes == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("lang", "refusal_text", "confirmation"),
    [
        ("en", "I never ordered this. Cancel it.", "yes"),
        ("hinglish", "Maine order hi nahi kiya. Cancel karo", "Haan sahi hai"),
        ("hi", "अब नहीं चाहिए, वापस ले जाइए।", "हाँ, सही है"),
        ("ta", "வேண்டாம், ரத்து செய்யுங்கள்.", "ஆம், சரி"),
    ],
)
def test_refusal_requires_confirmation_before_rto(lang, refusal_text, confirmation):
    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Chennai"}},
        "lang": lang,
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()

    async def scenario():
        await handle(c, refusal_text, tms)
        assert c["pending"]["action"] == "rto"
        assert tms.writes == []
        await handle(c, confirmation, tms)
        assert [action for action, _ in tms.writes] == ["rto"]

    asyncio.run(scenario())


def test_latin_hinglish_markers_and_unicode_scripts_are_detected():
    assert language("Discount do toh le lunga") == "hinglish"
    assert language("Ghar ka number missing tha") == "hinglish"
    assert language("Aaj match kaun jeeta?") == "hinglish"
    assert language("तुम लोग बेकार हो") == "hi"
    assert language("நீங்கள் பயனற்றவர்கள்") == "ta"


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        ("en", "What is the cricket score today?"),
        ("hinglish", "Aaj match kaun jeeta?"),
        ("hi", "आज मैच कौन जीता?"),
        ("ta", "இன்று மேட்ச் யார் ஜெயித்தார்?"),
    ],
)
def test_off_topic_messages_do_not_create_delivery_dates(lang, text):
    class FakeTMS:
        def __init__(self):
            self.writes = []

        async def write(self, *args):
            self.writes.append(args)

    c = {
        "ndr": {"ndr_id": "N1", "awb": "A1", "address": {"city": "Chennai"}},
        "lang": lang,
        "status": "open",
        "pending": None,
    }
    tms = FakeTMS()
    replies = asyncio.run(handle(c, text, tms))
    assert say("steer", c["lang"]) in replies[0]
    assert "when" not in c
    assert tms.writes == []


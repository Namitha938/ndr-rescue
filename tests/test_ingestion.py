import asyncio

import httpx

from app import main


def test_duplicate_webhook_and_poll_ingestion_create_one_conversation(monkeypatch):
    db = main.Database(":memory:")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "INGEST_LOCKS", {})
    monkeypatch.setenv("TMS_API_KEY", "ingest-key")
    monkeypatch.setenv("WEBHOOK_ENABLED", "1")

    ndr = {
        "ndr_id": "NDR-DUPLICATE",
        "awb": "AWB-DUPLICATE",
        "brand": "Test",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"preferred_language": "en"},
        "address": {"city": "Pune"},
    }

    class FakeTMS:
        def __init__(self, key):
            assert key == "ingest-key"

        async def ndr(self, awb):
            assert awb == ndr["awb"]
            await asyncio.sleep(0)
            return ndr

    monkeypatch.setattr(main, "TMS", FakeTMS)

    async def scenario():
        await asyncio.gather(
            main.webhook({"data": {"awb": ndr["awb"]}}),
            main.webhook({"awb": ndr["awb"]}),
            main.ingest(ndr, "ingest-key"),
            main.ingest(ndr, "ingest-key"),
        )

    try:
        asyncio.run(scenario())
        conversations = main.everything()
        assert len(conversations) == 1
        assert conversations[0]["ndr"]["ndr_id"] == ndr["ndr_id"]
    finally:
        db.close()


def test_webhook_is_disabled_by_default_before_tms_access(monkeypatch):
    db = main.Database(":memory:")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "INGEST_LOCKS", {})
    monkeypatch.delenv("WEBHOOK_ENABLED", raising=False)
    monkeypatch.setenv("TMS_API_KEY", "test-tms-key")

    class UnexpectedTMS:
        def __init__(self, key):
            raise AssertionError("disabled webhook must not call TMS")

    monkeypatch.setattr(main, "TMS", UnexpectedTMS)

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            response = await client.post("/webhook", json={"awb": "AWB-TEST"})
        assert response.status_code == 404
        assert main.everything() == []

    try:
        asyncio.run(scenario())
    finally:
        db.close()


def test_poll_ingestion_respects_existing_opt_out_for_awb(monkeypatch):
    db = main.Database(":memory:")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "INGEST_LOCKS", {})
    ndr = {
        "ndr_id": "NDR-OPTOUT",
        "awb": "AWB-OPTOUT",
        "brand": "Test",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"preferred_language": "en"},
        "address": {"city": "Pune"},
    }

    async def scenario():
        pair = await main.ingest(ndr, "ingest-key")
        conv, _ = pair
        conv["status"] = "opted_out"
        main.save(conv)
        assert await main.ingest({**ndr, "ndr_id": "NDR-REPLAY"}, "ingest-key") is None

    try:
        asyncio.run(scenario())
        assert len(main.everything()) == 1
    finally:
        db.close()


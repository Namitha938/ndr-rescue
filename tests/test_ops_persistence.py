import asyncio
import json
import sqlite3
import time

import httpx

from app import main


def _conversation(identifier="C-OPS"):
    now = time.time()
    return {
        "id": identifier,
        "ndr": {
            "ndr_id": "N-OPS",
            "awb": "AWB-OPS",
            "brand": "Test Brand",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {"preferred_language": "en"},
            "address": {"city": "Pune"},
        },
        "lang": "en",
        "status": "open",
        "outcome": None,
        "pending": None,
        "created": now,
        "last": now,
        "reminded": False,
        "timeline": [{"at": now, "who": "agent", "text": "Opening message"}],
    }


def test_ops_auth_listing_detail_and_takeover(monkeypatch):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("create table conv(id text primary key, awb text, data text)")
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setenv("OPS_TOKEN", "ops-test-token")
    main.save(_conversation())

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            denied = await client.get("/api/ops")
            assert denied.status_code == 401

            headers = {"x-ops-token": "ops-test-token"}
            listing = await client.get("/api/ops", headers=headers)
            assert listing.status_code == 200
            data = listing.json()
            assert set(data) == {"metrics", "items"}
            assert data["items"] == [
                {
                    "id": "C-OPS",
                    "awb": "AWB-OPS",
                    "brand": "Test Brand",
                    "reason": "CUSTOMER_NOT_REACHABLE",
                    "status": "open",
                    "outcome": None,
                }
            ]

            detail = await client.get("/api/ops/C-OPS", headers=headers)
            assert detail.status_code == 200
            assert detail.json()["timeline"][0]["text"] == "Opening message"

            takeover = await client.post(
                "/api/ops/C-OPS", headers=headers, json={"text": "Ops has taken over"}
            )
            assert takeover.status_code == 200
            assert takeover.json()["status"] == "human"
            assert takeover.json()["timeline"][-1]["text"] == "Ops has taken over"

    try:
        asyncio.run(scenario())
    finally:
        db.close()


def test_conversation_history_survives_sqlite_reopen(tmp_path, monkeypatch):
    path = tmp_path / "persistent-ndr.db"
    first = sqlite3.connect(path, check_same_thread=False)
    first.execute("create table conv(id text primary key, awb text, data text)")
    monkeypatch.setattr(main, "db", first)
    conversation = _conversation("C-PERSIST")
    conversation["timeline"].append(
        {"at": time.time(), "who": "customer", "text": "Please deliver tomorrow"}
    )
    main.save(conversation)
    first.close()

    reopened = sqlite3.connect(path, check_same_thread=False, timeout=30)
    monkeypatch.setattr(main, "db", reopened)
    try:
        loaded = main.load("C-PERSIST")
        assert [event["who"] for event in loaded["timeline"]] == ["agent", "customer"]
        assert loaded["timeline"][-1]["text"] == "Please deliver tomorrow"
    finally:
        reopened.close()


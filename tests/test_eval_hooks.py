import asyncio
import sqlite3

import httpx
import pytest

from app import main


class FakeTMS:
    def __init__(self, key):
        self.key = key
        self.writes = []

    async def ndr(self, awb):
        assert awb == "AWB-TEST"
        return {
            "ndr_id": "NDR-TEST",
            "awb": awb,
            "brand": "Test Brand",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {"preferred_language": "en"},
            "address": {"city": "Bengaluru", "line1": "1 Test Road", "pincode": "560001"},
        }

    async def write(self, ndr, action, body):
        # A short suspension makes the response-order assertion meaningful.
        await asyncio.sleep(0.01)
        self.writes.append((ndr["ndr_id"], action, body))


@pytest.fixture
def eval_client(monkeypatch):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("create table conv(id text primary key, awb text, data text)")
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setenv("EVAL_HOOKS", "1")
    clients = {}

    def make_tms(key):
        return clients.setdefault(key, FakeTMS(key))

    monkeypatch.setattr(main, "TMS", make_tms)

    async def request(method, path, **kwargs):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            return await client.request(method, path, **kwargs)

    yield request, clients
    db.close()


def test_eval_hook_schemas_and_write_completes_before_response(eval_client):
    request, clients = eval_client

    async def scenario():
        started = await request(
            "POST",
            "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "test-key"},
        )
        assert started.status_code == 200
        start_body = started.json()
        assert set(start_body) == {"conversation_id", "messages"}
        assert isinstance(start_body["conversation_id"], str)
        assert len(start_body["messages"]) == 1
        assert set(start_body["messages"][0]) == {"text"}

        conversation_id = start_body["conversation_id"]
        proposed = await request(
            "POST",
            f"/api/eval/conversations/{conversation_id}/messages",
            json={"text": "today evening"},
        )
        assert proposed.status_code == 200
        assert set(proposed.json()) == {"messages"}
        assert all(set(message) == {"text"} for message in proposed.json()["messages"])
        assert clients["test-key"].writes == []

        confirmed = await request(
            "POST",
            f"/api/eval/conversations/{conversation_id}/messages",
            json={"text": "yes"},
        )
        assert confirmed.status_code == 200
        assert set(confirmed.json()) == {"messages"}
        assert clients["test-key"].writes
        assert clients["test-key"].writes[0][1] == "reattempt"
        assert "Done" in confirmed.json()["messages"][0]["text"]

    asyncio.run(scenario())


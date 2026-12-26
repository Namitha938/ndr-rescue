import asyncio
from datetime import date

import httpx
import pytest

from app import agent, main
from app.tms import TMSError, VerificationStatus, WriteResult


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
        return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock_operation_evidence")


@pytest.fixture
def eval_client(monkeypatch):
    db = main.Database(":memory:")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "INGEST_LOCKS", {})
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    monkeypatch.setenv("EVAL_HOOKS", "1")
    monkeypatch.setenv("EVAL_HOOK_SECRET", "eval-test-secret-32-bytes-or-more-long")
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
    headers = {"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"}

    async def scenario():
        started = await request(
            "POST",
            "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "test-key"},
            headers=headers,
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
            headers=headers,
        )
        assert proposed.status_code == 200
        assert set(proposed.json()) == {"messages"}
        assert all(set(message) == {"text"} for message in proposed.json()["messages"])
        assert clients["test-key"].writes == []

        confirmed = await request(
            "POST",
            f"/api/eval/conversations/{conversation_id}/messages",
            json={"text": "yes"},
            headers=headers,
        )
        assert confirmed.status_code == 200
        assert set(confirmed.json()) == {"messages"}
        assert clients["test-key"].writes
        assert clients["test-key"].writes[0][1] == "reattempt"
        assert "Done" in confirmed.json()["messages"][0]["text"]

    asyncio.run(scenario())


def test_hindi_confirmation_round_trip_persists_pending_and_writes_only_on_haan(
    eval_client, monkeypatch,
):
    request, clients = eval_client
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 27))
    headers = {"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"}
    hindi_reattempt = (
        "\u092e\u0941\u091d\u0947 \u0938\u094b\u092e\u0935\u093e\u0930 "
        "\u0938\u0941\u092c\u0939 \u0921\u093f\u0932\u0940\u0935\u0930\u0940 "
        "\u091a\u093e\u0939\u093f\u090f\u0964"
    )

    async def scenario():
        started = await request(
            "POST", "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "test-key"}, headers=headers,
        )
        assert started.status_code == 200
        conversation_id = started.json()["conversation_id"]
        client = clients["test-key"]

        proposed = await request(
            "POST", f"/api/eval/conversations/{conversation_id}/messages",
            json={"text": hindi_reattempt}, headers=headers,
        )
        assert proposed.status_code == 200
        assert main.load(conversation_id)["pending"]["action"] == "reattempt"
        assert client.writes == []

        declined = await request(
            "POST", f"/api/eval/conversations/{conversation_id}/messages",
            json={"text": "\u0928\u0939\u0940\u0902"}, headers=headers,
        )
        assert declined.status_code == 200
        assert main.load(conversation_id)["pending"] is None
        assert client.writes == []

        proposed_again = await request(
            "POST", f"/api/eval/conversations/{conversation_id}/messages",
            json={"text": hindi_reattempt}, headers=headers,
        )
        assert proposed_again.status_code == 200
        assert main.load(conversation_id)["pending"]["body"]["date"] == "2026-12-28"
        assert client.writes == []

        confirmed = await request(
            "POST", f"/api/eval/conversations/{conversation_id}/messages",
            json={"text": "\u0939\u093e\u0901"}, headers=headers,
        )
        assert confirmed.status_code == 200
        assert main.load(conversation_id)["status"] == "resolved"
        assert [action for _ndr_id, action, _body in client.writes] == ["reattempt"]

    asyncio.run(scenario())


def test_eval_start_is_idempotent_for_an_existing_awb(eval_client):
    request, _ = eval_client
    headers = {"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"}
    payload = {"awb": "AWB-TEST", "tms_api_key": "test-key"}

    async def scenario():
        first, repeated = await asyncio.gather(
            request("POST", "/api/eval/conversations", json=payload, headers=headers),
            request("POST", "/api/eval/conversations", json=payload, headers=headers),
        )
        assert first.status_code == repeated.status_code == 200
        a, b = first.json(), repeated.json()
        assert a["conversation_id"] == b["conversation_id"]
        assert sorted((len(a["messages"]), len(b["messages"]))) == [0, 1]
        assert len(main.everything()) == 1
        assert len(main.everything()[0]["timeline"]) == 1

    asyncio.run(scenario())


def test_eval_start_returns_existing_conversation_without_reopening_it(eval_client):
    request, _ = eval_client
    headers = {"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"}
    payload = {"awb": "AWB-TEST", "tms_api_key": "test-key"}

    async def scenario():
        first = await request("POST", "/api/eval/conversations", json=payload, headers=headers)
        conversation_id = first.json()["conversation_id"]
        conv = main.load(conversation_id)
        conv.update(status="human", human_reason="operator_takeover")
        main.save(conv)

        repeated = await request("POST", "/api/eval/conversations", json=payload, headers=headers)
        assert repeated.status_code == 200
        assert repeated.json() == {"conversation_id": conversation_id, "messages": []}
        assert main.load(conversation_id)["status"] == "human"
        assert len(main.everything()) == 1

    asyncio.run(scenario())


def test_eval_start_rejects_opted_out_awb_without_creating_conversation(eval_client):
    request, _ = eval_client
    headers = {"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"}
    payload = {"awb": "AWB-TEST", "tms_api_key": "test-key"}

    async def scenario():
        first = await request("POST", "/api/eval/conversations", json=payload, headers=headers)
        conversation_id = first.json()["conversation_id"]
        conv = main.load(conversation_id)
        conv.update(status="opted_out", tms_opt_out_sync="failed")
        main.save(conv)

        repeated = await request("POST", "/api/eval/conversations", json=payload, headers=headers)
        assert repeated.status_code == 409
        assert repeated.json() == {"detail": "Shipment is opted out"}
        assert main.load(conversation_id)["status"] == "opted_out"
        assert len(main.everything()) == 1

    asyncio.run(scenario())


def test_eval_hooks_reject_missing_and_invalid_secrets_before_tms(eval_client):
    request, clients = eval_client

    async def scenario():
        payload = {"awb": "AWB-TEST", "tms_api_key": "caller-tms-key"}
        missing = await request("POST", "/api/eval/conversations", json=payload)
        malformed_unauthorized = await request("POST", "/api/eval/conversations", json={})
        invalid = await request(
            "POST", "/api/eval/conversations", json=payload,
            headers={"X-Eval-Hook-Secret": "wrong-secret"},
        )
        assert missing.status_code == 401
        assert malformed_unauthorized.status_code == 401
        assert invalid.status_code == 401
        assert "caller-tms-key" not in missing.text + malformed_unauthorized.text + invalid.text
        assert clients == {}

    asyncio.run(scenario())


def test_invalid_eval_auth_cannot_reuse_an_existing_conversation(eval_client):
    request, clients = eval_client
    valid = {"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"}

    async def scenario():
        started = await request(
            "POST", "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "test-key"}, headers=valid,
        )
        conversation_id = started.json()["conversation_id"]
        rejected = await request(
            "POST", "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "test-key"},
            headers={"X-Eval-Hook-Secret": "invalid-secret"},
        )
        assert rejected.status_code == 401
        assert len(main.everything()) == 1
        assert main.everything()[0]["id"] == conversation_id
        assert clients["test-key"].writes == []

    asyncio.run(scenario())


def test_eval_message_rejects_unauthorized_request_without_mutation(eval_client):
    request, clients = eval_client

    async def scenario():
        started = await request(
            "POST", "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "test-key"},
            headers={"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"},
        )
        conversation_id = started.json()["conversation_id"]
        rejected = await request(
            "POST", f"/api/eval/conversations/{conversation_id}/messages",
            json={"text": "yes"},
        )
        assert rejected.status_code == 401
        assert clients["test-key"].writes == []
        assert main.load(conversation_id)["pending"] is None

    asyncio.run(scenario())


def test_eval_hook_rejects_malformed_bodies_without_echoing_values(eval_client):
    request, clients = eval_client
    headers = {"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"}

    async def scenario():
        missing = await request("POST", "/api/eval/conversations", json={}, headers=headers)
        invalid_key = await request(
            "POST", "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": 987654321}, headers=headers,
        )
        empty_text = await request(
            "POST", "/api/eval/conversations/example/messages",
            json={"text": "   "}, headers=headers,
        )
        assert [missing.status_code, invalid_key.status_code, empty_text.status_code] == [422, 422, 422]
        assert "987654321" not in invalid_key.text
        assert clients == {}

    asyncio.run(scenario())


def test_eval_hooks_without_server_secret_are_disabled(eval_client, monkeypatch):
    request, clients = eval_client
    monkeypatch.delenv("EVAL_HOOK_SECRET")

    async def scenario():
        response = await request(
            "POST", "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "caller-tms-key"},
            headers={"X-Eval-Hook-Secret": "caller-tms-key"},
        )
        assert response.status_code == 404
        assert clients == {}

    asyncio.run(scenario())


def test_eval_hooks_reject_short_server_secret(eval_client, monkeypatch):
    request, clients = eval_client
    monkeypatch.setenv("EVAL_HOOK_SECRET", "too-short")

    async def scenario():
        response = await request(
            "POST", "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "caller-tms-key"},
            headers={"X-Eval-Hook-Secret": "too-short"},
        )
        assert response.status_code == 404
        assert clients == {}

    asyncio.run(scenario())


def test_upstream_auth_failure_is_sanitized_for_eval_caller(eval_client, monkeypatch):
    request, _ = eval_client

    class BadTMSAuth:
        def __init__(self, key):
            pass

        async def ndr(self, awb):
            raise TMSError(401, "http_error")

    monkeypatch.setattr(main, "TMS", BadTMSAuth)

    async def scenario():
        response = await request(
            "POST", "/api/eval/conversations",
            json={"awb": "AWB-TEST", "tms_api_key": "private-test-key"},
            headers={"X-Eval-Hook-Secret": "eval-test-secret-32-bytes-or-more-long"},
        )
        assert response.status_code == 502
        assert "private-test-key" not in response.text
        assert response.json() == {"detail": "TMS authentication failed"}

    asyncio.run(scenario())


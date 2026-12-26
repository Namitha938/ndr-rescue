import asyncio
import json
from datetime import date

import httpx
import pytest

from app import agent, main, tms as tms_module
from app.tms import TMS


@pytest.fixture
def workflow(monkeypatch):
    db = main.Database(":memory:")
    db.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "INGEST_LOCKS", {})
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    monkeypatch.setenv("OPS_TOKEN", "workflow-test-ops-token-" + "x" * 32)
    monkeypatch.setattr(agent, "today", lambda: date(2026, 12, 22))

    async def no_throttle(key, deadline=None):
        return None

    monkeypatch.setattr(tms_module, "throttle", no_throttle)
    state = {
        "shipment": {
            "awb": "AWB-SYNTH-TEST",
            "status": "NDR",
            "payment_mode": "COD",
            "opted_out": False,
            "address": {"city": "Bengaluru"},
            "next_attempt": None,
            "timeline": [],
        },
        "pincode": {"pincode": "560001", "valid": True, "serviceable": True},
        "requests": [],
        "writes": [],
        "write_status": None,
        "readback_status": 200,
        "apply_write": True,
    }

    def apply(action, body):
        if action == "reattempt":
            state["shipment"].update(status="REATTEMPT_SCHEDULED", next_attempt={"opaque": "test"})
        elif action == "address":
            state["shipment"]["address"] = body
        elif action == "payment-mode":
            state["shipment"]["payment_mode"] = "PREPAID_PENDING"
        elif action == "rto":
            state["shipment"]["status"] = "RTO_CONFIRMED"
        elif action == "opt-out":
            state["shipment"]["opted_out"] = True

    def response(request):
        state["requests"].append(request)
        if request.method == "GET" and request.url.path.startswith("/v1/pincodes/"):
            return httpx.Response(200, json=state["pincode"])
        if request.method == "GET" and request.url.path == "/v1/shipments/AWB-SYNTH-TEST":
            if state["readback_status"] != 200:
                return httpx.Response(state["readback_status"])
            return httpx.Response(200, json=state["shipment"])
        if request.method == "POST" and request.url.path.startswith("/v1/shipments/"):
            action = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content)
            state["writes"].append((action, body, request.headers.get("Idempotency-Key")))
            if state["apply_write"]:
                apply(action, body)
            if state["write_status"] is not None:
                return httpx.Response(state["write_status"])
            return httpx.Response(200, json={})
        raise AssertionError("Unexpected mocked TMS request")

    transport = httpx.MockTransport(response)
    monkeypatch.setattr(main, "TMS", lambda key: TMS(key, transport=transport, backoff=0))
    ndr = {
        "ndr_id": "NDR-SYNTH-TEST",
        "awb": "AWB-SYNTH-TEST",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"preferred_language": "en"},
        "address": {"city": "Bengaluru"},
    }
    conversation, _ = main.create(ndr, "mock-only-key")

    async def request(method, path, **kwargs):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            return await client.request(method, path, **kwargs)

    yield {"db": db, "state": state, "conversation": conversation, "request": request}
    db.close()


@pytest.mark.parametrize(
    ("first_message", "action"),
    [
        ("tomorrow evening", "reattempt"),
        ("Full address: Unit 302, Example Road, near Example Shop, pincode 560001", "address"),
        ("I want to pay online", "payment-mode"),
        ("I never ordered this. Cancel it.", "rto"),
    ],
)
def test_state_match_is_escalated_without_operation_attribution(workflow, first_message, action):
    conv = workflow["conversation"]
    request = workflow["request"]

    async def scenario():
        proposed = await request("POST", f"/api/chat/{conv['id']}", json={"text": first_message})
        assert proposed.status_code == 200
        saved = main.load(conv["id"])
        assert saved["pending"]["action"] == action
        assert workflow["state"]["writes"] == []

        ambiguous = await request(
            "POST", f"/api/chat/{conv['id']}", json={"text": "yes, maybe"}
        )
        assert ambiguous.status_code == 200
        assert workflow["state"]["writes"] == []
        assert main.load(conv["id"])["pending"]["action"] == action

        confirmed = await request("POST", f"/api/chat/{conv['id']}", json={"text": "yes"})
        assert confirmed.status_code == 200
        saved = main.load(conv["id"])
        assert workflow["state"]["writes"][-1][0] == action
        assert saved["tms_write_action"] == action
        expected = "unverified" if action == "reattempt" else "state_matched"
        assert saved["tms_write_sync"] == expected
        assert saved["status"] == "human"
        if action != "reattempt":
            assert saved["human_reason"] == "tms_operation_attribution_unverified"
        assert saved["outcome"] is None
        assert saved["timeline"][-2]["text"] == "yes"
        assert saved["timeline"][-1]["who"] == "agent"
        if action == "reattempt":
            assert "could not confirm" in saved["timeline"][-1]["text"].lower()
        else:
            assert "cannot verify" in saved["timeline"][-1]["text"].lower()
        assert "done, saved" not in saved["timeline"][-1]["text"].lower()
        detail = await request(
            "GET", f"/api/ops/{conv['id']}",
            headers={"x-ops-token": "workflow-test-ops-token-" + "x" * 32},
        )
        assert detail.status_code == 200
        assert detail.json()["tms_write_sync"] == expected
        console_page = await request("GET", "/")
        assert "requested state currently matches; this operation is not attributed" in console_page.text

    asyncio.run(scenario())


def test_address_validation_requires_matching_valid_serviceable_pincode(workflow):
    state = workflow["state"]
    conv = workflow["conversation"]
    request = workflow["request"]

    async def scenario():
        state["pincode"] = {"pincode": "560002", "valid": True, "serviceable": True}
        response = await request(
            "POST", f"/api/chat/{conv['id']}",
            json={"text": "Full address: Unit 302, Example Road, near Example Shop, pincode 560001"},
        )
        assert response.status_code == 200
        assert main.load(conv["id"])["pending"] is None
        assert state["writes"] == []

        state["pincode"] = {"pincode": "560001", "valid": True, "serviceable": False}
        response = await request(
            "POST", f"/api/chat/{conv['id']}",
            json={"text": "Full address: Unit 302, Example Road, near Example Shop, pincode 560001"},
        )
        assert response.status_code == 200
        assert main.load(conv["id"])["pending"] is None
        assert state["writes"] == []

        response = await request(
            "POST", f"/api/chat/{conv['id']}",
            json={"text": "Full address: Unit 302, Example Road, near Example Shop, pincode 5600001"},
        )
        assert response.status_code == 200
        assert state["writes"] == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "message",
    [
        "I don't want to cancel this order",
        "I do not want to pay online",
        "I can't do tomorrow evening",
    ],
)
def test_negated_intents_do_not_create_pending_mutations(workflow, message):
    conv = workflow["conversation"]
    replies = asyncio.run(main.customer(conv["id"], message))
    saved = main.load(conv["id"])
    assert replies
    assert saved.get("pending") is None
    assert workflow["state"]["writes"] == []


def test_missing_shipment_city_escalates_without_write(workflow):
    conv = workflow["conversation"]
    conv["ndr"]["address"] = {}
    main.save(conv)

    replies = asyncio.run(
        main.customer(
            conv["id"],
            "Full address: Unit 302, Example Road, near Example Shop, pincode 560001",
        )
    )
    saved = main.load(conv["id"])
    assert saved["status"] == "human"
    assert saved["human_reason"] == "address_context_missing"
    assert saved["tms_write_sync"] == "not_attempted"
    assert workflow["state"]["writes"] == []
    assert replies and "team" in replies[0].lower()


def test_serviceability_transport_failure_escalates_without_claiming_write(workflow, monkeypatch):
    conv = workflow["conversation"]
    state = workflow["state"]
    # A non-serviceable response is a normal policy rejection; a transient
    # upstream failure is configured by returning an HTTP 500 for this lookup.
    class BrokenPincodeTMS:
        async def call(self, method, path):
            from app.tms import TMSError
            raise TMSError(503, "upstream_error")

        async def write(self, *args):
            raise AssertionError("no write may follow an unavailable serviceability check")

    monkeypatch.setattr(main, "TMS", lambda key: BrokenPincodeTMS())
    replies = asyncio.run(
        main.customer(
            conv["id"],
            "Full address: Unit 302, Example Road, near Example Shop, pincode 560001",
        )
    )
    saved = main.load(conv["id"])
    assert saved["status"] == "human"
    assert saved["human_reason"] == "serviceability_unavailable"
    assert saved["tms_write_sync"] == "not_attempted"
    assert replies and "team" in replies[0].lower()
    assert state["writes"] == []


@pytest.mark.parametrize("failure", ["write_rejected", "readback_mismatch", "readback_unavailable"])
def test_write_failures_keep_pending_context_and_never_claim_success(workflow, failure):
    state = workflow["state"]
    conv = workflow["conversation"]

    async def scenario():
        await main.customer(conv["id"], "I want to pay online")
        if failure == "write_rejected":
            state["write_status"] = 401
            state["apply_write"] = False
        elif failure == "readback_mismatch":
            state["apply_write"] = False
        else:
            state["readback_status"] = 403
        replies = await main.customer(conv["id"], "yes")
        saved = main.load(conv["id"])
        assert saved["status"] == "human"
        assert saved["outcome"] is None
        assert saved["pending"]["action"] == "payment-mode"
        assert saved["human_reason"] in ("tms_write_failed", "tms_write_unverified")
        assert saved["tms_write_sync"] in ("failed", "unverified")
        assert replies and "team" in replies[0].lower()

    asyncio.run(scenario())


def test_stop_suppresses_contact_and_ops_sees_tms_failure(workflow):
    state = workflow["state"]
    conv = workflow["conversation"]
    state["write_status"] = 401

    async def scenario():
        stopped = await main.customer(conv["id"], "STOP")
        saved = main.load(conv["id"])
        assert saved["status"] == "opted_out"
        assert saved["tms_opt_out_sync"] == "failed"
        assert "not confirmed" in stopped[0].lower()
        request_count = len(state["requests"])
        agent_messages = sum(event["who"] == "agent" for event in saved["timeline"])
        assert await main.customer(conv["id"], "please help") == []
        saved = main.load(conv["id"])
        assert len(state["requests"]) == request_count
        assert sum(event["who"] == "agent" for event in saved["timeline"]) == agent_messages

        detail = await workflow["request"](
            "GET", f"/api/ops/{conv['id']}", headers={"x-ops-token": "workflow-test-ops-token-" + "x" * 32}
        )
        assert detail.status_code == 200
        assert detail.json()["tms_opt_out_sync"] == "failed"

    asyncio.run(scenario())


def test_stop_records_verified_tms_opt_out(workflow):
    conv = workflow["conversation"]

    async def scenario():
        replies = await main.customer(conv["id"], "STOP")
        saved = main.load(conv["id"])
        assert saved["status"] == "opted_out"
        assert saved["tms_opt_out_sync"] == "state_matched"
        assert workflow["state"]["shipment"]["opted_out"] is True
        assert workflow["state"]["writes"][-1][0] == "opt-out"
        assert replies and "cannot verify" in replies[0].lower()
        assert saved["timeline"][-1]["text"] == replies[0]

        detail = await workflow["request"](
            "GET", f"/api/ops/{conv['id']}", headers={"x-ops-token": "workflow-test-ops-token-" + "x" * 32}
        )
        assert detail.status_code == 200
        assert detail.json()["tms_opt_out_sync"] == "state_matched"

    asyncio.run(scenario())


def test_unverified_reattempt_warning_and_takeover_reason_are_visible(workflow):
    conv = workflow["conversation"]

    async def scenario():
        await main.customer(conv["id"], "tomorrow afternoon")
        await main.customer(conv["id"], "yes")
        pending = main.load(conv["id"])
        assert pending["status"] == "human"
        assert pending["pending"]["action"] == "reattempt"
        assert pending["tms_write_sync"] == "unverified"
        assert pending["human_reason"] == "tms_write_unverified"

        response = await workflow["request"](
            "POST", f"/api/ops/{conv['id']}",
            headers={"x-ops-token": "workflow-test-ops-token-" + "x" * 32},
            json={"text": "Checking the delivery schedule."},
        )
        assert response.status_code == 200
        detail = response.json()
        assert detail["status"] == "human"
        assert detail["human_reason"] == "operator_takeover"
        assert detail["pending"]["action"] == "reattempt"
        assert detail["tms_write_sync"] == "unverified"
        assert detail["timeline"][-1]["text"] == "Checking the delivery schedule."

        console = await workflow["request"]("GET", "/")
        assert console.status_code == 200
        assert "Prepaid payment pending" in console.text
        assert "Local contact suppression: active." in console.text
        assert "TMS opt-out synchronization:" in console.text
        assert "Pending customer confirmation:" in console.text
        assert "Pending action for human review:" in console.text
        assert "Reattempt date and slot are not verifiable" in console.text
        assert "Human handling: operations took over" in console.text

    asyncio.run(scenario())


def test_customer_message_schema_rejects_invalid_body(workflow):
    conv = workflow["conversation"]

    async def scenario():
        response = await workflow["request"](
            "POST", f"/api/chat/{conv['id']}", json={"text": 12}
        )
        assert response.status_code == 422
        assert workflow["state"]["writes"] == []
        assert main.load(conv["id"])["timeline"] == conv["timeline"]

    asyncio.run(scenario())


def test_closed_conversation_cannot_restart_automated_workflow(workflow):
    conv = workflow["conversation"]
    conv["status"] = "closed"
    main.save(conv)
    reply = asyncio.run(main.customer(conv["id"], "tomorrow afternoon"))
    saved = main.load(conv["id"])
    assert reply == []
    assert saved["status"] == "closed"
    assert saved.get("pending") is None
    assert workflow["state"]["writes"] == []

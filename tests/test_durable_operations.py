import asyncio
import time

import pytest

from app import main
from app.database import Database, DatabaseUnavailable
from app.tms import TMSError, VerificationStatus, WriteResult, write_idempotency_key


def saved_conversation(identifier="C-DURABLE", action="payment-mode", body=None):
    now = time.time()
    return {
        "id": identifier,
        "ndr": {
            "ndr_id": f"NDR-{identifier}",
            "awb": f"AWB-{identifier}",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {"preferred_language": "en"},
            "address": {"city": "Synthetic City"},
        },
        "lang": "en",
        "status": "open",
        "outcome": None,
        "pending": {"action": action, "body": body or {"mode": "prepaid"}},
        "created": now,
        "last": now,
        "reminded": False,
        "timeline": [],
    }


class FakeTMS:
    def __init__(self, key, state, database=None, conversation_id=None):
        self.state = state
        self.database = database
        self.conversation_id = conversation_id

    async def call(self, *args, **kwargs):
        return None

    async def write(self, ndr, action, body):
        self.state["writes"] += 1
        if action == "opt-out" and self.database is not None:
            saved = self.database.load(self.conversation_id)
            assert saved["status"] == "opted_out"
            operation = self.database.operation_by_key(
                write_idempotency_key(ndr, action, body)
            )
            assert operation["status"] == "intent"
        if self.state.get("raise_write"):
            raise TMSError(503, "synthetic_upstream_failure")
        return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock_operation_evidence")

    async def verify_write(self, ndr, action, body):
        self.state["readbacks"] += 1
        if not self.state.get("operation_correlation_evidence"):
            verification = (
                VerificationStatus.STATE_MATCHED
                if self.state.get("readback_matches", True)
                else VerificationStatus.UNVERIFIED
            )
        else:
            verification = VerificationStatus.OPERATION_VERIFIED
        return WriteResult(
            verification,
            "mock_readback",
        )


@pytest.fixture
def durable_db(monkeypatch):
    database = Database(":memory:")
    database.initialize()
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main, "KEYS", {})
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    state = {"writes": 0, "readbacks": 0, "raise_write": False,
             "readback_matches": True, "operation_correlation_evidence": False}
    monkeypatch.setattr(
        main,
        "TMS",
        lambda key: FakeTMS(key, state, database, "C-DURABLE"),
    )
    c = saved_conversation()
    main.save(c)
    main.KEYS[c["id"]] = "synthetic-mock-only-key"
    yield database, state, c
    database.close()


def test_failed_initial_intent_persistence_prevents_tms_write(durable_db, monkeypatch):
    database, state, c = durable_db

    def fail_intent(*args, **kwargs):
        raise DatabaseUnavailable("database unavailable")

    monkeypatch.setattr(database, "begin_operation", fail_intent)
    with pytest.raises(DatabaseUnavailable):
        asyncio.run(main.customer(c["id"], "yes"))

    assert state["writes"] == 0
    assert database.operation_by_key(
        write_idempotency_key(c["ndr"], "payment-mode", {"mode": "prepaid"})
    ) is None
    assert database.load(c["id"])["pending"]["action"] == "payment-mode"


def test_tms_success_then_final_persistence_failure_reconciles_without_rewrite(
    durable_db, monkeypatch
):
    database, state, c = durable_db
    finish = database.finish_operation
    fail_once = {"value": True}

    def fail_final_once(*args, **kwargs):
        if fail_once["value"]:
            fail_once["value"] = False
            raise DatabaseUnavailable("database unavailable")
        return finish(*args, **kwargs)

    monkeypatch.setattr(database, "finish_operation", fail_final_once)
    with pytest.raises(DatabaseUnavailable):
        asyncio.run(main.customer(c["id"], "yes"))

    key = write_idempotency_key(c["ndr"], "payment-mode", {"mode": "prepaid"})
    assert state["writes"] == 1
    assert database.operation_by_key(key)["status"] == "intent"
    assert database.load(c["id"])["status"] == "open"

    replies = asyncio.run(main.customer(c["id"], "yes"))
    assert state["writes"] == 1
    assert state["readbacks"] == 1
    assert database.operation_by_key(key)["status"] == "unverified"
    assert database.load(c["id"])["status"] == "human"


def test_explicit_operation_correlation_evidence_allows_verified_reconciliation(durable_db):
    database, state, c = durable_db
    key = write_idempotency_key(c["ndr"], "payment-mode", {"mode": "prepaid"})
    operation = database.begin_operation(c, "payment-mode", key)
    database.finish_operation(operation["operation_id"], "uncertain", "prior_process", c)
    state["operation_correlation_evidence"] = True

    asyncio.run(main.customer(c["id"], "yes"))

    assert database.operation_by_key(key)["status"] == "verified"
    assert database.load(c["id"])["status"] == "resolved"


@pytest.mark.parametrize("first_action", ["confirmed", "STOP"])
def test_two_conversations_same_awb_serialize_stop_and_confirmed_write(
    durable_db, isolated_stop_store, monkeypatch, first_action
):
    database, _, first = durable_db
    second = saved_conversation("C-SAME-AWB-2")
    second["ndr"]["awb"] = first["ndr"]["awb"]
    second["ndr"]["ndr_id"] = "NDR-DIFFERENT-2"
    database.save(second)
    isolated_stop_store.register_conversation(first["id"], first["ndr"]["awb"])
    isolated_stop_store.register_conversation(second["id"], second["ndr"]["awb"])
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "AWB_LOCKS", {})

    state = {"active": 0, "max_active": 0, "entered": [], "first_started": asyncio.Event(),
             "release": asyncio.Event()}

    class SerialTMS:
        async def write(self, ndr, action, body):
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            state["entered"].append(action)
            if len(state["entered"]) == 1:
                state["first_started"].set()
                await state["release"].wait()
            state["active"] -= 1
            return WriteResult(VerificationStatus.OPERATION_VERIFIED, "explicit_mock_operation_evidence")

    monkeypatch.setattr(main, "TMS", lambda key: SerialTMS())
    main.KEYS[first["id"]] = main.KEYS[second["id"]] = "synthetic-mock-only-key"

    async def scenario():
        if first_action == "confirmed":
            task1 = asyncio.create_task(main.customer(first["id"], "yes"))
            task2_text = "STOP"
        else:
            task1 = asyncio.create_task(main.customer(first["id"], "STOP"))
            task2_text = "yes"
        await state["first_started"].wait()
        task2 = asyncio.create_task(main.customer(second["id"], task2_text))
        await asyncio.sleep(0)
        assert len(state["entered"]) == 1
        state["release"].set()
        await asyncio.gather(task1, task2)

    asyncio.run(scenario())
    assert state["max_active"] == 1
    if first_action == "confirmed":
        assert state["entered"] == ["payment-mode", "opt-out"]
    else:
        assert state["entered"] == ["opt-out"]


def test_awb_lock_registry_releases_entry_after_cancellation(monkeypatch):
    monkeypatch.setattr(main, "AWB_LOCKS", {})

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            async with main.awb_mutation_lock(" awb-cancel "):
                entered.set()
                await release.wait()

        task = asyncio.create_task(hold())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert main.AWB_LOCKS == {}


def test_uncertain_operation_is_read_back_without_second_mutation(durable_db):
    database, state, c = durable_db
    key = write_idempotency_key(c["ndr"], "payment-mode", {"mode": "prepaid"})
    operation = database.begin_operation(c, "payment-mode", key)
    database.finish_operation(operation["operation_id"], "uncertain", "prior_process", c)

    asyncio.run(main.customer(c["id"], "yes"))

    assert state["writes"] == 0
    assert state["readbacks"] == 1
    assert database.operation_by_key(key)["status"] == "unverified"
    assert database.load(c["id"])["status"] == "human"


def test_stop_is_persisted_before_tms_and_sync_failure_keeps_suppression(
    durable_db, monkeypatch
):
    database, state, c = durable_db
    state["raise_write"] = True
    monkeypatch.setattr(
        main,
        "TMS",
        lambda key: FakeTMS(key, state, database, c["id"]),
    )

    replies = asyncio.run(main.customer(c["id"], "STOP"))

    saved = database.load(c["id"])
    operation = database.operation_by_key(write_idempotency_key(c["ndr"], "opt-out", {}))
    assert state["writes"] == 1
    assert saved["status"] == "opted_out"
    assert saved["tms_opt_out_sync"] == "failed"
    assert operation["status"] == "failed"
    assert replies and "not confirmed" in replies[0].lower()
    assert asyncio.run(main.customer(c["id"], "please help")) == []
    assert state["writes"] == 1

    duplicate = saved_conversation("C-DUPLICATE-AWB")
    duplicate["ndr"]["awb"] = c["ndr"]["awb"]
    main.save(duplicate)
    main.LOCAL_STOP_BLOCKS.clear()
    assert asyncio.run(main.customer(duplicate["id"], "yes")) == []
    assert state["writes"] == 1


def test_stop_intent_persistence_failure_blocks_follow_up_and_tms(durable_db, monkeypatch):
    database, state, c = durable_db

    def fail_intent(*args, **kwargs):
        raise DatabaseUnavailable("database unavailable")

    monkeypatch.setattr(database, "begin_operation", fail_intent)
    with pytest.raises(DatabaseUnavailable):
        asyncio.run(main.customer(c["id"], "STOP"))

    assert state["writes"] == 0
    assert asyncio.run(main.customer(c["id"], "what is happening?")) == []
    assert state["writes"] == 0


def test_startup_reconciliation_uses_only_documented_readback(durable_db, monkeypatch):
    database, state, c = durable_db
    key = write_idempotency_key(c["ndr"], "payment-mode", {"mode": "prepaid"})
    operation = database.begin_operation(c, "payment-mode", key)
    database.finish_operation(operation["operation_id"], "uncertain", "prior_process", c)
    main.KEYS[c["id"]] = "synthetic-mock-only-key"

    asyncio.run(main.reconcile_pending_operations())

    assert state["writes"] == 0
    assert state["readbacks"] == 1
    assert database.operation_by_key(key)["status"] == "unverified"
    assert database.load(c["id"])["status"] == "human"

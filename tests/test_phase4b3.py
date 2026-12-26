import asyncio
import json
import sqlite3

import httpx
import pytest

from app import main
from app.database import Database, DatabaseUnavailable
from app.database import SCHEMA_VERSION
from app.identity import canonical_awb
from app.suppression import StopSuppressionStore
import app.suppression as suppression_module


def test_canonical_awb_and_suppression_are_unicode_case_and_space_safe(tmp_path):
    assert canonical_awb("  Stra\u00dfe-ABC  ") == "strasse-abc"
    store = StopSuppressionStore(str(tmp_path / "stops.sqlite3"))
    store.initialize()
    store.register_conversation("C-CANON", "  AwB-Case  ")
    store.record("awb-case")
    assert store.contains(" AWB-CASE ")
    assert store.conversation_is_suppressed("C-CANON")
    store.close()


def test_canonical_collision_ingestion_persists_both_records_and_releases_locks(monkeypatch):
    primary = Database(":memory:")
    primary.initialize()
    store = StopSuppressionStore(":memory:")
    store.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", store)
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    monkeypatch.setattr(main, "INGEST_LOCKS", {})
    ndr = {"ndr_id": "N-CANON", "awb": "  AwB-Case  ", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}

    async def ingest_pair():
        first = await main.ingest(dict(ndr), "mock")
        second = await main.ingest({**ndr, "ndr_id": "N-OTHER", "awb": "awb-case"}, "mock")
        return first, second

    first, second = asyncio.run(ingest_pair())
    assert first is not None and second is not None
    assert len(primary.everything()) == 2
    assert primary.awb_is_ambiguous("AWB-CASE")
    assert {c["ndr"]["awb"] for c in primary.everything()} == {"  AwB-Case  ", "awb-case"}
    assert all(c["status"] == "human" for c in primary.everything())
    assert main.INGEST_LOCKS == {}
    store.close()
    primary.close()


@pytest.mark.parametrize(
    "first_awb,second_awb",
    [
        ("Straße-TEST", "STRASSE-TEST"),
        ("Café-TEST", "Cafe\u0301-TEST"),
    ],
)
def test_casefold_and_nfc_ingestion_collisions_are_preserved(first_awb, second_awb, monkeypatch):
    primary = Database(":memory:")
    primary.initialize()
    store = StopSuppressionStore(":memory:")
    store.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", store)
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    base = {"ndr_id": "N-UNICODE-1", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}
    try:
        assert asyncio.run(main.ingest({**base, "awb": first_awb}, "mock")) is not None
        assert asyncio.run(main.ingest({**base, "ndr_id": "N-UNICODE-2", "awb": second_awb}, "mock")) is not None
        records = primary.everything()
        assert len(records) == 2
        assert {c["ndr"]["awb"] for c in records} == {first_awb, second_awb}
        assert primary.awb_is_ambiguous(first_awb)
        assert all(c["status"] == "human" for c in records)
    finally:
        store.close()
        primary.close()


def test_v7_nfc_backfill_preserves_and_flags_newly_equivalent_awbs(tmp_path):
    path = str(tmp_path / "isolated-v7-nfc.sqlite3")
    database = Database(path)
    database.initialize()
    values = ("Café-MIGRATE", "Cafe\u0301-MIGRATE")
    for index, awb in enumerate(values):
        conversation = {
            "id": f"C-NFC-{index}",
            "ndr": {"ndr_id": f"N-NFC-{index}", "awb": awb, "customer": {}},
            "status": "open", "timeline": [], "pending": None, "outcome": None,
        }
        database._connection.execute(
            "INSERT INTO conv(id,awb,data,awb_canonical) VALUES(?,?,?,?)",
            (conversation["id"], awb, json.dumps(conversation), awb.casefold()),
        )
    database._connection.execute("PRAGMA user_version=7")
    database.close()

    migrated = Database(path)
    migrated.initialize()
    assert migrated._connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    records = migrated.everything()
    assert len(records) == 2
    assert {item["ndr"]["awb"] for item in records} == set(values)
    assert all(item["status"] == "human" for item in records)
    assert migrated.awb_is_ambiguous("Café-MIGRATE")
    assert {row[0] for row in migrated._connection.execute("SELECT awb_canonical FROM conv")} == {
        canonical_awb(values[0])
    }
    migrated.close()


def test_collision_persistence_failure_keeps_awb_blocked(monkeypatch):
    primary = Database(":memory:")
    primary.initialize()
    store = StopSuppressionStore(":memory:")
    store.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", store)
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    first = {"ndr_id": "N-COLLISION-FAIL-1", "awb": "AWB-FAIL", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}
    second = {**first, "ndr_id": "N-COLLISION-FAIL-2", "awb": " awb-fail "}
    asyncio.run(main.ingest(first, "mock"))

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("injected collision write failure")

    monkeypatch.setattr(Database, "_mark_awb_collision_on", staticmethod(fail))
    try:
        with pytest.raises(DatabaseUnavailable):
            asyncio.run(main.ingest(second, "mock"))
        assert len(primary.everything()) == 1
        assert main.is_ambiguous("AWB-FAIL")
    finally:
        store.close()
        primary.close()


def test_equivalent_awb_spellings_share_mutation_lock(monkeypatch):
    monkeypatch.setattr(main, "AWB_LOCKS", {})

    async def scenario():
        active = 0
        maximum = 0
        first_inside = asyncio.Event()
        release = asyncio.Event()

        async def mutation(awb):
            nonlocal active, maximum
            async with main.awb_mutation_lock(awb):
                active += 1
                maximum = max(maximum, active)
                if active == 1:
                    first_inside.set()
                    await release.wait()
                active -= 1

        first = asyncio.create_task(mutation(" AWB-Case "))
        await first_inside.wait()
        second = asyncio.create_task(mutation("awb-case"))
        await asyncio.sleep(0)
        assert maximum == 1
        release.set()
        await asyncio.gather(first, second)
        assert maximum == 1

    asyncio.run(scenario())
    assert main.AWB_LOCKS == {}


def test_stop_recovery_cannot_clear_without_all_case_evidence():
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-ONE", awb=" AwB-X ")
    database.mark_stop_recovery_required(conversation_id="C-TWO", awb="awb-x")
    cases = database.stop_recovery_cases()
    assert len(cases) == 2
    with pytest.raises(DatabaseUnavailable):
        database.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-100")
    database.reconcile_stop_recovery_case(cases[0]["case_id"], "operator-test", "x" * 40, "suppression_verified", "ticket-101")
    with pytest.raises(DatabaseUnavailable):
        database.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-100")
    database.reconcile_stop_recovery_case(cases[1]["case_id"], "operator-test", "x" * 40, "case_reconstructed", "ticket-102")
    database.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-103")
    assert not database.stop_recovery_required()
    database.close()


def test_unidentified_stop_recovery_case_cannot_be_cleared():
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required()
    with pytest.raises(DatabaseUnavailable):
        database.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-100")
    database.close()


def test_marker_close_failure_stays_inside_fail_closed_handling(tmp_path, monkeypatch):
    store = StopSuppressionStore(str(tmp_path / "marker-store.sqlite3"))
    real_close = suppression_module.os.close
    failed_once = {"value": False}

    def close_with_one_error(descriptor):
        if not failed_once["value"]:
            failed_once["value"] = True
            raise OSError("injected close failure")
        return real_close(descriptor)

    monkeypatch.setattr(suppression_module.os, "close", close_with_one_error)
    assert store._mark_failed() is False
    assert failed_once["value"]
    assert (tmp_path / "marker-store.sqlite3.lockout").exists()


@pytest.mark.parametrize("failure", ["primary_lockout", "suppression_unavailable", "primary_check"])
def test_readiness_checks_each_stop_dependency(monkeypatch, failure):
    class FakeDB:
        def stop_recovery_required(self):
            return failure == "primary_lockout"

        def check(self):
            return failure != "primary_check"

    class FakeSuppression:
        def check(self):
            return failure != "suppression_unavailable"

    monkeypatch.setattr(main, "db", FakeDB())
    monkeypatch.setattr(main, "suppression", FakeSuppression())
    response = main.ready()
    assert response.status_code == 503


@pytest.mark.parametrize("version,checkpoint", [(2, "v2_to_v3"), (3, "v3_to_v4"), (4, "v4_to_v5")])
def test_migration_checkpoint_failure_rolls_back_and_keeps_version(tmp_path, monkeypatch, version, checkpoint):
    path = str(tmp_path / f"migration-{version}.sqlite3")
    database = Database(path)
    database.initialize()
    c = {"id": "C-MIG", "ndr": {"ndr_id": "N-MIG", "awb": "AwB-MIG", "customer": {}},
         "status": "resolved", "outcome": "payment-mode", "tms_write_sync": "verified", "timeline": []}
    database.save(c)
    database._connection.execute(
        "INSERT INTO tms_operations(operation_id,conversation_id,operation_type,idempotency_key,status,reason,created,updated) VALUES(?,?,?,?,?,?,?,?)",
        ("OP-MIG", "C-MIG", "payment-mode", "KEY-MIG", "verified", "legacy", 1, 1),
    )
    database._connection.execute(f"PRAGMA user_version={version}")
    database.close()

    def fail(name, connection):
        if name == checkpoint:
            raise RuntimeError("injected migration failure")

    monkeypatch.setattr(Database, "_migration_checkpoint", staticmethod(fail))
    failed = Database(path)
    with pytest.raises(DatabaseUnavailable):
        failed.initialize()
    failed.close()
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == version
    raw_row = raw.execute("SELECT data FROM conv WHERE id='C-MIG'").fetchone()
    assert raw_row is not None
    assert json.loads(raw_row[0])["status"] == "resolved"
    assert raw.execute("SELECT status FROM tms_operations WHERE operation_id='OP-MIG'").fetchone()[0] == "verified"
    raw.close()


def test_customer_http_projection_shows_migration_correction(monkeypatch, tmp_path):
    path = str(tmp_path / "customer-migration.sqlite3")
    database = Database(path)
    database.initialize()
    c = {"id": "C-CORRECTION", "ndr": {"ndr_id": "N-C", "awb": "AWB-C", "customer": {}},
         "status": "resolved", "outcome": "payment-mode",
         "tms_write_sync": "verified", "tms_write_action": "payment-mode",
         "timeline": [{"who": "agent", "text": "Earlier success message"}]}
    database.save(c)
    database._connection.execute(
        "INSERT INTO tms_operations(operation_id,conversation_id,operation_type,idempotency_key,status,reason,created,updated) VALUES(?,?,?,?,?,?,?,?)",
        ("OP-CORRECTION", c["id"], "payment-mode", "KEY-CORRECTION", "verified", "legacy", 1, 1),
    )
    database._connection.execute("PRAGMA user_version=2")
    database.close()
    database = Database(path)
    database.initialize()
    store = StopSuppressionStore(":memory:")
    store.initialize()
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main, "suppression", store)

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            return await client.get("/api/chat/C-CORRECTION")

    response = asyncio.run(request())
    assert response.status_code == 200
    assert any("under review" in entry["text"] for entry in response.json()["timeline"])
    assert any("Earlier success message" == entry["text"] for entry in response.json()["timeline"])
    assert all(entry["who"] != "system" for entry in response.json()["timeline"])
    store.close()
    database.close()

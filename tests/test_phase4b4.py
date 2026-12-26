import asyncio

import httpx
import pytest

from app import main
from app.database import Database, DatabaseUnavailable
from app.suppression import StopSuppressionStore, SuppressionUnavailable
from app.tms import VerificationStatus, WriteResult, write_idempotency_key


def conversation(identifier="C-RECOVERY-HTTP", awb="AWB-RECOVERY-HTTP"):
    return {
        "id": identifier,
        "ndr": {"ndr_id": f"N-{identifier}", "awb": awb, "customer": {"preferred_language": "en"}},
        "lang": "en", "status": "open", "outcome": None,
        "pending": {"action": "rto", "body": {"reason": "refusal"}},
        "timeline": [], "last": 1, "created": 1, "reminded": False,
    }


def post_chat(identifier, text):
    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            return await client.post(f"/api/chat/{identifier}", json={"text": text})
    return asyncio.run(request())


def test_random_chat_id_during_existing_lockout_does_not_create_case(monkeypatch):
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-ORIGINAL", awb="AWB-ORIGINAL")
    original_cases = database.stop_recovery_cases()
    monkeypatch.setattr(main, "db", database)

    response = post_chat("random-conversation-id", "yes")

    assert response.status_code == 503
    assert [row["case_id"] for row in database.stop_recovery_cases()] == [
        row["case_id"] for row in original_cases
    ]
    database.close()


def test_new_stop_sidecar_failure_records_identified_recovery_case(monkeypatch):
    database = Database(":memory:")
    database.initialize()
    c = conversation()
    database.save(c)

    class FailedSuppression:
        def record_conversation_stop(self, _conversation_id):
            raise SuppressionUnavailable("synthetic STOP store failure")

    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main, "suppression", FailedSuppression())
    response = post_chat(c["id"], "STOP")

    assert response.status_code == 503
    cases = database.stop_recovery_cases()
    assert len(cases) == 1
    assert cases[0]["identified"] == 1
    assert cases[0]["conversation_id"] == c["id"]
    assert cases[0]["canonical_awb"] == "awb-recovery-http"
    database.close()


def test_new_stop_failure_without_primary_record_creates_unidentified_case(monkeypatch):
    database = Database(":memory:")
    database.initialize()

    class FailedSuppression:
        def record_conversation_stop(self, _conversation_id):
            raise SuppressionUnavailable("synthetic STOP store failure")

    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main, "suppression", FailedSuppression())
    response = post_chat("unknown-conversation", "STOP")

    assert response.status_code == 503
    cases = database.stop_recovery_cases()
    assert len(cases) == 1 and cases[0]["identified"] == 0
    with pytest.raises(DatabaseUnavailable):
        database.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-100")
    database.close()


@pytest.mark.parametrize(
    "table,column",
    [
        ("conv", "awb_canonical"),
        ("tms_operations", "reason"),
        ("db_health_probe", "checked_at"),
        ("awb_identity_collisions", "previous_outcome"),
        ("stop_recovery_state", "reason"),
        ("stop_recovery_cases", "canonical_awb"),
        ("stop_recovery_reconciliations", "evidence"),
    ],
)
def test_current_schema_missing_required_column_fails_startup_and_readiness(
    tmp_path, monkeypatch, table, column
):
    path = str(tmp_path / f"missing-{table}-{column}.sqlite3")
    setup = Database(path)
    setup.initialize()
    if table == "conv":
        setup._connection.execute("DROP INDEX idx_conv_awb_canonical")
    setup._connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    setup._connection.execute(f"PRAGMA user_version={5}")
    setup.close()

    broken = Database(path)
    monkeypatch.setattr(main, "db", broken)
    with pytest.raises(DatabaseUnavailable):
        broken.initialize()
    response = main.ready()
    assert response.status_code == 503
    broken.close()


def test_unresolved_case_blocks_readiness_even_if_global_flag_is_false(monkeypatch):
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-UNRESOLVED", awb="AWB-UNRESOLVED")
    database._connection.execute("UPDATE stop_recovery_state SET fail_closed=0 WHERE id=1")
    monkeypatch.setattr(main, "db", database)

    assert database.stop_recovery_required() is True
    assert main.ready().status_code == 503

    with pytest.raises(DatabaseUnavailable):
        database.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-100")

    async def startup():
        async with main.life(main.app):
            pytest.fail("startup must stay blocked by unresolved recovery evidence")

    with pytest.raises(SuppressionUnavailable):
        asyncio.run(startup())
    database.close()


def test_empty_reconciliation_evidence_does_not_clear_recovery():
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-EVIDENCE", awb="AWB-EVIDENCE")
    case = database.stop_recovery_cases()[0]
    database.reconcile_stop_recovery_case(case["case_id"], "operator-test", "x" * 40, "suppression_verified", "ticket-101")
    database._connection.execute(
        "UPDATE stop_recovery_reconciliations SET evidence=' ' WHERE case_id=?", (case["case_id"],)
    )

    assert database.stop_recovery_required() is True
    with pytest.raises(DatabaseUnavailable):
        database.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-100")
    database.close()


def test_uncertain_write_readback_preserves_durable_intent(monkeypatch):
    database = Database(":memory:")
    database.initialize()
    c = conversation("C-UNCERTAIN", "AWB-UNCERTAIN")
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main, "KEYS", {c["id"]: "mock-key"})
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    database.save(c)

    class ReadbackUnavailableTMS:
        async def call(self, *args, **kwargs):
            return None

        async def write(self, _ndr, _action, _body):
            return WriteResult(VerificationStatus.UNVERIFIED, "readback_unavailable")

        async def verify_write(self, *_args, **_kwargs):
            return WriteResult(VerificationStatus.UNVERIFIED, "readback_unavailable")

    monkeypatch.setattr(main, "TMS", lambda _key: ReadbackUnavailableTMS())
    asyncio.run(main.customer(c["id"], "yes"))
    operation = database.operation_by_key(write_idempotency_key(c["ndr"], "rto", {"reason": "refusal"}))
    assert operation["status"] == "uncertain"
    assert database.load(c["id"])["status"] == "human"
    database.close()


@pytest.mark.parametrize("marker_kind", ["regular", "dangling_symlink"])
def test_existing_marker_entries_block_suppression_startup(tmp_path, marker_kind):
    path = tmp_path / f"stop-{marker_kind}.sqlite3"
    marker = tmp_path / f"stop-{marker_kind}.sqlite3.lockout"
    if marker_kind == "regular":
        marker.write_text("STOP_STORAGE_FAIL_CLOSED\n", encoding="utf-8")
    else:
        try:
            marker.symlink_to(tmp_path / "missing-target")
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation is unavailable on this platform")
    store = StopSuppressionStore(str(path))
    with pytest.raises(SuppressionUnavailable):
        store.initialize()
    assert store._failed is True
    assert not path.exists()


def test_marker_creation_rejects_existing_symlink(tmp_path):
    path = tmp_path / "stop.sqlite3"
    marker = tmp_path / "stop.sqlite3.lockout"
    try:
        marker.symlink_to(tmp_path / "missing-target")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable on this platform")
    store = StopSuppressionStore(str(path))
    assert store._mark_failed() is False


def test_marker_filesystem_inspection_error_fails_closed(tmp_path, monkeypatch):
    store = StopSuppressionStore(str(tmp_path / "stop.sqlite3"))

    def deny_lstat(_path):
        raise PermissionError("injected marker inspection error")

    monkeypatch.setattr("app.suppression.os.lstat", deny_lstat)
    with pytest.raises(SuppressionUnavailable):
        store.initialize()
    assert store._failed is True

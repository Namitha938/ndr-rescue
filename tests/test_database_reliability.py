import asyncio
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from app import main
from app.database import Database, DatabaseUnavailable, SCHEMA_VERSION


def conversation(identifier, awb="AWB-SYNTH"):
    return {
        "id": identifier,
        "ndr": {"ndr_id": f"NDR-{identifier}", "awb": awb, "customer": {}},
        "timeline": [{"who": "agent", "text": "synthetic"}],
        "status": "open",
    }


def test_memory_database_initializes_repeatedly_and_preserves_records():
    db = Database(":memory:")
    db.initialize()
    connection = db._connection
    db.save(conversation("C-MEMORY"))

    db.initialize()

    assert db._connection is connection
    assert db.load("C-MEMORY")["id"] == "C-MEMORY"
    assert db.check() is True
    assert db._connection.execute("SELECT id FROM db_health_probe").fetchone() == (1,)
    db.close()
    assert db.initialized is False


def test_database_rejects_unavailable_path_without_exposing_it(tmp_path, caplog):
    secretish_path = tmp_path / "private-folder" / "ndr.db"
    db = Database(str(secretish_path))

    with pytest.raises(DatabaseUnavailable, match="database unavailable"):
        db.initialize()

    assert str(secretish_path) not in caplog.text
    assert not secretish_path.exists()


def test_database_transaction_rolls_back_all_changes_after_failure():
    db = Database(":memory:")
    db.initialize()

    with pytest.raises(DatabaseUnavailable) as error:
        with db.transaction("rollback_test") as connection:
            connection.execute(
                "INSERT INTO conv(id, awb, data) VALUES(?,?,?)",
                ("C-ROLLBACK", "AWB-SYNTH", json.dumps(conversation("C-ROLLBACK"))),
            )
            connection.execute(
                "INSERT INTO conv(id, awb, data) VALUES(?,?,?)",
                ("C-ROLLBACK", "AWB-SYNTH", "{}"),
            )

    assert isinstance(error.value.__cause__, sqlite3.IntegrityError)
    assert db.load("C-ROLLBACK") is None
    db.save(conversation("C-AFTER-ROLLBACK"))
    assert db.load("C-AFTER-ROLLBACK")["id"] == "C-AFTER-ROLLBACK"
    db.close()


def test_nested_transaction_is_rejected_and_outer_transaction_rolls_back():
    db = Database(":memory:")
    db.initialize()

    with pytest.raises(RuntimeError, match="nested database transactions"):
        with db.transaction("outer") as connection:
            connection.execute(
                "INSERT INTO conv(id, awb, data) VALUES(?,?,?)",
                ("C-NESTED", "AWB-SYNTH", "{}"),
            )
            with db.transaction("inner"):
                pass

    assert db.load("C-NESTED") is None
    db.close()


def test_close_inside_transaction_is_rejected_without_closing_connection():
    db = Database(":memory:")
    db.initialize()

    with pytest.raises(RuntimeError, match="cannot close database"):
        with db.transaction("close_guard"):
            db.close()

    assert db.initialized is True
    assert db.check() is True
    db.close()


def test_concurrent_database_reads_and_writes_are_serialized():
    db = Database(":memory:")
    db.initialize()

    def write_and_read(number):
        identifier = f"C-{number}"
        db.save(conversation(identifier, f"AWB-{number}"))
        return db.load(identifier)["id"]

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(write_and_read, range(80)))
        snapshots = list(pool.map(lambda _: len(db.everything()), range(12)))

    assert len(set(results)) == 80
    assert all(count == 80 for count in snapshots)
    db.close()


def test_legacy_schema_migration_preserves_duplicate_awb_conversations(tmp_path):
    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(path)
    legacy.execute("CREATE TABLE conv(id TEXT PRIMARY KEY, awb TEXT, data TEXT)")
    for identifier in ("C-LEGACY-1", "C-LEGACY-2"):
        legacy.execute(
            "INSERT INTO conv(id, awb, data) VALUES(?,?,?)",
            (identifier, "AWB-DUPLICATE", json.dumps(conversation(identifier, "AWB-DUPLICATE"))),
        )
    legacy.commit()
    legacy.close()

    db = Database(str(path))
    db.initialize()
    stored = db.everything()

    assert {item["id"] for item in stored} == {"C-LEGACY-1", "C-LEGACY-2"}
    connection = db._connection
    assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    indexes = connection.execute("PRAGMA index_list(conv)").fetchall()
    awb_index = next(row for row in indexes if row[1] == "idx_conv_awb")
    assert awb_index[2] == 0  # Non-unique: existing duplicate AWBs are preserved.
    db.initialize()
    assert len(db.everything()) == 2
    db.close()


def test_phase_4a_schema_migrates_to_operation_ledger_without_data_loss(tmp_path):
    path = tmp_path / "phase-4a.db"
    legacy = sqlite3.connect(path)
    legacy.execute("CREATE TABLE conv(id TEXT PRIMARY KEY, awb TEXT, data TEXT)")
    legacy.execute("CREATE INDEX idx_conv_awb ON conv(awb)")
    legacy.execute(
        "INSERT INTO conv VALUES(?,?,?)",
        ("C-PHASE-4A", "AWB-SYNTH", json.dumps(conversation("C-PHASE-4A"))),
    )
    legacy.execute("PRAGMA user_version=1")
    legacy.commit()
    legacy.close()

    db = Database(str(path))
    db.initialize()

    assert db.load("C-PHASE-4A")["id"] == "C-PHASE-4A"
    assert db._connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert db._connection.execute(
        "SELECT COUNT(*) FROM tms_operations"
    ).fetchone()[0] == 0
    assert db.check() is True
    db.close()


def test_phase_4b_verified_rows_are_downgraded_when_attribution_semantics_change(tmp_path, monkeypatch):
    path = tmp_path / "phase-4b-semantics.db"
    db = Database(str(path))
    db.initialize()
    db._connection.execute(
        "INSERT INTO tms_operations(operation_id, conversation_id, operation_type, "
        "idempotency_key, status, reason, created, updated) "
        "VALUES(?,?,?,?,?,?,?,?)",
        ("OP-1", "C-1", "payment-mode", "KEY-1", "verified", "payment_mode_verified", 1, 1),
    )
    legacy_conversation = conversation("C-LEGACY-VERIFIED", "AWB-LEGACY-VERIFIED")
    legacy_conversation.update(
        status="resolved", outcome="payment-mode", tms_write_sync="verified",
        tms_write_action="payment-mode", pending=None,
    )
    db.save(legacy_conversation)
    db._connection.execute("PRAGMA user_version=2")
    db.close()

    migrated = Database(str(path))
    migrated.initialize()
    operation = migrated.operation_by_key("KEY-1")
    assert operation["status"] == "unverified"
    assert operation["reason"] == "legacy_state_match_attribution_unverified"
    migrated_conversation = migrated.load("C-LEGACY-VERIFIED")
    assert migrated_conversation["status"] == "human"
    assert migrated_conversation["outcome"] is None
    assert migrated_conversation["tms_write_sync"] == "state_matched"
    assert migrated_conversation["human_reason"] == "tms_operation_attribution_unverified"
    assert migrated_conversation["timeline"][-1]["who"] == "correction"
    assert "cannot confirm" in migrated_conversation["timeline"][-1]["text"]
    monkeypatch.setattr(main, "db", migrated)
    projection = main.view("C-LEGACY-VERIFIED")["timeline"]
    assert projection[-1]["who"] == "correction"
    assert "under review" in projection[-1]["text"]
    assert migrated._connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    migrated.close()


def test_startup_fails_safely_when_database_is_unavailable(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "missing-parent" / "ndr.db"))
    monkeypatch.setattr(main, "db", db)

    async def start_lifecycle():
        async with main.life(main.app):
            raise AssertionError("unavailable database must block startup")

    with pytest.raises(DatabaseUnavailable, match="database unavailable"):
        asyncio.run(start_lifecycle())
    assert db.initialized is False


def test_lifecycle_initializes_before_serving_and_closes_on_shutdown(monkeypatch):
    db = Database(":memory:")
    monkeypatch.setattr(main, "db", db)

    async def idle_background():
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "background", idle_background)

    async def lifecycle():
        async with main.life(main.app):
            assert db.initialized is True
            assert db.check() is True

    asyncio.run(lifecycle())
    assert db.initialized is False


def test_startup_backfill_failure_closes_both_resources(monkeypatch):
    db = Database(":memory:")
    db.initialize()
    c = conversation("C-BACKFILL-FAIL", "AWB-BACKFILL-FAIL")
    db.save(c)
    store = main.StopSuppressionStore(":memory:")
    store.initialize()
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "suppression", store)

    def fail_backfill(*args, **kwargs):
        raise main.SuppressionUnavailable("synthetic backfill failure")

    store.register_conversation = fail_backfill

    async def start():
        async with main.life(main.app):
            raise AssertionError("backfill failure must stop startup")

    with pytest.raises(main.SuppressionUnavailable):
        asyncio.run(start())
    assert db.initialized is False
    assert store._connection is None


def test_shutdown_suppression_close_failure_still_closes_primary(monkeypatch):
    db = Database(":memory:")
    store = main.StopSuppressionStore(":memory:")
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "suppression", store)

    def fail_close():
        raise main.SuppressionUnavailable("synthetic shutdown close failure")

    store.close = fail_close

    async def lifecycle():
        async with main.life(main.app):
            pass

    asyncio.run(lifecycle())
    assert db.initialized is False


def test_readiness_reports_database_health_without_details(monkeypatch):
    healthy = Database(":memory:")
    healthy.initialize()
    monkeypatch.setattr(main, "db", healthy)

    async def check_health():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            live = await client.get("/health/live")
            ready = await client.get("/health/ready")
            assert live.status_code == 200
            assert live.json() == {"status": "ok"}
            assert ready.status_code == 200
            assert ready.json() == {"status": "ready"}

            healthy.close()
            unavailable = await client.get("/health/ready")
            assert unavailable.status_code == 503
            assert unavailable.json() == {"status": "not_ready"}
            assert "database" not in unavailable.text.lower()
            db_error = await client.get("/api/chat/synthetic-conversation-id")
            assert db_error.status_code == 503
            assert db_error.json() == {"detail": "Service temporarily unavailable"}

    try:
        asyncio.run(check_health())
    finally:
        healthy.close()


def test_readable_but_unwritable_database_is_not_ready(monkeypatch):
    db = Database(":memory:")
    db.initialize()
    db._connection.execute("PRAGMA query_only=ON")
    monkeypatch.setattr(main, "db", db)

    assert db._connection.execute("SELECT 1").fetchone() == (1,)
    assert db.check() is False

    async def request_readiness():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            response = await client.get("/health/ready")
            assert response.status_code == 503
            assert response.json() == {"status": "not_ready"}

    asyncio.run(request_readiness())
    db.close()


def test_failed_health_write_probe_returns_not_ready(monkeypatch):
    db = Database(":memory:")
    db.initialize()
    monkeypatch.setattr(main, "db", db)

    def failed_probe(connection):
        raise sqlite3.OperationalError("synthetic probe failure")

    db._write_health_probe = failed_probe
    assert db.check() is False

    async def request_readiness():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            response = await client.get("/health/ready")
            assert response.status_code == 503
            assert response.json() == {"status": "not_ready"}

    asyncio.run(request_readiness())
    db.close()


def test_readiness_probe_wait_is_bounded_by_database_lock_timeout():
    db = Database(":memory:")
    db.initialize()
    locked = threading.Event()
    release = threading.Event()

    def hold_lock():
        with db._lock:
            locked.set()
            release.wait(timeout=3)

    thread = threading.Thread(target=hold_lock)
    thread.start()
    assert locked.wait(timeout=1)
    started = time.monotonic()
    try:
        assert db.check() is False
        assert time.monotonic() - started < 2
    finally:
        release.set()
        thread.join(timeout=1)
        db.close()


class FaultyConnection:
    def __init__(self, connection):
        self.connection = connection
        self.fail_commit = False
        self.fail_rollback = False

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def commit(self):
        if self.fail_commit:
            raise sqlite3.OperationalError("synthetic commit failure")
        return self.connection.commit()

    def rollback(self):
        if self.fail_rollback:
            raise sqlite3.OperationalError("synthetic rollback failure")
        return self.connection.rollback()


def faulty_database():
    return Database(
        ":memory:",
        connection_factory=lambda *args, **kwargs: FaultyConnection(
            sqlite3.connect(*args, **kwargs)
        ),
    )


def test_commit_failure_poisons_connection_and_rejects_later_operations():
    db = faulty_database()
    db.initialize()
    db._connection.fail_commit = True

    with pytest.raises(DatabaseUnavailable):
        db.save(conversation("C-COMMIT-FAIL"))

    assert db.check() is False
    with pytest.raises(DatabaseUnavailable):
        db.load("C-COMMIT-FAIL")
    with pytest.raises(DatabaseUnavailable):
        db.save(conversation("C-AFTER-COMMIT-FAIL"))
    db.close()


def test_rollback_failure_poisons_connection_and_rejects_later_operations():
    db = faulty_database()
    db.initialize()
    db._connection.fail_rollback = True

    with pytest.raises(DatabaseUnavailable):
        with db.transaction("rollback_fault") as connection:
            connection.execute("INSERT INTO conv VALUES('C-ROLLBACK-FAIL','A','{}')")
            connection.execute("INSERT INTO conv VALUES('C-ROLLBACK-FAIL','A','{}')")

    assert db.check() is False
    with pytest.raises(DatabaseUnavailable):
        db.everything()
    with pytest.raises(DatabaseUnavailable):
        db.save(conversation("C-AFTER-ROLLBACK-FAIL"))
    db.close()


def test_schema_newer_than_application_is_rejected_without_changes(tmp_path):
    path = tmp_path / "future-schema.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE conv(id TEXT PRIMARY KEY, awb TEXT, data TEXT)")
    raw.execute("INSERT INTO conv VALUES('C-FUTURE','AWB-SYNTH','{}')")
    raw.execute("PRAGMA user_version=999")
    raw.commit()
    raw.close()

    db = Database(str(path))
    with pytest.raises(DatabaseUnavailable):
        db.initialize()

    verify = sqlite3.connect(path)
    assert verify.execute("SELECT COUNT(*) FROM conv").fetchone()[0] == 1
    assert verify.execute("PRAGMA user_version").fetchone()[0] == 999
    verify.close()

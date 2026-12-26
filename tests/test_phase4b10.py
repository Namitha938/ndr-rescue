import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.suppression import StopSuppressionStore, SuppressionUnavailable


OPERATOR = "operator-phase4b10"
TOKEN = "phase4b10-test-token-" + "x" * 40


def _new_store(path, monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    store = StopSuppressionStore(str(path))
    store.initialize()
    return store


def _state(path):
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT fail_closed,lockout_generation FROM suppression_state WHERE id=1"
        ).fetchone()
    finally:
        connection.close()


def test_resolution_for_a_cannot_clear_generation_b_and_b_survives_restart(monkeypatch, tmp_path):
    sidecar_path = tmp_path / "generation-race.sqlite3"
    first = _new_store(sidecar_path, monkeypatch)
    second = StopSuppressionStore(str(sidecar_path))
    second.initialize()
    generation_a = first.fail_closed_global()
    assert generation_a

    resolver_entered = threading.Event()
    allow_resolver_to_continue = threading.Event()
    b_trigger_attempted = threading.Event()
    original_connect = sqlite3.connect

    def gated_connect(database, *args, **kwargs):
        if threading.current_thread().name.startswith("lockout-resolver"):
            resolver_entered.set()
            assert allow_resolver_to_continue.wait(timeout=5)
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr("app.suppression.sqlite3.connect", gated_connect)

    def resolve_a():
        first.resolve_global_lockout(
            OPERATOR, TOKEN, "INC-GEN-A", "Reviewed generation A", generation_a
        )

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="lockout-resolver") as executor:
        future = executor.submit(resolve_a)
        assert resolver_entered.wait(timeout=5)
        generation_b = second.fail_closed_global()
        b_trigger_attempted.set()
        assert b_trigger_attempted.is_set()
        allow_resolver_to_continue.set()
        with pytest.raises(SuppressionUnavailable, match="no longer active"):
            future.result(timeout=5)

    assert generation_b and generation_b != generation_a
    assert _state(sidecar_path) == (1, generation_b)
    assert first._marker_generation() == generation_b
    audits = first._connection.execute(
        "SELECT generation,outcome FROM suppression_lockout_resolutions "
        "WHERE generation IN (?,?) ORDER BY resolved_at,resolution_id",
        (generation_a, generation_b),
    ).fetchall()
    assert (generation_a, "triggered") in audits
    assert (generation_a, "superseded") in audits
    assert (generation_a, "rejected_stale_generation") in audits
    assert (generation_b, "triggered") in audits

    first.close()
    second.close()
    restarted = StopSuppressionStore(str(sidecar_path))
    with pytest.raises(SuppressionUnavailable):
        restarted.initialize()
    assert restarted.current_global_lockout_generation() == generation_b
    assert restarted._marker_generation() == generation_b
    restarted.close()


def test_concurrent_global_failures_get_distinct_serialized_generations(monkeypatch, tmp_path):
    sidecar_path = tmp_path / "concurrent-triggers.sqlite3"
    stores = [_new_store(sidecar_path, monkeypatch), StopSuppressionStore(str(sidecar_path))]
    stores[1].initialize()
    start = threading.Barrier(3)

    def trigger(store):
        start.wait(timeout=5)
        return store.fail_closed_global()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(trigger, store) for store in stores]
        start.wait(timeout=5)
        generations = [future.result(timeout=5) for future in futures]

    assert all(generations)
    assert len(set(generations)) == 2
    active_generation = _state(sidecar_path)[1]
    assert active_generation in generations
    assert stores[0]._marker_generation() == active_generation
    triggered = stores[0]._connection.execute(
        "SELECT generation FROM suppression_lockout_resolutions WHERE outcome='triggered'"
    ).fetchall()
    assert {row[0] for row in triggered} == set(generations)
    for store in stores:
        store.close()


def test_marker_mismatch_is_audited_and_remains_locked(monkeypatch, tmp_path):
    sidecar_path = tmp_path / "marker-mismatch.sqlite3"
    store = _new_store(sidecar_path, monkeypatch)
    generation = store.fail_closed_global()
    with open(store.lockout_path, "w", encoding="ascii") as marker:
        marker.write("NDR-STOP-LOCKOUT:" + "f" * 32 + "\n")

    with pytest.raises(SuppressionUnavailable, match="does not match"):
        store.resolve_global_lockout(OPERATOR, TOKEN, "INC-MISMATCH", "Reviewed marker mismatch", generation)
    assert _state(sidecar_path) == (1, generation)
    assert store._marker_generation() == "f" * 32
    assert store._connection.execute(
        "SELECT outcome FROM suppression_lockout_resolutions "
        "WHERE generation=? AND evidence_ref='INC-MISMATCH'", (generation,),
    ).fetchone() == ("resolution_failed_marker_mismatch",)
    store.close()


def test_missing_marker_needs_explicit_operator_review_and_repeat_is_idempotent(monkeypatch, tmp_path):
    sidecar_path = tmp_path / "missing-marker.sqlite3"
    store = _new_store(sidecar_path, monkeypatch)
    generation = store.fail_closed_global()
    assert generation
    store.close()
    (tmp_path / "missing-marker.sqlite3.lockout").unlink()

    recovery = StopSuppressionStore(str(sidecar_path))
    recovery.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-MISSING", "Reviewed missing marker for exact generation", generation
    )
    recovery.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-MISSING", "Reviewed missing marker for exact generation", generation
    )
    assert _state(sidecar_path) == (0, None)
    assert recovery._connection is None
    connection = sqlite3.connect(sidecar_path)
    try:
        assert connection.execute(
            "SELECT outcome FROM suppression_lockout_resolutions "
            "WHERE generation=? AND evidence_ref='INC-MISSING'", (generation,),
        ).fetchall() == [("resolved_marker_missing_reviewed",)]
    finally:
        connection.close()
    recovery.initialize()
    assert recovery.check()
    recovery.close()


def test_clear_transaction_rollback_leaves_lockout_and_can_be_reviewed_again(monkeypatch, tmp_path):
    sidecar_path = tmp_path / "clear-rollback.sqlite3"
    store = _new_store(sidecar_path, monkeypatch)
    generation = store.fail_closed_global()

    monkeypatch.setattr(
        StopSuppressionStore, "_global_lockout_clear_checkpoint",
        staticmethod(lambda _connection: (_ for _ in ()).throw(RuntimeError("injected clear failure"))),
    )
    with pytest.raises(SuppressionUnavailable, match="could not be committed"):
        store.resolve_global_lockout(OPERATOR, TOKEN, "INC-ROLLBACK", "Review clear rollback", generation)
    assert _state(sidecar_path) == (1, generation)
    assert store._marker_generation() is None
    store.close()

    monkeypatch.setattr(
        StopSuppressionStore, "_global_lockout_clear_checkpoint", staticmethod(lambda _connection: None)
    )
    recovered = StopSuppressionStore(str(sidecar_path))
    recovered.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-ROLLBACK-RETRY", "Reviewed rollback and missing marker", generation
    )
    assert _state(sidecar_path) == (0, None)
    recovered.close()


def test_lockout_schema_upgrade_rolls_back_and_retries(monkeypatch, tmp_path):
    sidecar_path = tmp_path / "schema-upgrade.sqlite3"
    raw = sqlite3.connect(sidecar_path)
    raw.execute(
        "CREATE TABLE suppression_state(id INTEGER PRIMARY KEY CHECK(id=1), "
        "fail_closed INTEGER NOT NULL CHECK(fail_closed IN (0,1)))"
    )
    raw.execute("INSERT INTO suppression_state VALUES(1,0)")
    raw.execute(
        "CREATE TABLE suppression_lockout_resolutions(resolution_id TEXT PRIMARY KEY, "
        "operator TEXT NOT NULL,evidence_ref TEXT NOT NULL,reason TEXT NOT NULL,resolved_at REAL NOT NULL)"
    )
    raw.execute(
        "INSERT INTO suppression_lockout_resolutions VALUES(?,?,?,?,?)",
        ("historic-audit", "previous-operator", "INC-OLD", "Preserved old evidence", 12.5),
    )
    raw.execute(
        "CREATE TABLE awb_ambiguities(canonical_awb TEXT PRIMARY KEY,original_awbs TEXT NOT NULL,"
        "source_refs TEXT NOT NULL,created REAL NOT NULL)"
    )
    raw.execute(
        "INSERT INTO awb_ambiguities VALUES(?,?,?,?)",
        ("awb-existing", '["AWB-Existing","awb-existing"]', '["C-1","N-1"]', 9.5),
    )
    raw.commit()
    raw.close()

    monkeypatch.setattr(
        StopSuppressionStore, "_global_lockout_schema_checkpoint",
        staticmethod(lambda _connection: (_ for _ in ()).throw(RuntimeError("injected schema failure"))),
    )
    failed = StopSuppressionStore(str(sidecar_path))
    with pytest.raises(SuppressionUnavailable):
        failed.initialize()
    failed.close()
    raw = sqlite3.connect(sidecar_path)
    try:
        state_columns = {row[1] for row in raw.execute("PRAGMA table_info(suppression_state)")}
        audit_columns = {row[1] for row in raw.execute("PRAGMA table_info(suppression_lockout_resolutions)")}
        assert "lockout_generation" not in state_columns
        assert "generation" not in audit_columns
        assert "outcome" not in audit_columns
        assert raw.execute(
            "SELECT resolution_id,operator,evidence_ref,reason,resolved_at "
            "FROM suppression_lockout_resolutions"
        ).fetchall() == [
            ("historic-audit", "previous-operator", "INC-OLD", "Preserved old evidence", 12.5)
        ]
        assert raw.execute("SELECT * FROM awb_ambiguities").fetchall() == [
            ("awb-existing", '["AWB-Existing","awb-existing"]', '["C-1","N-1"]', 9.5)
        ]
    finally:
        raw.close()

    marker = tmp_path / "schema-upgrade.sqlite3.lockout"
    if marker.exists():
        marker.unlink()
    monkeypatch.setattr(
        StopSuppressionStore, "_global_lockout_schema_checkpoint", staticmethod(lambda _connection: None)
    )
    upgraded = StopSuppressionStore(str(sidecar_path))
    upgraded.initialize()
    assert "lockout_generation" in {
        row[1] for row in upgraded._connection.execute("PRAGMA table_info(suppression_state)")
    }
    assert upgraded._connection.execute(
        "SELECT resolution_id,evidence_ref FROM suppression_lockout_resolutions"
    ).fetchall() == [("historic-audit", "INC-OLD")]
    assert upgraded._connection.execute(
        "SELECT canonical_awb FROM awb_ambiguities"
    ).fetchall() == [("awb-existing",)]
    upgraded.close()


def test_legacy_global_lockout_adopts_matching_generation_and_remains_recoverable(monkeypatch, tmp_path):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    sidecar_path = tmp_path / "legacy-active-lockout.sqlite3"
    raw = sqlite3.connect(sidecar_path)
    raw.execute(
        "CREATE TABLE suppression_state(id INTEGER PRIMARY KEY CHECK(id=1), "
        "fail_closed INTEGER NOT NULL CHECK(fail_closed IN (0,1)))"
    )
    raw.execute("INSERT INTO suppression_state VALUES(1,1)")
    raw.execute(
        "CREATE TABLE suppression_lockout_resolutions(resolution_id TEXT PRIMARY KEY, "
        "operator TEXT NOT NULL,evidence_ref TEXT NOT NULL,reason TEXT NOT NULL,resolved_at REAL NOT NULL)"
    )
    raw.commit()
    raw.close()

    store = StopSuppressionStore(str(sidecar_path))
    with pytest.raises(SuppressionUnavailable, match="unavailable"):
        store.initialize()
    generation = store.current_global_lockout_generation()
    assert _state(sidecar_path) == (1, generation)
    assert store._marker_generation() == generation
    store.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-LEGACY-LOCK", "Reviewed adopted legacy lockout", generation
    )
    assert _state(sidecar_path) == (0, None)
    store.close()

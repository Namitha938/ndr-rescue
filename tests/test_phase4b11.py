import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.suppression import StopSuppressionStore, SuppressionUnavailable, is_lockout_generation


OPERATOR = "operator-phase4b11"
TOKEN = "phase4b11-audit-token-" + "q" * 40


def _store(path, monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    result = StopSuppressionStore(str(path))
    result.initialize()
    return result


def _state(path):
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT fail_closed,lockout_generation,marker_sync_status FROM suppression_state WHERE id=1"
        ).fetchone()
    finally:
        connection.close()


def _audit(path, generation, outcome):
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT COUNT(*) FROM suppression_lockout_resolutions WHERE generation=? AND outcome=?",
            (generation, outcome),
        ).fetchone()[0]
    finally:
        connection.close()


def test_trigger_b_survives_two_marker_write_failures_and_a_cannot_clear_it(monkeypatch, tmp_path):
    path = tmp_path / "trigger-b-marker-failure.sqlite3"
    store = _store(path, monkeypatch)
    generation_a = store.fail_closed_global()
    store._write_generation_marker = lambda _generation: (_ for _ in ()).throw(OSError("marker failure"))
    store._mark_failed = lambda _generation=None: False

    generation_b = store.fail_closed_global()
    assert generation_b and generation_b != generation_a
    assert _state(path) == (1, generation_b, "mismatch")
    with pytest.raises(SuppressionUnavailable, match="no longer active"):
        store.resolve_global_lockout(OPERATOR, TOKEN, "INC-A", "Review A", generation_a)
    assert _state(path)[1] == generation_b
    assert _audit(path, generation_b, "marker_sync_failed") == 1
    store.close()

    restarted = StopSuppressionStore(str(path))
    with pytest.raises(SuppressionUnavailable):
        restarted.initialize()
    assert restarted.current_global_lockout_generation() == generation_b
    restarted.repair_global_lockout_marker(
        OPERATOR, TOKEN, "INC-REPAIR-B", "Repair exact active generation", generation_b
    )
    with pytest.raises(SuppressionUnavailable, match="no longer active"):
        restarted.resolve_global_lockout(OPERATOR, TOKEN, "INC-A", "Review A", generation_a)
    assert _state(path)[1] == generation_b
    assert restarted._marker_generation() == generation_b
    restarted.close()


def test_new_lockout_is_durable_when_both_marker_writes_fail_from_clear_state(monkeypatch, tmp_path):
    path = tmp_path / "initial-marker-failure.sqlite3"
    store = _store(path, monkeypatch)
    store._write_generation_marker = lambda _generation: (_ for _ in ()).throw(PermissionError("no marker write"))
    store._mark_failed = lambda _generation=None: False

    generation = store.fail_closed_global()
    assert is_lockout_generation(generation)
    assert _state(path) == (1, generation, "mismatch")
    assert store.check() is False
    assert store._marker_generation() is None
    store.close()

    restarted = StopSuppressionStore(str(path))
    with pytest.raises(SuppressionUnavailable):
        restarted.initialize()
    assert restarted.current_global_lockout_generation() == generation
    assert restarted._marker_generation() == generation
    assert _state(path)[0] == 1
    restarted.close()


def test_hard_crash_after_sqlite_commit_repairs_exact_generation_in_fresh_process(monkeypatch, tmp_path):
    path = tmp_path / "hard-crash-after-commit.sqlite3"
    marker = Path(str(path) + ".lockout")
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    environment = os.environ.copy()
    child = f"""
import os
from app.suppression import StopSuppressionStore
store = StopSuppressionStore({str(path)!r})
store.initialize()
store._global_lockout_post_commit_checkpoint = lambda _connection, _generation: os._exit(74)
store.fail_closed_global()
"""
    crashed = subprocess.run(
        [sys.executable, "-c", child], cwd=Path(__file__).resolve().parents[1],
        env=environment, capture_output=True, text=True, timeout=10,
    )
    assert crashed.returncode == 74
    generation = _state(path)[1]
    assert is_lockout_generation(generation)
    assert _state(path) == (1, generation, "pending")
    assert not marker.exists()

    restarted_child = f"""
import json
import sqlite3
from app.suppression import StopSuppressionStore, SuppressionUnavailable
store = StopSuppressionStore({str(path)!r})
try:
    store.initialize()
except SuppressionUnavailable:
    pass
generation = store.current_global_lockout_generation()
marker_generation = store._marker_generation()
blocked_before = not store.check()
store.close()
store = StopSuppressionStore({str(path)!r})
try:
    store.initialize()
except SuppressionUnavailable:
    pass
repeat_generation = store.current_global_lockout_generation()
repeat_marker = store._marker_generation()
blocked_after_repeat_startup = not store.check()
try:
    store.resolve_global_lockout({OPERATOR!r}, 'wrong-token', 'INC-HARD-CRASH', 'review', generation)
except SuppressionUnavailable:
    unauthorized_rejected = True
else:
    unauthorized_rejected = False
store.resolve_global_lockout({OPERATOR!r}, {TOKEN!r}, 'INC-HARD-CRASH', 'review', generation)
db = sqlite3.connect({str(path)!r})
state_after = db.execute(
    'SELECT fail_closed,lockout_generation,marker_sync_status FROM suppression_state WHERE id=1'
).fetchone()
db.close()
print(json.dumps({{'generation': generation, 'marker_generation': marker_generation,
                  'blocked_before': blocked_before, 'unauthorized_rejected': unauthorized_rejected,
                  'repeat_generation': repeat_generation, 'repeat_marker': repeat_marker,
                  'blocked_after_repeat_startup': blocked_after_repeat_startup,
                  'state_after': state_after, 'ready_after': store.check()}}))
store.close()
"""
    recovered = subprocess.run(
        [sys.executable, "-c", restarted_child], cwd=Path(__file__).resolve().parents[1],
        env=environment, capture_output=True, text=True, timeout=10,
    )
    assert recovered.returncode == 0, recovered.stderr
    result = json.loads(recovered.stdout)
    assert result == {
        "generation": generation,
        "marker_generation": generation,
        "blocked_before": True,
        "unauthorized_rejected": True,
        "repeat_generation": generation,
        "repeat_marker": generation,
        "blocked_after_repeat_startup": True,
        "state_after": [0, None, "clear"],
        "ready_after": True,
    }


def test_historical_uuid_collision_is_rejected_and_fresh_generation_is_used(monkeypatch, tmp_path):
    path = tmp_path / "uuid-collision.sqlite3"
    store = _store(path, monkeypatch)
    old_generation = store.fail_closed_global()
    store.resolve_global_lockout(OPERATOR, TOKEN, "INC-OLD", "Resolved prior generation", old_generation)
    fresh_generation = "a" * 32
    generated = iter([
        old_generation, fresh_generation,
        "b" * 32,  # audit row ID
        "c" * 32,  # marker temp-file ID
        "d" * 32,  # marker synchronization audit row ID
    ])
    with patch(
        "app.suppression.uuid.uuid4",
        side_effect=lambda: SimpleNamespace(hex=next(generated)),
    ):
        active_generation = store.fail_closed_global()
    assert active_generation == fresh_generation
    assert active_generation != old_generation
    assert _state(path)[0:2] == (1, fresh_generation)
    store.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-OLD", "Resolved prior generation", old_generation
    )
    assert _state(path)[0:2] == (1, fresh_generation)
    store.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-NEW", "Resolve fresh generation", fresh_generation
    )
    store.close()


@pytest.mark.parametrize(
    "operator_id,operator_token,expected_code",
    [("", "", 2), (OPERATOR, "short", 2)],
)
def test_recovery_cli_rejects_missing_or_weak_credentials(
    tmp_path, operator_id, operator_token, expected_code,
):
    environment = os.environ.copy()
    environment["STOP_RECOVERY_OPERATOR_ID"] = operator_id
    environment["STOP_RECOVERY_OPERATOR_TOKEN"] = operator_token
    command = [
        sys.executable, "scripts/review_legacy_recovery.py", "resolve-sidecar-lockout",
        "--stop-db", str(tmp_path / "unused-sidecar.sqlite3"), "--generation", "a" * 32,
        "--evidence", "INC-CLI", "--reason", "CLI credential test",
    ]
    result = subprocess.run(
        command, cwd=Path(__file__).resolve().parents[1], env=environment,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == expected_code
    assert "credentials are not configured" in result.stderr


def test_recovery_cli_rejects_invalid_generation_and_resolves_exact_active_generation(
    monkeypatch, tmp_path,
):
    path = tmp_path / "cli-recovery.sqlite3"
    store = _store(path, monkeypatch)
    generation = store.fail_closed_global()
    environment = os.environ.copy()
    base = [
        sys.executable, "scripts/review_legacy_recovery.py", "resolve-sidecar-lockout",
        "--stop-db", str(path), "--evidence", "INC-CLI", "--reason", "CLI recovery test",
    ]
    cwd = Path(__file__).resolve().parents[1]
    invalid = subprocess.run(
        base + ["--generation", "not-a-generation"], cwd=cwd, env=environment,
        capture_output=True, text=True, timeout=10,
    )
    assert invalid.returncode == 2
    assert "generation must be 32 lowercase UUID hex characters" in invalid.stderr
    resolved = subprocess.run(
        base + ["--generation", generation], cwd=cwd, env=environment,
        capture_output=True, text=True, timeout=10,
    )
    assert resolved.returncode == 0, resolved.stderr
    assert _state(path) == (0, None, "clear")
    assert not Path(str(path) + ".lockout").exists()
    store.close()


def test_crash_after_marker_unlink_restarts_with_same_recoverable_generation(monkeypatch, tmp_path):
    path = tmp_path / "clear-crash-recovery.sqlite3"
    store = _store(path, monkeypatch)
    generation = store.fail_closed_global()
    monkeypatch.setattr(
        StopSuppressionStore, "_global_lockout_clear_checkpoint",
        staticmethod(lambda _connection: (_ for _ in ()).throw(RuntimeError("crash after unlink"))),
    )
    with pytest.raises(SuppressionUnavailable):
        store.resolve_global_lockout(
            OPERATOR, TOKEN, "INC-CRASH", "Review crash window", generation
        )
    assert _state(path)[0:2] == (1, generation)
    assert store._marker_generation() is None
    store.close()

    monkeypatch.setattr(
        StopSuppressionStore, "_global_lockout_clear_checkpoint", staticmethod(lambda _connection: None)
    )
    restarted = StopSuppressionStore(str(path))
    with pytest.raises(SuppressionUnavailable):
        restarted.initialize()
    assert restarted._marker_generation() == generation
    assert restarted.current_global_lockout_generation() == generation
    restarted.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-CRASH-REVIEW", "Reviewed crash window after restart", generation
    )
    assert _state(path) == (0, None, "clear")
    assert _audit(path, generation, "resolved") == 1
    restarted.close()


def test_stale_resolved_marker_creates_new_generation_and_never_reuses_old_id(monkeypatch, tmp_path):
    path = tmp_path / "stale-marker.sqlite3"
    store = _store(path, monkeypatch)
    old_generation = store.fail_closed_global()
    store.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-OLD", "Resolved old generation", old_generation
    )
    Path(store.lockout_path).write_text(
        "NDR-STOP-LOCKOUT:" + old_generation + "\n", encoding="ascii"
    )
    store.close()

    restarted = StopSuppressionStore(str(path))
    with pytest.raises(SuppressionUnavailable):
        restarted.initialize()
    new_generation = restarted.current_global_lockout_generation()
    assert new_generation != old_generation
    assert _state(path) == (1, new_generation, "synced")
    assert restarted._marker_generation() == new_generation
    assert _audit(path, old_generation, "stale_marker_detected") == 1
    restarted.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-OLD", "Resolved old generation", old_generation
    )
    assert _state(path)[1] == new_generation
    restarted.close()


@pytest.mark.parametrize(
    "contents",
    [
        "NDR-STOP-LOCKOUT:deadbeef\n",
        "NDR-STOP-LOCKOUT:" + "A" * 32 + "\n",
        "NDR-STOP-LOCKOUT:not-a-uuid\n",
        "NDR-STOP-LOCKOUT:abc\n",
        "NDR-STOP-LOCKOUT:" + "a" * 32 + " \n",
        "NDR-STOP-LOCKOUT:" + "a" * 32 + "\nextra\n",
        "unexpected marker contents\n",
    ],
)
def test_malformed_marker_requires_authenticated_repair_before_resolution(monkeypatch, tmp_path, contents):
    path = tmp_path / ("malformed-" + str(abs(hash(contents))) + ".sqlite3")
    store = _store(path, monkeypatch)
    Path(store.lockout_path).write_text(contents, encoding="ascii")

    generation = store.current_global_lockout_generation()
    assert is_lockout_generation(generation)
    assert store._marker_generation() == "malformed"
    with pytest.raises(SuppressionUnavailable, match="does not match"):
        store.resolve_global_lockout(
            OPERATOR, TOKEN, "INC-MALFORMED", "Do not clear from malformed marker", generation
        )
    assert _state(path)[0:2] == (1, generation)
    assert _audit(path, generation, "malformed_marker_detected") >= 1
    store.repair_global_lockout_marker(
        OPERATOR, TOKEN, "INC-MALFORMED-REPAIR", "Reviewed malformed marker", generation
    )
    assert store._marker_generation() == generation
    store.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-MALFORMED-RESOLVE", "Resolved after authenticated repair", generation
    )
    assert _state(path)[0] == 0
    store.close()


def test_unlink_failure_keeps_generation_active_and_audited(monkeypatch, tmp_path):
    path = tmp_path / "unlink-failure.sqlite3"
    store = _store(path, monkeypatch)
    generation = store.fail_closed_global()
    original_unlink = Path.unlink

    def failed_unlink(target, *args, **kwargs):
        if str(target) == store.lockout_path:
            raise PermissionError("injected unlink failure")
        return original_unlink(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failed_unlink)
    with pytest.raises(SuppressionUnavailable):
        store.resolve_global_lockout(
            OPERATOR, TOKEN, "INC-UNLINK", "Review unlink failure", generation
        )
    monkeypatch.setattr(Path, "unlink", original_unlink)
    assert _state(path)[0:2] == (1, generation)
    assert store._marker_generation() == generation
    assert _audit(path, generation, "resolution_failed:PermissionError") == 1
    store.close()


def test_sqlite_update_failure_leaves_restart_blocking_marker(monkeypatch, tmp_path):
    path = tmp_path / "sqlite-update-failure.sqlite3"
    store = _store(path, monkeypatch)
    store._connection.execute(
        "CREATE TRIGGER reject_global_lockout BEFORE UPDATE OF fail_closed ON suppression_state "
        "BEGIN SELECT RAISE(ABORT,'injected update failure'); END"
    )
    assert store.fail_closed_global() is None
    store.close()

    restarted = StopSuppressionStore(str(path))
    with pytest.raises(SuppressionUnavailable):
        restarted.initialize()
    # Model storage recovery after the injected SQLite constraint failure.
    recovery_connection = sqlite3.connect(path)
    recovery_connection.execute("DROP TRIGGER reject_global_lockout")
    recovery_connection.commit()
    recovery_connection.close()
    fresh_generation = restarted.current_global_lockout_generation()
    assert is_lockout_generation(fresh_generation)
    assert _state(path)[0:2] == (1, fresh_generation)
    restarted.close()


def test_sqlite_commit_failure_leaves_marker_orphan_that_becomes_fresh_lockout(monkeypatch, tmp_path):
    path = tmp_path / "sqlite-commit-failure.sqlite3"
    store = _store(path, monkeypatch)
    real_connection = store._connection

    class CommitFailure:
        def __getattr__(self, name):
            return getattr(real_connection, name)

        def commit(self):
            raise sqlite3.OperationalError("injected commit failure")

    store._connection = CommitFailure()
    assert store.fail_closed_global() is None
    store._connection = real_connection
    marker_generation = store._marker_generation()
    assert is_lockout_generation(marker_generation)
    assert _state(path)[0] == 0
    store.close()

    restarted = StopSuppressionStore(str(path))
    with pytest.raises(SuppressionUnavailable):
        restarted.initialize()
    active_generation = restarted.current_global_lockout_generation()
    assert active_generation != marker_generation
    assert _state(path)[0:2] == (1, active_generation)
    assert restarted._marker_generation() == active_generation
    restarted.close()


def test_concurrent_resolution_attempts_do_not_clear_newer_generation(monkeypatch, tmp_path):
    path = tmp_path / "resolve-race.sqlite3"
    first = _store(path, monkeypatch)
    second = StopSuppressionStore(str(path))
    second.initialize()
    generation_a = first.fail_closed_global()
    generation_b = second.fail_closed_global()
    start = threading.Barrier(3)

    def resolve(store, evidence):
        start.wait(timeout=5)
        try:
            store.resolve_global_lockout(OPERATOR, TOKEN, evidence, "concurrent attempt", generation_a)
            return "resolved"
        except SuppressionUnavailable:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(resolve, first, "INC-RESOLVE-1"),
            executor.submit(resolve, second, "INC-RESOLVE-2"),
        ]
        start.wait(timeout=5)
        results = [future.result(timeout=5) for future in futures]
    assert results == ["rejected", "rejected"]
    assert _state(path)[0:2] == (1, generation_b)
    assert first._marker_generation() == generation_b
    first.close()
    second.close()


def test_failure_started_during_resolution_gets_new_generation_after_clear(monkeypatch, tmp_path):
    path = tmp_path / "resolution-trigger-order.sqlite3"
    resolving = _store(path, monkeypatch)
    triggering = StopSuppressionStore(str(path))
    triggering.initialize()
    generation_a = resolving.fail_closed_global()
    resolution_inside_tx = threading.Event()
    let_resolution_finish = threading.Event()
    trigger_started = threading.Event()
    original_checkpoint = StopSuppressionStore._global_lockout_clear_checkpoint

    def paused_checkpoint(connection):
        resolution_inside_tx.set()
        assert let_resolution_finish.wait(timeout=5)
        original_checkpoint(connection)

    monkeypatch.setattr(
        StopSuppressionStore, "_global_lockout_clear_checkpoint", staticmethod(paused_checkpoint)
    )

    def resolve_a():
        resolving.resolve_global_lockout(
            OPERATOR, TOKEN, "INC-A", "Resolve generation A", generation_a
        )

    def trigger_b():
        trigger_started.set()
        return triggering.fail_closed_global()

    with ThreadPoolExecutor(max_workers=2) as executor:
        resolution = executor.submit(resolve_a)
        assert resolution_inside_tx.wait(timeout=5)
        failure = executor.submit(trigger_b)
        assert trigger_started.wait(timeout=5)
        let_resolution_finish.set()
        resolution.result(timeout=5)
        generation_b = failure.result(timeout=5)

    assert generation_b and generation_b != generation_a
    assert _state(path)[0:2] == (1, generation_b)
    assert triggering._marker_generation() == generation_b
    assert _audit(path, generation_a, "resolved") == 1
    assert _audit(path, generation_b, "triggered") == 1
    # A repeat of the exact successful resolution is idempotent, and cannot
    # touch the subsequently created generation B.
    resolving.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-A", "Resolve generation A", generation_a
    )
    assert _state(path)[1] == generation_b
    resolving.close()
    triggering.close()


def test_concurrent_failure_triggers_generate_distinct_audited_generations(monkeypatch, tmp_path):
    path = tmp_path / "concurrent-triggers.sqlite3"
    stores = [_store(path, monkeypatch), StopSuppressionStore(str(path))]
    stores[1].initialize()
    start = threading.Barrier(3)

    def trigger(store):
        start.wait(timeout=5)
        return store.fail_closed_global()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(trigger, store) for store in stores]
        start.wait(timeout=5)
        generations = [future.result(timeout=5) for future in futures]

    assert all(is_lockout_generation(value) for value in generations)
    assert generations[0] != generations[1]
    active = _state(path)[1]
    assert active in generations
    assert stores[0]._marker_generation() == active
    assert sum(_audit(path, value, "triggered") for value in generations) == 2
    for store in stores:
        store.close()

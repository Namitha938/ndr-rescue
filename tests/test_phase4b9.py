import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager

import pytest

from app import main
from app.database import Database, DatabaseUnavailable, SCHEMA_VERSION
from app.suppression import StopSuppressionStore, SuppressionUnavailable


OPERATOR = "operator-phase4b9"
TOKEN = "t" * 48


def _conversation(identifier, ndr_id, awb):
    return {
        "id": identifier,
        "ndr": {"ndr_id": ndr_id, "awb": awb, "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"},
        "status": "open", "timeline": [], "pending": None, "outcome": None,
    }


def _make_v6_database(path, cases=1):
    database = Database(str(path))
    database.initialize()
    database.save(_conversation("C-LEGACY", "N-LEGACY", "AWB-LEGACY"))
    for index in range(cases):
        database.mark_stop_recovery_required(
            conversation_id=f"C-LEGACY-{index}", awb=f"AWB-LEGACY-{index}"
        )
    episode_id = database._connection.execute(
        "SELECT episode_id FROM stop_recovery_state WHERE id=1"
    ).fetchone()[0]
    case_ids = [row[0] for row in database._connection.execute(
        "SELECT case_id FROM stop_recovery_cases WHERE episode_id=? ORDER BY case_id", (episode_id,)
    )]
    database.close()

    connection = sqlite3.connect(path)
    started = connection.execute(
        "SELECT started FROM stop_recovery_episodes WHERE episode_id=?", (episode_id,)
    ).fetchone()[0]
    legacy_number = float(started.split(":", 1)[1])
    connection.execute("ALTER TABLE stop_recovery_episodes RENAME TO stop_recovery_episodes_v9")
    connection.execute(
        "CREATE TABLE stop_recovery_episodes(episode_id TEXT PRIMARY KEY,started REAL NOT NULL,cleared REAL,reason TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO stop_recovery_episodes VALUES(?,?,NULL,'synthetic-v6')",
        (episode_id, legacy_number),
    )
    connection.execute("DROP TABLE stop_recovery_episodes_v9")
    connection.execute("ALTER TABLE stop_recovery_reconciliations RENAME TO stop_recovery_reconciliations_v9")
    connection.execute(
        "CREATE TABLE stop_recovery_reconciliations(case_id TEXT PRIMARY KEY,operator TEXT NOT NULL,evidence TEXT NOT NULL,reconciled_at REAL NOT NULL,episode_id TEXT,action TEXT,evidence_ref TEXT)"
    )
    connection.execute("DROP TABLE stop_recovery_reconciliations_v9")
    connection.execute("DROP TABLE stop_recovery_legacy_case_reviews")
    connection.execute("DROP TABLE stop_recovery_legacy_episode_reviews")
    connection.execute("PRAGMA user_version=6")
    connection.commit()
    connection.close()
    return episode_id, case_ids, legacy_number


def _open_migrated_v6(path):
    database = Database(str(path))
    database.initialize()
    assert database._connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    return database


def test_durable_ambiguity_marker_survives_restart_and_requires_operator(monkeypatch, tmp_path):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    primary_path = tmp_path / "primary.sqlite3"
    sidecar_path = tmp_path / "stops.sqlite3"
    primary = Database(str(primary_path))
    primary.initialize()
    sidecar = StopSuppressionStore(str(sidecar_path))
    sidecar.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", sidecar)
    monkeypatch.setattr(main, "GLOBAL_AUTOMATION_BLOCK", False)
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    original_collision_writer = Database._mark_awb_collision_on

    async def scenario():
        first = {"ndr_id": "N-MARK-1", "awb": "AWB-MARK", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}
        second = {**first, "ndr_id": "N-MARK-2", "awb": " awb-mark "}
        await main.ingest(first, "mock")

        def fail_primary(*_args, **_kwargs):
            raise sqlite3.OperationalError("injected primary collision failure")

        monkeypatch.setattr(Database, "_mark_awb_collision_on", staticmethod(fail_primary))
        with pytest.raises(DatabaseUnavailable):
            await main.ingest(second, "mock")
        assert sidecar.is_awb_ambiguous("AWB-MARK")
        marker = sidecar._connection.execute(
            "SELECT original_awbs,source_refs FROM awb_ambiguities WHERE canonical_awb='awb-mark'"
        ).fetchone()
        assert set(json.loads(marker[0])) == {"AWB-MARK", " awb-mark "}
        assert "N-MARK-2" in json.loads(marker[1])

    asyncio.run(scenario())
    monkeypatch.setattr(Database, "_mark_awb_collision_on", staticmethod(original_collision_writer))
    primary.close()
    sidecar.close()

    primary = Database(str(primary_path))
    primary.initialize()
    sidecar = StopSuppressionStore(str(sidecar_path))
    sidecar.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", sidecar)
    assert sidecar.ambiguous_awbs() == ["awb-mark"]
    assert main.is_ambiguous("AWB-MARK") and main.is_ambiguous(" awb-mark ")
    with pytest.raises(SuppressionUnavailable):
        asyncio.run(main.ingest(
            {"ndr_id": "N-MARK-2", "awb": "awb-mark", "customer": {},
             "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock"
        ))

    class NoMutationTMS:
        calls = 0
        async def write(self, *_args, **_kwargs):
            self.calls += 1

    fake_tms = NoMutationTMS()
    monkeypatch.setattr(main, "tms_for", lambda _conversation: fake_tms)
    old_conversation = primary.everything()[0]
    reply = asyncio.run(main.customer(old_conversation["id"], "yes"))
    assert reply
    assert fake_tms.calls == 0
    stopped = asyncio.run(main.customer(old_conversation["id"], "stop"))
    assert stopped
    assert fake_tms.calls == 0
    with pytest.raises(SuppressionUnavailable):
        sidecar.resolve_awb_ambiguity("AWB-MARK", OPERATOR, "wrong-token", "INC-1", "reviewed")
    sidecar.resolve_awb_ambiguity("AWB-MARK", OPERATOR, TOKEN, "INC-1", "Source records reviewed")
    assert not sidecar.is_awb_ambiguous("AWB-MARK")
    assert sidecar._connection.execute(
        "SELECT COUNT(*) FROM awb_ambiguity_resolutions WHERE canonical_awb='awb-mark'"
    ).fetchone()[0] == 1
    primary.close()
    sidecar.close()


def test_sidecar_marker_failure_persists_global_lockout_across_restart(monkeypatch, tmp_path):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    primary_path = tmp_path / "primary-global.sqlite3"
    sidecar_path = tmp_path / "stops-global.sqlite3"
    primary = Database(str(primary_path))
    primary.initialize()
    sidecar = StopSuppressionStore(str(sidecar_path))
    sidecar.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", sidecar)
    monkeypatch.setattr(main, "GLOBAL_AUTOMATION_BLOCK", False)
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    monkeypatch.setattr(Database, "_mark_awb_collision_on", staticmethod(
        lambda *_args, **_kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("primary failure"))
    ))
    monkeypatch.setattr(sidecar, "mark_awb_ambiguous", lambda *_args, **_kwargs: (_ for _ in ()).throw(SuppressionUnavailable("sidecar failure")))

    async def scenario():
        await main.ingest({"ndr_id": "N-GLOBAL-1", "awb": "AWB-GLOBAL", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock")
        with pytest.raises(Exception):
            await main.ingest({"ndr_id": "N-GLOBAL-2", "awb": " awb-global ", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock")

    asyncio.run(scenario())
    assert main.GLOBAL_AUTOMATION_BLOCK
    assert sidecar._connection.execute(
        "SELECT fail_closed FROM suppression_state WHERE id=1"
    ).fetchone() == (1,)
    primary.close()
    sidecar.close()
    restarted = StopSuppressionStore(str(sidecar_path))
    with pytest.raises(SuppressionUnavailable):
        restarted.initialize()
    generation = restarted.current_global_lockout_generation()
    restarted.resolve_global_lockout(
        OPERATOR, TOKEN, "INC-GLOBAL-LOCK", "Reviewed global failure", generation
    )
    restarted.initialize()
    assert restarted.check()
    assert restarted._connection.execute(
        "SELECT COUNT(*) FROM suppression_lockout_resolutions WHERE evidence_ref='INC-GLOBAL-LOCK'"
    ).fetchone()[0] == 1
    restarted.close()


def test_complete_local_persistence_failure_blocks_current_process(monkeypatch):
    primary = Database(":memory:")
    primary.initialize()
    sidecar = StopSuppressionStore(":memory:")
    sidecar.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", sidecar)
    monkeypatch.setattr(main, "GLOBAL_AUTOMATION_BLOCK", False)
    monkeypatch.setattr(Database, "_mark_awb_collision_on", staticmethod(
        lambda *_args, **_kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("primary failure"))
    ))
    monkeypatch.setattr(sidecar, "mark_awb_ambiguous", lambda *_args, **_kwargs: (_ for _ in ()).throw(SuppressionUnavailable("sidecar failure")))
    monkeypatch.setattr(sidecar, "fail_closed_global", lambda: (_ for _ in ()).throw(SuppressionUnavailable("global lockout write failure")))

    async def scenario():
        await main.ingest({"ndr_id": "N-TOTAL-1", "awb": "AWB-TOTAL", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock")
        with pytest.raises(Exception):
            await main.ingest({"ndr_id": "N-TOTAL-2", "awb": " awb-total ", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock")

    asyncio.run(scenario())
    assert main.GLOBAL_AUTOMATION_BLOCK
    with pytest.raises(SuppressionUnavailable):
        main.is_suppressed("AWB-UNRELATED")
    primary.close()
    sidecar.close()


def test_ingestion_waits_for_mutation_and_rechecks_stop(monkeypatch):
    primary = Database(":memory:")
    primary.initialize()
    sidecar = StopSuppressionStore(":memory:")
    sidecar.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", sidecar)
    monkeypatch.setattr(main, "AWB_LOCKS", {})
    original_lock = main.awb_mutation_lock
    ingestion_waiting = asyncio.Event()

    @asynccontextmanager
    async def observed_lock(awb):
        if asyncio.current_task().get_name() == "ingestion-waiter":
            ingestion_waiting.set()
        async with original_lock(awb):
            yield

    monkeypatch.setattr(main, "awb_mutation_lock", observed_lock)

    async def scenario():
        await main.ingest({"ndr_id": "N-LOCK-1", "awb": "AWB-LOCK", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock")
        held = asyncio.Event()
        release = asyncio.Event()

        async def stop_mutation():
            async with original_lock("AWB-LOCK"):
                held.set()
                await release.wait()
                sidecar.record("AWB-LOCK")

        mutation = asyncio.create_task(stop_mutation(), name="stop-mutation")
        await held.wait()
        ingestion = asyncio.create_task(
            main.ingest({"ndr_id": "N-LOCK-2", "awb": "AWB-LOCK", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock"),
            name="ingestion-waiter",
        )
        await ingestion_waiting.wait()
        release.set()
        await mutation
        assert await ingestion is None
        assert len(primary.everything()) == 1

    asyncio.run(scenario())
    assert main.AWB_LOCKS == {}
    primary.close()
    sidecar.close()


def test_ingestion_first_marks_collision_before_waiting_mutation(monkeypatch):
    primary = Database(":memory:")
    primary.initialize()
    sidecar = StopSuppressionStore(":memory:")
    sidecar.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", sidecar)
    monkeypatch.setattr(main, "AWB_LOCKS", {})
    original_lock = main.awb_mutation_lock
    ingestion_inside = asyncio.Event()
    release_ingestion = asyncio.Event()
    mutation_waiting = asyncio.Event()

    @asynccontextmanager
    async def observed_lock(awb):
        task_name = asyncio.current_task().get_name()
        if task_name == "blocked-ingestion":
            async with original_lock(awb):
                ingestion_inside.set()
                await release_ingestion.wait()
                yield
        else:
            if task_name == "blocked-customer":
                mutation_waiting.set()
            async with original_lock(awb):
                yield

    monkeypatch.setattr(main, "awb_mutation_lock", observed_lock)

    class NoMutationTMS:
        calls = 0
        async def write(self, *_args, **_kwargs):
            self.calls += 1

    fake_tms = NoMutationTMS()
    monkeypatch.setattr(main, "tms_for", lambda _conversation: fake_tms)

    async def scenario():
        await main.ingest({"ndr_id": "N-RACE-1", "awb": "Café-RACE", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock")
        ingestion = asyncio.create_task(
            main.ingest({"ndr_id": "N-RACE-2", "awb": "Cafe\u0301-RACE", "customer": {}, "reason_code": "CUSTOMER_NOT_REACHABLE"}, "mock"),
            name="blocked-ingestion",
        )
        await ingestion_inside.wait()
        customer_task = asyncio.create_task(
            main.customer(primary.everything()[0]["id"], "yes"), name="blocked-customer"
        )
        await mutation_waiting.wait()
        release_ingestion.set()
        collision = await ingestion
        reply = await customer_task
        assert collision is not None
        assert reply

    asyncio.run(scenario())
    assert len(primary.everything()) == 2
    assert primary.awb_is_ambiguous("CAFÉ-RACE")
    assert fake_tms.calls == 0
    assert main.AWB_LOCKS == {}
    primary.close()
    sidecar.close()


def test_cancelled_awb_lock_waiter_releases_reference(monkeypatch):
    monkeypatch.setattr(main, "AWB_LOCKS", {})

    async def scenario():
        held = asyncio.Event()
        release = asyncio.Event()
        waiter_started = asyncio.Event()

        async def holder():
            async with main.awb_mutation_lock(" AWB-CANCEL "):
                held.set()
                await release.wait()

        async def waiter():
            waiter_started.set()
            async with main.awb_mutation_lock("awb-cancel"):
                pytest.fail("cancelled waiter unexpectedly acquired the lock")

        first = asyncio.create_task(holder())
        await held.wait()
        second = asyncio.create_task(waiter())
        await waiter_started.wait()
        with pytest.raises(asyncio.CancelledError):
            second.cancel()
            await second
        assert main.AWB_LOCKS["awb-cancel"][1] == 1
        release.set()
        await first

    asyncio.run(scenario())
    assert main.AWB_LOCKS == {}


def test_legacy_v6_review_historical_clear_and_idempotency(monkeypatch, tmp_path):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    episode_id, cases, original = _make_v6_database(tmp_path / "legacy-cleared.sqlite3")
    database = _open_migrated_v6(tmp_path / "legacy-cleared.sqlite3")
    assert database.stop_recovery_required()
    case_id = cases[0]
    database.review_legacy_recovery_case(
        episode_id, case_id, OPERATOR, TOKEN, "INC-LEGACY-CASE", "Reviewed case source", "historically_cleared"
    )
    assert database.stop_recovery_required()
    assert database.finalize_legacy_recovery_episode(
        episode_id, OPERATOR, TOKEN, "INC-LEGACY-EP", "All historical cases reviewed", "historically_cleared"
    ) is None
    assert database.finalize_legacy_recovery_episode(
        episode_id, OPERATOR, TOKEN, "INC-LEGACY-EP", "All historical cases reviewed", "historically_cleared"
    ) is None
    assert not database.stop_recovery_required()
    stored = database._connection.execute(
        "SELECT started FROM stop_recovery_episodes WHERE episode_id=?", (episode_id,)
    ).fetchone()[0]
    assert stored == f"legacy-v6:real:{original!r}"
    database.close()


def test_legacy_v6_unresolved_review_creates_linked_current_episode(monkeypatch, tmp_path):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    episode_id, cases, _ = _make_v6_database(tmp_path / "legacy-unresolved.sqlite3")
    database = _open_migrated_v6(tmp_path / "legacy-unresolved.sqlite3")
    case_id = cases[0]
    database.review_legacy_recovery_case(
        episode_id, case_id, OPERATOR, TOKEN, "INC-LEGACY-CASE", "Case remains unresolved", "unresolved"
    )
    replacement = database.finalize_legacy_recovery_episode(
        episode_id, OPERATOR, TOKEN, "INC-LEGACY-EP", "Open a fresh recovery episode", "unresolved"
    )
    assert replacement
    linked = database._connection.execute(
        "SELECT replacement_episode_id FROM stop_recovery_legacy_episode_reviews WHERE legacy_episode_id=?",
        (episode_id,),
    ).fetchone()[0]
    assert linked == replacement
    assert database._valid_recovery_timestamp(database._connection.execute(
        "SELECT started FROM stop_recovery_episodes WHERE episode_id=?", (replacement,)
    ).fetchone()[0])
    assert database.stop_recovery_required()
    assert len([case for case in database.stop_recovery_cases() if case["episode_id"] == replacement]) == 1
    assert database.finalize_legacy_recovery_episode(
        episode_id, OPERATOR, TOKEN, "INC-LEGACY-EP", "Open a fresh recovery episode", "unresolved"
    ) == replacement
    database.close()


def test_legacy_v6_partial_and_invalid_reviews_remain_blocked(monkeypatch, tmp_path):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    episode_id, cases, _ = _make_v6_database(tmp_path / "legacy-partial.sqlite3", cases=2)
    database = _open_migrated_v6(tmp_path / "legacy-partial.sqlite3")
    with pytest.raises(ValueError):
        database.review_legacy_recovery_case(
            episode_id, "   ", OPERATOR, TOKEN, "INC-BAD", "Bad case ID", "unresolved"
        )
    database.review_legacy_recovery_case(
        episode_id, cases[0], OPERATOR, TOKEN, "INC-LEGACY-1", "First case checked", "historically_cleared"
    )
    with pytest.raises(DatabaseUnavailable, match="without review"):
        database.finalize_legacy_recovery_episode(
            episode_id, OPERATOR, TOKEN, "INC-LEGACY-EP", "Only one case reviewed", "historically_cleared"
        )
    assert database.stop_recovery_required()
    database.review_legacy_recovery_case(
        episode_id, cases[1], OPERATOR, TOKEN, "INC-LEGACY-2", "Second case checked", "historically_cleared"
    )
    database.finalize_legacy_recovery_episode(
        episode_id, OPERATOR, TOKEN, "INC-LEGACY-EP", "Both cases reviewed", "historically_cleared"
    )
    assert not database.stop_recovery_required()
    database.close()


def test_legacy_invalid_case_identifiers_cannot_be_attested_away(monkeypatch, tmp_path):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OPERATOR)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    path = tmp_path / "legacy-invalid.sqlite3"
    episode_id, cases, _ = _make_v6_database(path)
    raw = sqlite3.connect(path)
    raw.execute("UPDATE stop_recovery_cases SET canonical_awb='   ' WHERE case_id=?", (cases[0],))
    raw.commit()
    raw.close()
    database = _open_migrated_v6(path)
    database.review_legacy_recovery_case(
        episode_id, cases[0], OPERATOR, TOKEN, "INC-INVALID", "Malformed identifier reviewed", "historically_cleared"
    )
    database.finalize_legacy_recovery_episode(
        episode_id, OPERATOR, TOKEN, "INC-INVALID-EP", "Operator reviewed malformed case", "historically_cleared"
    )
    assert database.stop_recovery_required()
    database.close()


def test_v7_to_v8_collision_migration_rolls_back_and_retries(monkeypatch, tmp_path):
    path = tmp_path / "v7-rollback.sqlite3"
    database = Database(str(path))
    database.initialize()
    sources = ("Café-MIGRATION", "Cafe\u0301-MIGRATION")
    for index, awb in enumerate(sources):
        conversation = _conversation(f"C-MIG-{index}", f"N-MIG-{index}", awb)
        database._connection.execute(
            "INSERT INTO conv(id,awb,data,awb_canonical) VALUES(?,?,?,?)",
            (conversation["id"], awb, json.dumps(conversation), awb.casefold()),
        )
    database._connection.execute("DROP TABLE stop_recovery_legacy_case_reviews")
    database._connection.execute("DROP TABLE stop_recovery_legacy_episode_reviews")
    database._connection.execute("PRAGMA user_version=7")
    original_rows = database._connection.execute(
        "SELECT id,awb,data,awb_canonical FROM conv ORDER BY id"
    ).fetchall()
    database.close()

    original_writer = Database._mark_awb_collision_on

    def fail_after_collision_update(*args, **kwargs):
        original_writer(*args, **kwargs)
        raise RuntimeError("injected mid-v7-to-v8 failure")

    monkeypatch.setattr(Database, "_mark_awb_collision_on", staticmethod(fail_after_collision_update))
    failed = Database(str(path))
    with pytest.raises(DatabaseUnavailable):
        failed.initialize()
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 7
    assert check.execute("SELECT id,awb,data,awb_canonical FROM conv ORDER BY id").fetchall() == original_rows
    assert check.execute("SELECT COUNT(*) FROM awb_identity_collisions").fetchone()[0] == 0
    check.close()

    monkeypatch.setattr(Database, "_mark_awb_collision_on", staticmethod(original_writer))
    retried = Database(str(path))
    retried.initialize()
    assert retried._connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert len(retried.everything()) == 2
    assert retried.awb_is_ambiguous("Café-MIGRATION")
    retried.close()

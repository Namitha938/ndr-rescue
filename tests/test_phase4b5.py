import asyncio
import logging
import sqlite3

import httpx
import pytest

from app import main
from app.database import Database, DatabaseUnavailable, SCHEMA_VERSION
from app.identity import canonical_awb, is_valid_identifier_text


OP = "operator-test"
TOKEN = "x" * 40


@pytest.mark.parametrize(
    "character",
    [
        "\u200b", "\u200c", "\u200d", "\ufeff", "\u202a", "\u202e",
        "\u2066", "\u2069", "\u034f", "\ufe0f", "\u00ad", "\u115f",
        "\ue000", "\ufdd0", "\u0080", "\u2028", "\u00a0", "\u3000",
    ],
)
def test_canonical_awb_and_recovery_ids_reject_invisible_or_nonprinting_chars(character):
    with pytest.raises(ValueError):
        canonical_awb(f"AWB{character}1")
    assert not is_valid_identifier_text(f"C{character}1")
    assert not Database._valid_recovery_identifiers(f"C{character}1", "awb-1")
    assert not Database._valid_recovery_identifiers("C-1", f"awb{character}1")


def test_identifier_validation_preserves_supported_unicode_and_awb_canonicalization():
    assert canonical_awb("  Straße-ABC  ") == "strasse-abc"
    with pytest.raises(ValueError):
        canonical_awb("\tAWB-ABC\t")
    assert is_valid_identifier_text("C-0123-legacy")
    assert Database._valid_recovery_identifiers("C-0123-legacy", "strasse-abc")
    assert not is_valid_identifier_text(" C-0123-legacy ")
    assert not is_valid_identifier_text("C-0123 legacy")
    assert not is_valid_identifier_text("   ")


def _reconcile_all(db):
    active = db._connection.execute(
        "SELECT episode_id FROM stop_recovery_state WHERE id=1"
    ).fetchone()[0]
    for case in db.stop_recovery_cases():
        if case["episode_id"] != active:
            continue
        db.reconcile_stop_recovery_case(
            case["case_id"], OP, TOKEN, "suppression_verified", "INC-123"
        )


def test_recovery_episodes_reject_stale_evidence_and_scope_cases(monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OP)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    db = Database(":memory:")
    db.initialize()
    db.mark_stop_recovery_required(conversation_id="C-1", awb=" AwB-1 ")
    first_episode = db._connection.execute(
        "SELECT episode_id FROM stop_recovery_state WHERE id=1"
    ).fetchone()[0]
    _reconcile_all(db)
    db.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-124")

    db.mark_stop_recovery_required(conversation_id="C-1", awb="awb-1")
    second_episode = db._connection.execute(
        "SELECT episode_id FROM stop_recovery_state WHERE id=1"
    ).fetchone()[0]
    assert second_episode != first_episode
    assert db.stop_recovery_required()
    with pytest.raises(DatabaseUnavailable, match="incomplete"):
        db.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-125")
    assert db.stop_recovery_required()

    db.mark_stop_recovery_required(conversation_id="C-2", awb="AWB-2")
    assert len([c for c in db.stop_recovery_cases() if c["episode_id"] == second_episode]) == 2
    with pytest.raises(DatabaseUnavailable, match="incomplete"):
        db.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-126")
    _reconcile_all(db)
    db.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-127")
    assert not db.stop_recovery_required()
    db.close()


def test_recovery_evidence_requires_authenticated_structured_operator(monkeypatch):
    monkeypatch.delenv("STOP_RECOVERY_OPERATOR_ID", raising=False)
    monkeypatch.delenv("STOP_RECOVERY_OPERATOR_TOKEN", raising=False)
    db = Database(":memory:")
    db.initialize()
    db.mark_stop_recovery_required(conversation_id="C-1", awb="AWB-1")
    case = db.stop_recovery_cases()[0]
    with pytest.raises(DatabaseUnavailable, match="authorization"):
        db.reconcile_stop_recovery_case(case["case_id"], OP, TOKEN, "suppression_verified", "INC-1")
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OP)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    with pytest.raises(DatabaseUnavailable, match="authorization"):
        db.reconcile_stop_recovery_case(case["case_id"], OP, "bad-token", "suppression_verified", "INC-1")
    with pytest.raises(ValueError):
        db.reconcile_stop_recovery_case(case["case_id"], OP, TOKEN, "freeform", "INC-1")
    db.reconcile_stop_recovery_case(case["case_id"], OP, TOKEN, "suppression_verified", "INC-1")
    db.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-2")
    db.close()


@pytest.mark.parametrize(
    "conversation_id,awb",
    [("   ", "AWB-SPACE-CONVERSATION"), ("C-SPACE-AWB", "   ")],
)
def test_malformed_recovery_identifiers_cannot_be_reconciled(conversation_id, awb):
    db = Database(":memory:")
    db.initialize()
    db.mark_stop_recovery_required(conversation_id=conversation_id, awb=awb)
    case = db.stop_recovery_cases()[0]
    assert case["identified"] == 0
    assert db.stop_recovery_required()
    with pytest.raises(DatabaseUnavailable, match="unidentified"):
        db.reconcile_stop_recovery_case(
            case["case_id"], OP, TOKEN, "suppression_verified", "INC-MALFORMED"
        )
    db.close()


def test_clearance_rejects_malformed_case_even_with_reconciliation_row(monkeypatch):
    monkeypatch.setattr(main, "db", Database(":memory:"))
    main.db.initialize()
    main.db.mark_stop_recovery_required(conversation_id="C-MALFORMED", awb="AWB-MALFORMED")
    case = main.db.stop_recovery_cases()[0]
    main.db._connection.execute(
        "UPDATE stop_recovery_cases SET conversation_id='   ' WHERE case_id=?", (case["case_id"],)
    )
    main.db._connection.execute(
        "UPDATE stop_recovery_cases SET identified=1 WHERE case_id=?", (case["case_id"],)
    )
    episode = main.db._connection.execute(
        "SELECT episode_id FROM stop_recovery_state WHERE id=1"
    ).fetchone()[0]
    main.db._connection.execute(
        "INSERT INTO stop_recovery_reconciliations(case_id,operator,evidence,reconciled_at,episode_id,action,evidence_ref) "
        "VALUES(?,?,?,?,?,?,?)",
        (case["case_id"], OP, "attested", 100, episode, "suppression_verified", "INC-MALFORMED"),
    )

    assert main.db.stop_recovery_required()
    assert main.ready().status_code == 503
    with pytest.raises(DatabaseUnavailable, match="incomplete"):
        main.db.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-CLEAR")
    main.db.close()


def test_active_episode_clearance_checks_every_case(monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OP)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    db = Database(":memory:")
    db.initialize()
    db.mark_stop_recovery_required(conversation_id="C-MULTI-1", awb="AWB-MULTI-1")
    db.mark_stop_recovery_required(conversation_id="C-MULTI-2", awb="AWB-MULTI-2")
    cases = db.stop_recovery_cases()
    db.reconcile_stop_recovery_case(
        cases[0]["case_id"], OP, TOKEN, "suppression_verified", "INC-MULTI-1"
    )
    with pytest.raises(DatabaseUnavailable, match="incomplete"):
        db.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-MULTI-CLEAR")
    assert db.stop_recovery_required()
    db.reconcile_stop_recovery_case(
        cases[1]["case_id"], OP, TOKEN, "suppression_verified", "INC-MULTI-2"
    )
    db.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-MULTI-CLEAR")
    assert not db.stop_recovery_required()
    db.close()


@pytest.mark.parametrize(
    "column,value",
    [
        ("cleared", "malformed-timestamp"),
        ("cleared", ""),
        ("started", "malformed-timestamp"),
        ("started", ""),
    ],
)
def test_malformed_episode_timestamp_keeps_readiness_closed(monkeypatch, column, value):
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-TIME", awb="AWB-TIME")
    case_id = database.stop_recovery_cases()[0]["case_id"]
    episode = database._connection.execute(
        "SELECT episode_id FROM stop_recovery_state WHERE id=1"
    ).fetchone()[0]
    database._connection.execute(
        f"UPDATE stop_recovery_episodes SET {column}=? WHERE episode_id=?", (value, episode)
    )
    database._connection.execute(
        "UPDATE stop_recovery_state SET fail_closed=0,episode_id=NULL WHERE id=1"
    )
    monkeypatch.setattr(main, "db", database)

    assert database.stop_recovery_required()
    assert main.ready().status_code == 503
    if column == "started":
        database._connection.execute(
            "UPDATE stop_recovery_state SET fail_closed=1,episode_id=? WHERE id=1", (episode,)
        )
        with pytest.raises(DatabaseUnavailable, match="unidentified"):
            database.reconcile_stop_recovery_case(
                case_id, OP, TOKEN, "suppression_verified", "INC-TIME"
            )
        with pytest.raises(DatabaseUnavailable, match="incomplete"):
            database.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-TIME")
    database.close()


def test_valid_episode_timestamps_and_valid_cleared_history_remain_ready(monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OP)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-VALID-TIME", awb="AWB-VALID-TIME")
    _reconcile_all(database)
    database.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-VALID-TIME")
    episode = database._connection.execute(
        "SELECT started,cleared FROM stop_recovery_episodes"
    ).fetchone()
    assert Database._valid_recovery_timestamp(episode[0])
    assert Database._valid_recovery_timestamp(episode[1])
    monkeypatch.setattr(main, "db", database)
    assert not database.stop_recovery_required()
    assert main.ready() == {"status": "ready"}
    database.close()


def test_malformed_timestamp_in_one_of_multiple_episodes_blocks_readiness(monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OP)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-HISTORY-1", awb="AWB-HISTORY-1")
    first_episode = database._connection.execute(
        "SELECT episode_id FROM stop_recovery_state WHERE id=1"
    ).fetchone()[0]
    _reconcile_all(database)
    database.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-HISTORY-1")
    database.mark_stop_recovery_required(conversation_id="C-HISTORY-2", awb="AWB-HISTORY-2")
    _reconcile_all(database)
    database.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-HISTORY-2")
    database._connection.execute(
        "UPDATE stop_recovery_episodes SET cleared='broken' WHERE episode_id=?", (first_episode,)
    )
    database._connection.execute(
        "UPDATE stop_recovery_state SET fail_closed=0,episode_id=NULL WHERE id=1"
    )
    monkeypatch.setattr(main, "db", database)

    assert database.stop_recovery_required()
    assert main.ready().status_code == 503
    database.close()


def test_v5_to_v6_failure_rolls_back_episode_schema_and_data(tmp_path, monkeypatch):
    path = str(tmp_path / "isolated-v5.sqlite3")
    current = Database(path)
    current.initialize()
    conversation = {
        "id": "C-ROLLBACK", "ndr": {"ndr_id": "N-ROLLBACK", "awb": "AWB-ROLLBACK", "customer": {}},
        "status": "open", "timeline": [], "pending": None, "outcome": None,
    }
    current.save(conversation)
    current._connection.execute(
        "INSERT INTO stop_recovery_state(id,fail_closed,reason,updated,episode_id) VALUES(1,1,?,?,?)",
        ("seeded-v5-lockout", 100, None),
    )
    current._connection.execute("DROP TABLE stop_recovery_episodes")
    for table, columns in (
        ("stop_recovery_state", ["episode_id"]),
        ("stop_recovery_cases", ["episode_id"]),
        ("stop_recovery_reconciliations", ["episode_id", "action", "evidence_ref"]),
    ):
        for column in columns:
            current._connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    current._connection.execute(
        "INSERT INTO stop_recovery_cases(case_id,fingerprint,canonical_awb,conversation_id,created,identified) "
        "VALUES(?,?,?,?,?,1)",
        ("CASE-ROLLBACK", "FINGERPRINT-ROLLBACK", "awb-rollback", "C-ROLLBACK", 100),
    )
    current._connection.execute(
        "INSERT INTO stop_recovery_reconciliations(case_id,operator,evidence,reconciled_at) "
        "VALUES(?,?,?,?)", ("CASE-ROLLBACK", "operator-v5", "evidence-v5", 101),
    )
    current._connection.execute("PRAGMA user_version=5")
    current.close()

    def snapshot(connection):
        return {
            "conv": connection.execute(
                "SELECT id,awb,data,awb_canonical FROM conv WHERE id='C-ROLLBACK'"
            ).fetchall(),
            "state": connection.execute(
                "SELECT id,fail_closed,reason,updated FROM stop_recovery_state"
            ).fetchall(),
            "cases": connection.execute(
                "SELECT case_id,fingerprint,canonical_awb,conversation_id,created,identified "
                "FROM stop_recovery_cases"
            ).fetchall(),
            "reconciliations": connection.execute(
                "SELECT case_id,operator,evidence,reconciled_at FROM stop_recovery_reconciliations"
            ).fetchall(),
        }

    before_connection = sqlite3.connect(path)
    original_records = snapshot(before_connection)
    before_connection.close()

    original_checkpoint = Database._migration_checkpoint
    monkeypatch.setattr(Database, "_migration_checkpoint", staticmethod(
        lambda name, _connection: (_ for _ in ()).throw(RuntimeError("injected migration failure"))
        if name == "v5_to_v6_after_schema" else None
    ))
    failed = Database(path)
    with pytest.raises(DatabaseUnavailable):
        failed.initialize()
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 5
    assert check.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_recovery_episodes'"
    ).fetchone() is None
    assert "episode_id" not in {row[1] for row in check.execute("PRAGMA table_info(stop_recovery_state)")}
    assert snapshot(check) == original_records
    assert check.execute(
        "SELECT COUNT(*) FROM stop_recovery_reconciliations"
    ).fetchone()[0] == 1
    check.close()

    monkeypatch.setattr(Database, "_migration_checkpoint", staticmethod(original_checkpoint))
    retried = Database(path)
    retried.initialize()
    assert retried._connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert retried.stop_recovery_required()
    retried.close()


def test_v5_existing_reconciliation_is_not_trusted_for_new_episode_schema(tmp_path):
    path = str(tmp_path / "isolated-v5-legacy.sqlite3")
    db = Database(path)
    db.initialize()
    db.mark_stop_recovery_required(conversation_id="C-OLD", awb="AWB-OLD")
    case = db.stop_recovery_cases()[0]
    db._connection.execute(
        "UPDATE stop_recovery_cases SET conversation_id='   ' WHERE case_id=?", (case["case_id"],)
    )
    db._connection.execute(
        "INSERT INTO stop_recovery_reconciliations(case_id,operator,evidence,reconciled_at) VALUES(?,?,?,?)",
        (case["case_id"], OP, "old evidence", 100),
    )
    db._connection.execute("DROP TABLE stop_recovery_episodes")
    for table, columns in (
        ("stop_recovery_state", ["episode_id"]),
        ("stop_recovery_cases", ["episode_id"]),
        ("stop_recovery_reconciliations", ["episode_id", "action", "evidence_ref"]),
    ):
        for column in columns:
            db._connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    db._connection.execute("PRAGMA user_version=5")
    db.close()

    upgraded = Database(path)
    upgraded.initialize()
    assert upgraded.stop_recovery_required()
    with pytest.raises(DatabaseUnavailable, match="incomplete"):
        upgraded.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-OLD")
    with pytest.raises(DatabaseUnavailable, match="unidentified"):
        upgraded.reconcile_stop_recovery_case(
            case["case_id"], OP, TOKEN, "suppression_verified", "INC-NEW"
        )
    assert upgraded.stop_recovery_required()
    assert upgraded.stop_recovery_cases()[0]["evidence"] == "old evidence"
    upgraded.close()


def test_access_log_filter_redacts_bearer_route_ids():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 1, "%s %s %s", (
        "peer", "GET", "/api/chat/sensitive-conversation-id?x=1"
    ), None)
    assert main._access_log_redactor.filter(record)
    assert "sensitive-conversation-id" not in str(record.args)
    assert "[REDACTED]" in str(record.args)


def test_ops_token_weak_configuration_disables_ops(monkeypatch):
    monkeypatch.setenv("OPS_TOKEN", "weak")
    request = httpx.Request("GET", "http://test/api/ops")
    with pytest.raises(main.HTTPException) as error:
        main.ops(request)
    assert error.value.status_code == 503


def test_ops_token_uses_strong_token(monkeypatch):
    token = "strong-" + "a" * 40
    monkeypatch.setenv("OPS_TOKEN", token)
    request = httpx.Request("GET", "http://test/api/ops", headers={"x-ops-token": token})
    assert main.ops(request) is None


def test_takeover_suppression_check_uses_canonical_awb(monkeypatch):
    database = Database(":memory:")
    database.initialize()
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", {"awb-ops"})
    monkeypatch.setenv("OPS_TOKEN", "strong-" + "a" * 40)
    database.save({
        "id": "C-OPS", "ndr": {"ndr_id": "N-OPS", "awb": "AWB-OPS", "customer": {}},
        "status": "open", "timeline": [], "pending": None, "outcome": None,
    })

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/ops/C-OPS", headers={"x-ops-token": "strong-" + "a" * 40}, json={}
            )
            assert response.status_code == 409

    try:
        asyncio.run(scenario())
    finally:
        database.close()


@pytest.mark.parametrize(
    "value",
    [True, False, "123.5", "", "broken", None, float("nan"), float("inf"), 0, -1],
)
def test_recovery_timestamp_validator_rejects_untrusted_representations(value):
    assert not Database._valid_recovery_timestamp(value)


def test_recovery_timestamps_use_tagged_text_and_round_trip():
    encoded = Database._encode_recovery_timestamp(123.5)
    assert encoded == "unix-seconds-v1:123.5"
    assert Database._valid_recovery_timestamp(encoded)
    for malformed in ("unix-seconds-v1:01.0", "unix-seconds-v1:nan", "unix-seconds-v1:inf"):
        assert not Database._valid_recovery_timestamp(malformed)


@pytest.mark.parametrize("value", [True, "123.5", "broken", float("inf"), 0, -1])
def test_sqlite_timestamp_coercions_cannot_make_episode_valid(value):
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-STRICT-TIME", awb="AWB-STRICT-TIME")
    episode = database._connection.execute(
        "SELECT episode_id FROM stop_recovery_state WHERE id=1"
    ).fetchone()[0]
    database._connection.execute(
        "UPDATE stop_recovery_episodes SET started=? WHERE episode_id=?", (value, episode)
    )
    assert database.stop_recovery_required()
    assert database.check() is True  # DB health; recovery lockout is checked separately by readiness.
    database.close()


def test_readiness_detects_deleted_reconciliation_from_cleared_episode(monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OP)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-CLEARED-EVIDENCE", awb="AWB-CLEARED-EVIDENCE")
    case_id = database.stop_recovery_cases()[0]["case_id"]
    database.reconcile_stop_recovery_case(
        case_id, OP, TOKEN, "suppression_verified", "INC-CLEARED-EVIDENCE"
    )
    database.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-CLEAR-EVIDENCE")
    database._connection.execute(
        "DELETE FROM stop_recovery_reconciliations WHERE case_id=?", (case_id,)
    )
    monkeypatch.setattr(main, "db", database)
    assert database.stop_recovery_required()
    assert main.ready().status_code == 503
    database.close()


def test_readiness_detects_corrupted_cleared_reconciliation_timestamp(monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OP)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    database = Database(":memory:")
    database.initialize()
    database.mark_stop_recovery_required(conversation_id="C-CORRUPT-EVIDENCE", awb="AWB-CORRUPT-EVIDENCE")
    case_id = database.stop_recovery_cases()[0]["case_id"]
    database.reconcile_stop_recovery_case(
        case_id, OP, TOKEN, "suppression_verified", "INC-CORRUPT-EVIDENCE"
    )
    database.clear_stop_recovery_after_reconciliation(OP, TOKEN, "INC-CLEAR-CORRUPT")
    database._connection.execute(
        "UPDATE stop_recovery_reconciliations SET reconciled_at='123.5' WHERE case_id=?", (case_id,)
    )
    monkeypatch.setattr(main, "db", database)
    assert database.stop_recovery_required()
    assert main.ready().status_code == 503
    database.close()


def test_v6_timestamp_migration_rollback_preserves_recovery_and_conversation(tmp_path, monkeypatch):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", OP)
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", TOKEN)
    path = str(tmp_path / "isolated-v6.sqlite3")
    database = Database(path)
    database.initialize()
    conversation = {
        "id": "C-V6-MIGRATION", "ndr": {"ndr_id": "N-V6-MIGRATION", "awb": "AWB-V6-MIGRATION", "customer": {}},
        "status": "open", "timeline": [], "pending": None, "outcome": None,
    }
    database.save(conversation)
    database.mark_stop_recovery_required(conversation_id=conversation["id"], awb=conversation["ndr"]["awb"])
    case = database.stop_recovery_cases()[0]
    database.reconcile_stop_recovery_case(
        case["case_id"], OP, TOKEN, "suppression_verified", "INC-V6-MIGRATION"
    )
    database.close()

    connection = sqlite3.connect(path)
    episode_id, started = connection.execute(
        "SELECT episode_id,started FROM stop_recovery_episodes"
    ).fetchone()
    reconciliation = connection.execute(
        "SELECT case_id,operator,evidence,reconciled_at,episode_id,action,evidence_ref "
        "FROM stop_recovery_reconciliations"
    ).fetchone()
    started_numeric = float(started.split(":", 1)[1])
    reconciled_numeric = float(reconciliation[3].split(":", 1)[1])
    connection.execute("ALTER TABLE stop_recovery_episodes RENAME TO stop_recovery_episodes_new")
    connection.execute(
        "CREATE TABLE stop_recovery_episodes(episode_id TEXT PRIMARY KEY,started REAL NOT NULL,cleared REAL,reason TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO stop_recovery_episodes VALUES(?,?,NULL,'legacy-v6-test')",
        (episode_id, started_numeric),
    )
    connection.execute("DROP TABLE stop_recovery_episodes_new")
    connection.execute("ALTER TABLE stop_recovery_reconciliations RENAME TO stop_recovery_reconciliations_new")
    connection.execute(
        "CREATE TABLE stop_recovery_reconciliations(case_id TEXT PRIMARY KEY,operator TEXT NOT NULL,evidence TEXT NOT NULL,reconciled_at REAL NOT NULL,episode_id TEXT,action TEXT,evidence_ref TEXT)"
    )
    connection.execute(
        "INSERT INTO stop_recovery_reconciliations VALUES(?,?,?,?,?,?,?)",
        (*reconciliation[:3], reconciled_numeric, *reconciliation[4:]),
    )
    connection.execute("DROP TABLE stop_recovery_reconciliations_new")
    connection.execute("PRAGMA user_version=6")
    connection.commit()
    before_conversation = connection.execute(
        "SELECT id,awb,data,awb_canonical FROM conv WHERE id=?", (conversation["id"],)
    ).fetchone()
    before_case = connection.execute(
        "SELECT case_id,fingerprint,canonical_awb,conversation_id,created,identified,episode_id "
        "FROM stop_recovery_cases"
    ).fetchall()
    before_rec = connection.execute(
        "SELECT case_id,operator,evidence,reconciled_at,episode_id,action,evidence_ref "
        "FROM stop_recovery_reconciliations"
    ).fetchall()
    before_episode = connection.execute("SELECT * FROM stop_recovery_episodes").fetchall()
    connection.close()

    original_checkpoint = Database._migration_checkpoint
    monkeypatch.setattr(Database, "_migration_checkpoint", staticmethod(
        lambda name, _connection: (_ for _ in ()).throw(RuntimeError("injected v6 migration failure"))
        if name == "v6_to_v7_after_copy" else None
    ))
    failed = Database(path)
    with pytest.raises(DatabaseUnavailable):
        failed.initialize()
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 6
    assert check.execute("SELECT * FROM conv WHERE id=?", (conversation["id"],)).fetchone() == before_conversation
    assert check.execute("SELECT * FROM stop_recovery_cases").fetchall() == before_case
    assert check.execute("SELECT * FROM stop_recovery_reconciliations").fetchall() == before_rec
    assert check.execute("SELECT * FROM stop_recovery_episodes").fetchall() == before_episode
    assert check.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name IN ('stop_recovery_episodes_v7','stop_recovery_reconciliations_v7')"
    ).fetchone()[0] == 0
    check.close()

    monkeypatch.setattr(Database, "_migration_checkpoint", staticmethod(original_checkpoint))
    retried = Database(path)
    retried.initialize()
    assert retried._connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    migrated_started = retried._connection.execute(
        "SELECT started FROM stop_recovery_episodes WHERE episode_id=?", (episode_id,)
    ).fetchone()[0]
    assert migrated_started.startswith("legacy-v6:real:")
    assert retried.stop_recovery_required()
    retried.close()


"""Serialized, lifecycle-managed SQLite access for conversation records."""

import json
import hashlib
import hmac
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from .identity import canonical_awb, is_valid_identifier_text


log = logging.getLogger("ndr.database")
SCHEMA_VERSION = 9


class DatabaseUnavailable(RuntimeError):
    """Raised when the configured database cannot be safely opened or used."""


class Database:
    def __init__(self, path: str, connection_factory=None):
        self.path = path
        self._connection_factory = connection_factory or sqlite3.connect
        self._connection: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._transaction_active = False
        self._poisoned = False
        self._poison_cause: Exception | None = None

    @property
    def initialized(self) -> bool:
        with self._lock:
            return self._connection is not None

    def initialize(self) -> None:
        with self._lock:
            if self._connection is not None:
                return
            self._poisoned = False
            self._poison_cause = None
            connection = None
            try:
                if not isinstance(self.path, str) or not self.path.strip():
                    raise ValueError("DB must be a non-empty path")
                connection = self._connection_factory(
                    self.path, check_same_thread=False, timeout=30, isolation_level=None
                )
                connection.execute("PRAGMA busy_timeout=30000")
                self._connection = connection
                self._migrate(connection)
            except Exception as error:
                if connection is not None:
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                    try:
                        connection.close()
                    except Exception as close_error:
                        log.warning(
                            "database operation=initialize_cleanup error=%s",
                            type(close_error).__name__,
                        )
                self._connection = None
                self._poisoned = False
                self._poison_cause = None
                log.warning("database operation=initialize error=%s", type(error).__name__)
                raise DatabaseUnavailable("database unavailable") from None

    def _migrate(self, connection: sqlite3.Connection) -> None:
        with self.transaction("schema_migration") as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise DatabaseUnavailable("database schema is newer than this application")

            if version == 0:
                table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conv'"
                ).fetchone()
                if table:
                    columns = {row[1] for row in conn.execute("PRAGMA table_info(conv)")}
                    if not {"id", "awb", "data"}.issubset(columns):
                        raise DatabaseUnavailable("database schema is incompatible")
                else:
                    conn.execute(
                        "CREATE TABLE conv(id TEXT PRIMARY KEY, awb TEXT, data TEXT)"
                    )

                # Check legacy duplicate behavior before adding only a non-unique
                # index. Existing distinct conversations for one AWB are retained.
                duplicate_awb = conn.execute(
                    "SELECT awb FROM conv WHERE awb IS NOT NULL "
                    "GROUP BY awb HAVING COUNT(*) > 1 LIMIT 1"
                ).fetchone()
                # Keep the check explicit: existing duplicates are valid legacy
                # state, so this must never become a unique index migration.
                _ = duplicate_awb
                conn.execute("CREATE INDEX IF NOT EXISTS idx_conv_awb ON conv(awb)")
                conn.execute("PRAGMA user_version=1")

            self._validate_schema(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_conv_awb ON conv(awb)")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 1:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS tms_operations("
                    "operation_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, "
                    "operation_type TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, "
                    "status TEXT NOT NULL CHECK(status IN "
                    "('intent','uncertain','verified','unverified','failed')), "
                    "reason TEXT, created REAL NOT NULL, updated REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tms_operations_conversation "
                    "ON tms_operations(conversation_id)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS db_health_probe("
                    "id INTEGER PRIMARY KEY CHECK(id=1), checked_at REAL NOT NULL)"
                )
                conn.execute("PRAGMA user_version=2")
                version = 2

            if version == 2:
                # Earlier builds called a matching shipment state "verified".
                # Those rows do not prove operation attribution, so preserve the
                # ledger while conservatively downgrading their meaning.
                conn.execute(
                    "UPDATE tms_operations SET status='unverified', "
                    "reason='legacy_state_match_attribution_unverified', updated=? "
                    "WHERE status='verified'",
                    (time.time(),),
                )
                conversations = conn.execute("SELECT id, data FROM conv").fetchall()
                for identifier, raw in conversations:
                    conversation = json.loads(raw)
                    changed = False
                    if conversation.get("tms_opt_out_sync") == "verified":
                        conversation["tms_opt_out_sync"] = "state_matched"
                        changed = True
                    if conversation.get("tms_write_sync") == "verified":
                        conversation["tms_write_sync"] = "state_matched"
                        if conversation.get("status") == "resolved":
                            conversation["status"] = "human"
                            conversation["outcome"] = None
                            conversation["human_reason"] = "tms_operation_attribution_unverified"
                            timeline = conversation.get("timeline")
                            if not isinstance(timeline, list):
                                timeline = []
                                conversation["timeline"] = timeline
                            timeline.append(
                                {
                                    "at": time.time(),
                                    "who": "correction",
                                    "text": "Correction: We cannot confirm that the requested change was completed. Your case is under review; please wait for an update.",
                                }
                            )
                            conversation["customer_correction_pending"] = True
                        changed = True
                    if changed:
                        conn.execute(
                            "UPDATE conv SET data=? WHERE id=?",
                            (json.dumps(conversation), identifier),
                        )
                self._migration_checkpoint("v2_to_v3", conn)
                conn.execute("PRAGMA user_version=3")
                version = 3

            if version == 3:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS stop_recovery_state("
                    "id INTEGER PRIMARY KEY CHECK(id=1), fail_closed INTEGER NOT NULL CHECK(fail_closed IN (0,1)), "
                    "reason TEXT, updated REAL NOT NULL)"
                )
                self._migration_checkpoint("v3_to_v4", conn)
                conn.execute("PRAGMA user_version=4")
                version = 4

            if version == 4:
                self._migrate_v4_to_v5(conn)
                conn.execute("PRAGMA user_version=5")
                version = 5

            if version == 5:
                self._migrate_v5_to_v6(conn)
                self._migration_checkpoint("v5_to_v6", conn)
                conn.execute("PRAGMA user_version=6")
                version = 6

            if version == 6:
                self._migrate_v6_to_v7(conn)
                conn.execute("PRAGMA user_version=7")
                version = 7

            if version == 7:
                self._migrate_v7_to_v8(conn)
                conn.execute("PRAGMA user_version=8")
                version = 8

            if version == 8:
                self._migrate_v8_to_v9(conn)
                conn.execute("PRAGMA user_version=9")
                version = 9

            if version == SCHEMA_VERSION:
                # A v3 database must include the operation ledger and probe table.
                for table_name in (
                    "tms_operations", "db_health_probe", "stop_recovery_state",
                    "awb_identity_collisions", "stop_recovery_cases",
                    "stop_recovery_reconciliations",
                    "stop_recovery_episodes",
                    "stop_recovery_legacy_case_reviews",
                    "stop_recovery_legacy_episode_reviews",
                ):
                    exists = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table_name,),
                    ).fetchone()
                    if not exists:
                        raise DatabaseUnavailable("database schema is incompatible")
                operation_columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(tms_operations)")
                }
                probe_columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(db_health_probe)")
                }
                required_columns = {
                    "conv": {"id", "awb", "data", "awb_canonical"},
                    "awb_identity_collisions": {
                        "canonical_awb", "conversation_id", "original_awb", "detected_at",
                        "previous_status", "previous_outcome",
                    },
                    "stop_recovery_state": {"id", "fail_closed", "reason", "updated", "episode_id"},
                    "stop_recovery_cases": {
                        "case_id", "fingerprint", "canonical_awb", "conversation_id", "created", "identified", "episode_id",
                    },
                    "stop_recovery_reconciliations": {
                        "case_id", "operator", "evidence", "reconciled_at", "episode_id", "action", "evidence_ref",
                    },
                    "stop_recovery_legacy_case_reviews": {
                        "legacy_episode_id", "legacy_case_id", "operator", "evidence_ref", "reason", "disposition", "reviewed_at",
                    },
                    "stop_recovery_legacy_episode_reviews": {
                        "legacy_episode_id", "operator", "evidence_ref", "reason", "disposition", "reviewed_at", "replacement_episode_id",
                    },
                }
                for table_name, required in required_columns.items():
                    actual = {
                        row[1] for row in conn.execute(f"PRAGMA table_info({table_name})")
                    }
                    if not required.issubset(actual):
                        raise DatabaseUnavailable("database schema is incompatible")
                for table_name, column_name in (
                    ("stop_recovery_episodes", "started"),
                    ("stop_recovery_episodes", "cleared"),
                    ("stop_recovery_reconciliations", "reconciled_at"),
                ):
                    declared_type = next(
                        row[2].upper() for row in conn.execute(f"PRAGMA table_info({table_name})")
                        if row[1] == column_name
                    )
                    if declared_type != "TEXT":
                        raise DatabaseUnavailable("database schema is incompatible")
                if not {"operation_id", "conversation_id", "operation_type", "idempotency_key", "status", "reason", "created", "updated"}.issubset(operation_columns):
                    raise DatabaseUnavailable("database schema is incompatible")
                if not {"id", "checked_at"}.issubset(probe_columns):
                    raise DatabaseUnavailable("database schema is incompatible")
            # Any intent left by an earlier process may have crossed the TMS
            # boundary. It must be reconciled by readback, never replayed blindly.
            conn.execute(
                "UPDATE tms_operations SET status='uncertain', updated=? "
                "WHERE status='intent'",
                (time.time(),),
            )

    @staticmethod
    def _migration_checkpoint(name: str, connection: sqlite3.Connection) -> None:
        """Injection point used to prove each migration is transactional."""

    def _migrate_v4_to_v5(self, connection: sqlite3.Connection) -> None:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(conv)")}
        if "awb_canonical" not in columns:
            connection.execute("ALTER TABLE conv ADD COLUMN awb_canonical TEXT")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS awb_identity_collisions("
            "canonical_awb TEXT NOT NULL, conversation_id TEXT NOT NULL, original_awb TEXT NOT NULL, "
            "detected_at REAL NOT NULL, previous_status TEXT, previous_outcome TEXT, "
            "PRIMARY KEY(canonical_awb, conversation_id))"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_conv_awb_canonical ON conv(awb_canonical)"
        )
        rows = connection.execute("SELECT id, awb, data FROM conv").fetchall()
        groups: dict[str, list[tuple[str, str, dict]]] = {}
        for identifier, stored_awb, raw in rows:
            conversation = json.loads(raw)
            original_awb = conversation.get("ndr", {}).get("awb", stored_awb)
            canonical = canonical_awb(original_awb)
            groups.setdefault(canonical, []).append((identifier, original_awb, conversation))
            connection.execute(
                "UPDATE conv SET awb_canonical=? WHERE id=?", (canonical, identifier)
            )
        for canonical, records in groups.items():
            if len({record[1] for record in records}) < 2:
                continue
            detected_at = time.time()
            for identifier, original_awb, conversation in records:
                previous_status = conversation.get("status")
                previous_outcome = conversation.get("outcome")
                connection.execute(
                    "INSERT OR IGNORE INTO awb_identity_collisions("
                    "canonical_awb, conversation_id, original_awb, detected_at, previous_status, previous_outcome) "
                    "VALUES(?,?,?,?,?,?)",
                    (canonical, identifier, original_awb, detected_at, previous_status, previous_outcome),
                )
                if previous_status != "opted_out":
                    conversation["status"] = "human"
                    conversation["human_reason"] = "awb_identity_collision"
                    conversation["outcome"] = None
                    timeline = conversation.setdefault("timeline", [])
                    if not any(e.get("who") == "correction" and e.get("reason") == "awb_identity_collision" for e in timeline):
                        timeline.append({
                            "at": detected_at,
                            "who": "correction",
                            "reason": "awb_identity_collision",
                            "text": "Correction: We cannot safely identify this shipment record. Your case is under human review.",
                        })
                    connection.execute(
                        "UPDATE conv SET data=? WHERE id=?",
                        (json.dumps(conversation), identifier),
                    )

        connection.execute(
            "CREATE TABLE IF NOT EXISTS stop_recovery_cases("
            "case_id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE, canonical_awb TEXT, "
            "conversation_id TEXT, created REAL NOT NULL, identified INTEGER NOT NULL CHECK(identified IN (0,1)))"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS stop_recovery_reconciliations("
            "case_id TEXT PRIMARY KEY, operator TEXT NOT NULL, evidence TEXT NOT NULL, "
            "reconciled_at REAL NOT NULL)"
        )
        old_lockout = connection.execute(
            "SELECT fail_closed FROM stop_recovery_state WHERE id=1"
        ).fetchone()
        if old_lockout and old_lockout[0]:
            connection.execute(
                "INSERT OR IGNORE INTO stop_recovery_cases("
                "case_id, fingerprint, canonical_awb, conversation_id, created, identified) "
                "VALUES('legacy-unidentified-lockout','legacy-unidentified-lockout',NULL,NULL,?,0)",
                (time.time(),),
            )
        self._migration_checkpoint("v4_to_v5", connection)

    @staticmethod
    def _migrate_v5_to_v6(connection: sqlite3.Connection) -> None:
        """Make recovery evidence specific to one durable lockout episode."""
        connection.execute(
            "CREATE TABLE IF NOT EXISTS stop_recovery_episodes(episode_id TEXT PRIMARY KEY, started REAL NOT NULL, "
            "cleared REAL, reason TEXT NOT NULL)"
        )
        for table, column in (
            ("stop_recovery_state", "episode_id"),
            ("stop_recovery_cases", "episode_id"),
            ("stop_recovery_reconciliations", "episode_id"),
            ("stop_recovery_reconciliations", "action"),
            ("stop_recovery_reconciliations", "evidence_ref"),
        ):
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        Database._migration_checkpoint("v5_to_v6_after_schema", connection)
        now = time.time()
        cases = connection.execute("SELECT case_id FROM stop_recovery_cases").fetchall()
        state = connection.execute(
            "SELECT fail_closed,reason FROM stop_recovery_state WHERE id=1"
        ).fetchone()
        if cases or (state and state[0]):
            episode = "legacy-" + uuid.uuid4().hex
            reason = (state[1] if state and state[1] else "legacy_recovery_requires_review")
            connection.execute(
                "INSERT INTO stop_recovery_episodes(episode_id,started,cleared,reason) VALUES(?,?,NULL,?)",
                (episode, now, reason),
            )
            connection.execute("UPDATE stop_recovery_cases SET episode_id=?", (episode,))
            if state and state[0] and not cases:
                unknown_id = "legacy-unidentified-" + uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO stop_recovery_cases(case_id,fingerprint,canonical_awb,conversation_id,created,identified,episode_id) "
                    "VALUES(?,?,?,?,?,0,?)",
                    (unknown_id, unknown_id, None, None, now, episode),
                )
            # Old rows lack episode/action/reference and are intentionally not
            # promoted into evidence for this episode.
            connection.execute(
                "UPDATE stop_recovery_state SET fail_closed=1,reason=?,updated=?,episode_id=? WHERE id=1",
                (reason, now, episode),
            )

    @staticmethod
    def _legacy_timestamp(value, sqlite_type: str) -> str | None:
        """Preserve a v6 timestamp without asserting its original Python type."""
        if value is None:
            return None
        return f"legacy-v6:{sqlite_type}:{value!r}"

    @staticmethod
    def _migrate_v6_to_v7(connection: sqlite3.Connection) -> None:
        """Move recovery timestamps to tagged TEXT; legacy provenance is unknowable."""
        episode_rows = connection.execute(
            "SELECT episode_id,started,cleared,reason,typeof(started),typeof(cleared) "
            "FROM stop_recovery_episodes"
        ).fetchall()
        reconciliation_rows = connection.execute(
            "SELECT case_id,operator,evidence,reconciled_at,episode_id,action,evidence_ref,typeof(reconciled_at) "
            "FROM stop_recovery_reconciliations"
        ).fetchall()
        connection.execute(
            "CREATE TABLE stop_recovery_episodes_v7(episode_id TEXT PRIMARY KEY, started TEXT NOT NULL, "
            "cleared TEXT, reason TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE stop_recovery_reconciliations_v7(case_id TEXT PRIMARY KEY, operator TEXT NOT NULL, "
            "evidence TEXT NOT NULL, reconciled_at TEXT NOT NULL, episode_id TEXT, action TEXT, evidence_ref TEXT)"
        )
        for episode_id, started, cleared, reason, started_type, cleared_type in episode_rows:
            connection.execute(
                "INSERT INTO stop_recovery_episodes_v7 VALUES(?,?,?,?)",
                (episode_id, Database._legacy_timestamp(started, started_type),
                 Database._legacy_timestamp(cleared, cleared_type), reason),
            )
        for case_id, operator, evidence, reconciled_at, episode_id, action, evidence_ref, value_type in reconciliation_rows:
            connection.execute(
                "INSERT INTO stop_recovery_reconciliations_v7 VALUES(?,?,?,?,?,?,?)",
                (case_id, operator, evidence, Database._legacy_timestamp(reconciled_at, value_type),
                 episode_id, action, evidence_ref),
            )
        Database._migration_checkpoint("v6_to_v7_after_copy", connection)
        connection.execute("DROP TABLE stop_recovery_episodes")
        connection.execute("ALTER TABLE stop_recovery_episodes_v7 RENAME TO stop_recovery_episodes")
        connection.execute("DROP TABLE stop_recovery_reconciliations")
        connection.execute(
            "ALTER TABLE stop_recovery_reconciliations_v7 RENAME TO stop_recovery_reconciliations"
        )

    @staticmethod
    def _migrate_v7_to_v8(connection: sqlite3.Connection) -> None:
        """Backfill NFC identities and record newly equivalent original AWBs as collisions."""
        rows = connection.execute("SELECT id,awb,data FROM conv").fetchall()
        for identifier, stored_awb, raw in rows:
            conversation = json.loads(raw)
            original_awb = conversation.get("ndr", {}).get("awb", stored_awb)
            canonical = canonical_awb(original_awb)
            connection.execute("UPDATE conv SET awb_canonical=? WHERE id=?", (canonical, identifier))
        groups: dict[str, list[tuple[str, str, str]]] = {}
        for identifier, stored_awb, raw in rows:
            conversation = json.loads(raw)
            original_awb = conversation.get("ndr", {}).get("awb", stored_awb)
            groups.setdefault(canonical_awb(original_awb), []).append((identifier, original_awb, raw))
        for canonical, records in groups.items():
            originals = {original for _, original, _ in records}
            if len(originals) < 2:
                continue
            peers = [(identifier, raw) for identifier, _, raw in records[1:]]
            _, current_original, current_raw = records[0]
            current = json.loads(current_raw)
            current["ndr"]["awb"] = current_original
            Database._mark_awb_collision_on(connection, canonical, current, peers)
            # Include exact-raw records in the collision table too; the helper
            # writes all rows that share the now-ambiguous canonical identity.
        collision_rows = connection.execute(
            "SELECT case_id,canonical_awb FROM stop_recovery_cases"
        ).fetchall()
        for case_id, prior in collision_rows:
            if prior is None:
                continue
            try:
                canonical = canonical_awb(prior)
            except (TypeError, ValueError):
                continue
            connection.execute(
                "UPDATE stop_recovery_cases SET canonical_awb=? WHERE case_id=?",
                (canonical, case_id),
            )
        for collision_canonical, conversation_id, original_awb, detected_at, status, outcome in connection.execute(
            "SELECT canonical_awb,conversation_id,original_awb,detected_at,previous_status,previous_outcome "
            "FROM awb_identity_collisions"
        ).fetchall():
            try:
                normalized = canonical_awb(original_awb)
            except (TypeError, ValueError):
                continue
            if normalized != collision_canonical:
                connection.execute(
                    "UPDATE awb_identity_collisions SET canonical_awb=? "
                    "WHERE canonical_awb=? AND conversation_id=?",
                    (normalized, collision_canonical, conversation_id),
                )

    @staticmethod
    def _migrate_v8_to_v9(connection: sqlite3.Connection) -> None:
        """Add explicit operator attestations for untrusted v6 recovery history."""
        connection.execute(
            "CREATE TABLE IF NOT EXISTS stop_recovery_legacy_case_reviews("
            "legacy_episode_id TEXT NOT NULL, legacy_case_id TEXT NOT NULL, operator TEXT NOT NULL, "
            "evidence_ref TEXT NOT NULL, reason TEXT NOT NULL, disposition TEXT NOT NULL "
            "CHECK(disposition IN ('historically_cleared','unresolved')), reviewed_at TEXT NOT NULL, "
            "PRIMARY KEY(legacy_episode_id,legacy_case_id))"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS stop_recovery_legacy_episode_reviews("
            "legacy_episode_id TEXT PRIMARY KEY, operator TEXT NOT NULL, evidence_ref TEXT NOT NULL, "
            "reason TEXT NOT NULL, disposition TEXT NOT NULL "
            "CHECK(disposition IN ('historically_cleared','unresolved')), reviewed_at TEXT NOT NULL, "
            "replacement_episode_id TEXT)"
        )

    @staticmethod
    def _validate_schema(connection: sqlite3.Connection) -> None:
        info = connection.execute("PRAGMA table_info(conv)").fetchall()
        columns = {row[1] for row in info}
        if not {"id", "awb", "data"}.issubset(columns):
            raise DatabaseUnavailable("database schema is incompatible")
        if not any(row[1] == "id" and row[5] == 1 for row in info):
            raise DatabaseUnavailable("database schema is incompatible")

    @staticmethod
    def _validate_current_schema(connection: sqlite3.Connection) -> None:
        """Validate all columns used by the current application at readiness."""
        required_columns = {
            "conv": {"id", "awb", "data", "awb_canonical"},
            "tms_operations": {
                "operation_id", "conversation_id", "operation_type", "idempotency_key",
                "status", "reason", "created", "updated",
            },
            "db_health_probe": {"id", "checked_at"},
            "awb_identity_collisions": {
                "canonical_awb", "conversation_id", "original_awb", "detected_at",
                "previous_status", "previous_outcome",
            },
            "stop_recovery_state": {"id", "fail_closed", "reason", "updated", "episode_id"},
            "stop_recovery_cases": {
                "case_id", "fingerprint", "canonical_awb", "conversation_id", "created", "identified", "episode_id",
            },
            "stop_recovery_reconciliations": {
                "case_id", "operator", "evidence", "reconciled_at", "episode_id", "action", "evidence_ref",
            },
            "stop_recovery_episodes": {"episode_id", "started", "cleared", "reason"},
            "stop_recovery_legacy_case_reviews": {
                "legacy_episode_id", "legacy_case_id", "operator", "evidence_ref", "reason", "disposition", "reviewed_at",
            },
            "stop_recovery_legacy_episode_reviews": {
                "legacy_episode_id", "operator", "evidence_ref", "reason", "disposition", "reviewed_at", "replacement_episode_id",
            },
        }
        for table_name, required in required_columns.items():
            actual = {row[1] for row in connection.execute(f"PRAGMA table_info({table_name})")}
            if not required.issubset(actual):
                raise DatabaseUnavailable("database schema is incompatible")
        for table_name, column_name in (
            ("stop_recovery_episodes", "started"),
            ("stop_recovery_episodes", "cleared"),
            ("stop_recovery_reconciliations", "reconciled_at"),
        ):
            info = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
            declared_type = next((row[2].upper() for row in info if row[1] == column_name), "")
            if declared_type != "TEXT":
                raise DatabaseUnavailable("database schema is incompatible")

    def _require_connection(self) -> sqlite3.Connection:
        if self._poisoned:
            raise DatabaseUnavailable("database connection requires reinitialization") from self._poison_cause
        if self._connection is None:
            raise DatabaseUnavailable("database unavailable")
        return self._connection

    @contextmanager
    def transaction(self, operation: str = "write"):
        with self._lock:
            connection = self._require_connection()
            if self._transaction_active:
                raise RuntimeError("nested database transactions are not supported")
            self._transaction_active = True
            transaction_started = False
            try:
                connection.execute("BEGIN IMMEDIATE")
                transaction_started = True
                yield connection
                try:
                    connection.commit()
                except Exception as commit_error:
                    self._poisoned = True
                    self._poison_cause = commit_error
                    try:
                        connection.rollback()
                    except Exception as rollback_error:
                        self._poison_cause = rollback_error
                        log.error(
                            "database operation=%s commit_and_rollback_failed commit=%s rollback=%s",
                            operation,
                            type(commit_error).__name__,
                            type(rollback_error).__name__,
                        )
                        transaction_started = False
                        raise DatabaseUnavailable("database transaction outcome is uncertain") from rollback_error
                    transaction_started = False
                    log.error(
                        "database operation=%s commit_failed error=%s",
                        operation,
                        type(commit_error).__name__,
                    )
                    raise DatabaseUnavailable("database transaction outcome is uncertain") from commit_error
            except Exception as error:
                if transaction_started:
                    try:
                        connection.rollback()
                        transaction_started = False
                    except Exception as rollback_error:
                        self._poisoned = True
                        self._poison_cause = rollback_error
                        log.error(
                            "database operation=%s rollback_failed error=%s",
                            operation,
                            type(rollback_error).__name__,
                        )
                        raise DatabaseUnavailable("database transaction outcome is uncertain") from rollback_error
                if isinstance(error, sqlite3.Error):
                    log.warning(
                        "database operation=%s statement_failed error=%s",
                        operation,
                        type(error).__name__,
                    )
                    raise DatabaseUnavailable("database operation failed") from error
                log.warning("database operation=%s error=%s", operation, type(error).__name__)
                raise
            finally:
                self._transaction_active = False

    def save(self, conversation: dict) -> None:
        try:
            with self.transaction("save_conversation") as connection:
                canonical = canonical_awb(conversation["ndr"]["awb"])
                peers = connection.execute(
                    "SELECT id, data FROM conv WHERE awb_canonical=? AND id<>?",
                    (canonical, conversation["id"]),
                ).fetchall()
                peers = [
                    (identifier, raw) for identifier, raw in peers
                    if json.loads(raw).get("ndr", {}).get("awb") != conversation["ndr"]["awb"]
                ]
                if peers:
                    self._mark_awb_collision_on(connection, canonical, conversation, peers)
                self._save_on(connection, conversation)
        except Exception as error:
            if not isinstance(error, DatabaseUnavailable):
                raise
            log.warning("database operation=save_conversation error=%s", type(error).__name__)
            raise

    @staticmethod
    def _mark_awb_collision_on(
        connection: sqlite3.Connection,
        canonical: str,
        current: dict,
        peers: list[tuple[str, str]],
    ) -> None:
        detected_at = time.time()
        records = [(current["id"], current)]
        records.extend((identifier, json.loads(raw)) for identifier, raw in peers)
        for identifier, conversation in records:
            original_awb = conversation["ndr"]["awb"]
            previous_status = conversation.get("status")
            previous_outcome = conversation.get("outcome")
            connection.execute(
                "INSERT OR IGNORE INTO awb_identity_collisions("
                "canonical_awb, conversation_id, original_awb, detected_at, previous_status, previous_outcome) "
                "VALUES(?,?,?,?,?,?)",
                (canonical, identifier, original_awb, detected_at, previous_status, previous_outcome),
            )
            if previous_status != "opted_out":
                conversation["status"] = "human"
                conversation["human_reason"] = "awb_identity_collision"
                conversation["outcome"] = None
                timeline = conversation.setdefault("timeline", [])
                if not any(e.get("who") == "correction" and e.get("reason") == "awb_identity_collision" for e in timeline):
                    timeline.append({
                        "at": detected_at,
                        "who": "correction",
                        "reason": "awb_identity_collision",
                        "text": "Correction: We cannot safely identify this shipment record. Your case is under human review.",
                    })
                connection.execute(
                    "UPDATE conv SET data=? WHERE id=?",
                    (json.dumps(conversation), identifier),
                )

    def awb_is_ambiguous(self, awb: str) -> bool:
        canonical = canonical_awb(awb)
        with self._lock:
            connection = self._require_connection()
            return connection.execute(
                "SELECT 1 FROM awb_identity_collisions WHERE canonical_awb=? LIMIT 1",
                (canonical,),
            ).fetchone() is not None

    @staticmethod
    def _save_on(connection: sqlite3.Connection, conversation: dict, payload: str | None = None) -> None:
        payload = payload if payload is not None else json.dumps(conversation)
        connection.execute(
            "INSERT OR REPLACE INTO conv(id, awb, data, awb_canonical) VALUES(?,?,?,?)",
            (conversation["id"], conversation["ndr"]["awb"], payload,
             canonical_awb(conversation["ndr"]["awb"])),
        )

    def begin_operation(self, conversation: dict, action: str, idempotency_key: str) -> dict:
        """Atomically persist customer state and a PII-minimal TMS intent."""
        payload = json.dumps(conversation)
        now = time.time()
        with self.transaction("begin_tms_operation") as connection:
            self._save_on(connection, conversation, payload)
            row = connection.execute(
                "SELECT operation_id, conversation_id, operation_type, idempotency_key, "
                "status, reason, created, updated FROM tms_operations WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row:
                keys = ("operation_id", "conversation_id", "operation_type", "idempotency_key", "status", "reason", "created", "updated")
                existing = dict(zip(keys, row))
                if existing["conversation_id"] != conversation["id"]:
                    raise DatabaseUnavailable("TMS operation belongs to another conversation")
                return existing
            operation = {
                "operation_id": uuid.uuid4().hex,
                "conversation_id": conversation["id"],
                "operation_type": action,
                "idempotency_key": idempotency_key,
                "status": "intent",
                "reason": None,
                "created": now,
                "updated": now,
            }
            connection.execute(
                "INSERT INTO tms_operations(operation_id, conversation_id, operation_type, "
                "idempotency_key, status, reason, created, updated) VALUES(?,?,?,?,?,?,?,?)",
                tuple(operation[key] for key in (
                    "operation_id", "conversation_id", "operation_type", "idempotency_key",
                    "status", "reason", "created", "updated",
                )),
            )
            operation["created_new"] = True
            return operation

    def operation_by_key(self, idempotency_key: str) -> dict | None:
        with self._lock:
            connection = self._require_connection()
            try:
                row = connection.execute(
                    "SELECT operation_id, conversation_id, operation_type, idempotency_key, "
                    "status, reason, created, updated FROM tms_operations WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if row is None:
                    return None
                keys = ("operation_id", "conversation_id", "operation_type", "idempotency_key", "status", "reason", "created", "updated")
                return dict(zip(keys, row))
            except Exception as error:
                log.warning("database operation=load_tms_operation error=%s", type(error).__name__)
                raise

    def uncertain_operations(self) -> list[dict]:
        with self._lock:
            connection = self._require_connection()
            try:
                rows = connection.execute(
                    "SELECT operation_id, conversation_id, operation_type, idempotency_key, "
                    "status, reason, created, updated FROM tms_operations WHERE status='uncertain'"
                ).fetchall()
                keys = ("operation_id", "conversation_id", "operation_type", "idempotency_key", "status", "reason", "created", "updated")
                return [dict(zip(keys, row)) for row in rows]
            except Exception as error:
                log.warning("database operation=list_tms_operations error=%s", type(error).__name__)
                raise

    def finish_operation(self, operation_id: str, status: str, reason: str | None, conversation: dict) -> str:
        allowed = {"uncertain", "verified", "unverified", "failed"}
        if status not in allowed:
            raise ValueError("invalid TMS operation status")
        payload = json.dumps(conversation)
        with self.transaction("finish_tms_operation") as connection:
            row = connection.execute(
                "SELECT status FROM tms_operations WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if row is None:
                raise DatabaseUnavailable("TMS operation intent is unavailable")
            current = row[0]
            if current in ("intent", "uncertain"):
                connection.execute(
                    "UPDATE tms_operations SET status=?, reason=?, updated=? WHERE operation_id=?",
                    (status, reason, time.time(), operation_id),
                )
                current = status
            self._save_on(connection, conversation, payload)
            return current

    def load(self, identifier: str) -> dict | None:
        with self._lock:
            try:
                connection = self._require_connection()
                row = connection.execute(
                    "SELECT data FROM conv WHERE id=?", (identifier,)
                ).fetchone()
                return json.loads(row[0]) if row else None
            except Exception as error:
                log.warning("database operation=load_conversation error=%s", type(error).__name__)
                raise

    def everything(self) -> list[dict]:
        with self._lock:
            try:
                connection = self._require_connection()
                return [
                    json.loads(row[0])
                    for row in connection.execute("SELECT data FROM conv")
                ]
            except Exception as error:
                log.warning("database operation=list_conversations error=%s", type(error).__name__)
                raise

    def is_awb_opted_out(self, awb: str) -> bool:
        with self._lock:
            try:
                connection = self._require_connection()
                rows = connection.execute(
                    "SELECT data FROM conv WHERE awb_canonical=?", (canonical_awb(awb),)
                ).fetchall()
                return any(json.loads(row[0]).get("status") == "opted_out" for row in rows)
            except Exception as error:
                log.warning("database operation=check_opt_out error=%s", type(error).__name__)
                raise

    def mark_stop_recovery_required(self, reason: str = "stop_storage_and_marker_unavailable", *, conversation_id: str | None = None, awb: str | None = None) -> None:
        with self.transaction("stop_recovery_lockout") as connection:
            state = connection.execute(
                "SELECT fail_closed,episode_id FROM stop_recovery_state WHERE id=1"
            ).fetchone()
            episode_id = state[1] if state and state[0] and state[1] else None
            if not episode_id:
                episode_id = uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO stop_recovery_episodes(episode_id,started,cleared,reason) VALUES(?,?,NULL,?)",
                    (episode_id, self._encode_recovery_timestamp(), reason),
                )
            connection.execute(
                "INSERT INTO stop_recovery_state(id, fail_closed, reason, updated, episode_id) VALUES(1,1,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET fail_closed=1, reason=excluded.reason, updated=excluded.updated, episode_id=excluded.episode_id",
                (reason, time.time(), episode_id),
            )
            canonical = None
            if isinstance(awb, str):
                try:
                    candidate = canonical_awb(awb)
                    canonical = candidate
                except (TypeError, ValueError):
                    pass
            if self._valid_recovery_identifiers(conversation_id, canonical):
                fingerprint = hashlib.sha256(f"{episode_id}\0{conversation_id}\0{canonical}".encode()).hexdigest()
                connection.execute(
                    "INSERT OR IGNORE INTO stop_recovery_cases(case_id,fingerprint,canonical_awb,conversation_id,created,identified,episode_id) VALUES(?,?,?,?,?,1,?)",
                    (uuid.uuid4().hex, fingerprint, canonical, conversation_id, time.time(), episode_id),
                )
            else:
                raw_conversation = conversation_id if isinstance(conversation_id, str) else None
                stored_awb = canonical if canonical is not None else (awb if isinstance(awb, str) else None)
                fingerprint = hashlib.sha256(
                    f"{episode_id}\0unidentified\0{raw_conversation!r}\0{stored_awb!r}".encode()
                ).hexdigest()
                connection.execute(
                    "INSERT OR IGNORE INTO stop_recovery_cases(case_id,fingerprint,canonical_awb,conversation_id,created,identified,episode_id) VALUES(?,?,?,?,?,0,?)",
                    (uuid.uuid4().hex, fingerprint, stored_awb, raw_conversation, time.time(), episode_id),
                )

    def stop_recovery_required(self) -> bool:
        with self._lock:
            connection = self._require_connection()
            row = connection.execute(
                "SELECT fail_closed FROM stop_recovery_state WHERE id=1"
            ).fetchone()
            unresolved = self._has_unresolved_stop_recovery(connection)
            return bool((row and row[0]) or unresolved)

    @staticmethod
    def _valid_recovery_identifiers(conversation_id, canonical_awb_value) -> bool:
        """Validate both durable case identifiers with the same strict rule."""
        if (not is_valid_identifier_text(conversation_id)
                or not is_valid_identifier_text(canonical_awb_value)):
            return False
        try:
            return canonical_awb(canonical_awb_value) == canonical_awb_value
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _encode_recovery_timestamp(value: float | int | None = None) -> str:
        """Encode an application timestamp without SQLite numeric coercion."""
        value = time.time() if value is None else value
        if type(value) not in (int, float):
            raise ValueError("recovery timestamp must be a number")
        try:
            numeric = float(value)
        except (OverflowError, TypeError, ValueError):
            raise ValueError("recovery timestamp is invalid") from None
        if not math.isfinite(numeric) or not 0 < numeric <= 1.0e12:
            raise ValueError("recovery timestamp is invalid")
        return "unix-seconds-v1:" + repr(numeric)

    @staticmethod
    def _valid_recovery_timestamp(value) -> bool:
        """Accept only canonical tagged finite positive Unix seconds."""
        if not isinstance(value, str) or not value.startswith("unix-seconds-v1:"):
            return False
        try:
            encoded = value[len("unix-seconds-v1:"):]
            numeric = float(encoded)
            return (math.isfinite(numeric) and 0 < numeric <= 1.0e12
                    and repr(numeric) == encoded)
        except (OverflowError, TypeError, ValueError):
            return False

    @staticmethod
    def _valid_legacy_review(disposition, operator, evidence_ref, reason, reviewed_at) -> bool:
        return (
            disposition in {"historically_cleared", "unresolved"}
            and all(isinstance(value, str) and value.strip()
                    for value in (operator, evidence_ref, reason))
            and Database._valid_recovery_timestamp(reviewed_at)
        )

    @staticmethod
    def _has_unresolved_stop_recovery(connection: sqlite3.Connection) -> bool:
        state = connection.execute(
            "SELECT fail_closed,episode_id FROM stop_recovery_state WHERE id=1"
        ).fetchone()
        episodes = connection.execute(
            "SELECT episode_id,started,cleared FROM stop_recovery_episodes"
        ).fetchall()
        episode_by_id = {}
        legacy_dispositions = {}
        for episode_id, started, cleared in episodes:
            if not is_valid_identifier_text(episode_id):
                return True
            timestamps_valid = (Database._valid_recovery_timestamp(started)
                                and (cleared is None or Database._valid_recovery_timestamp(cleared)))
            if timestamps_valid:
                episode_by_id[episode_id] = cleared
                if cleared is None:
                    return True
                continue
            if not isinstance(started, str) or not started.startswith("legacy-v6:"):
                return True
            review = connection.execute(
                "SELECT operator,evidence_ref,reason,disposition,reviewed_at,replacement_episode_id "
                "FROM stop_recovery_legacy_episode_reviews WHERE legacy_episode_id=?", (episode_id,)
            ).fetchone()
            if (not review or not Database._valid_legacy_review(
                    review[3], review[0], review[1], review[2], review[4])):
                return True
            disposition = review[3]
            cases_for_episode = connection.execute(
                "SELECT case_id FROM stop_recovery_cases WHERE episode_id=?", (episode_id,)
            ).fetchall()
            reviewed_cases = connection.execute(
                "SELECT legacy_case_id,operator,evidence_ref,reason,disposition,reviewed_at "
                "FROM stop_recovery_legacy_case_reviews WHERE legacy_episode_id=?", (episode_id,)
            ).fetchall()
            if len(cases_for_episode) != len(reviewed_cases):
                return True
            reviews_by_case = {row[0]: row[1:] for row in reviewed_cases}
            for (legacy_case_id,) in cases_for_episode:
                case_review = reviews_by_case.get(legacy_case_id)
                if (not case_review or case_review[3] != disposition
                        or not Database._valid_legacy_review(
                            case_review[3], case_review[0], case_review[1], case_review[2], case_review[4])):
                    return True
            replacement_id = review[5]
            if disposition == "historically_cleared":
                if replacement_id is not None:
                    return True
            else:
                if not is_valid_identifier_text(replacement_id):
                    return True
                replacement = connection.execute(
                    "SELECT started,cleared,reason FROM stop_recovery_episodes WHERE episode_id=?",
                    (replacement_id,),
                ).fetchone()
                if (not replacement
                        or not Database._valid_recovery_timestamp(replacement[0])
                        or replacement[1] is not None
                        or replacement[2] != f"legacy-review:{episode_id}"):
                    return True
            episode_by_id[episode_id] = f"legacy-reviewed:{disposition}"
            legacy_dispositions[episode_id] = disposition

        active_ids = {episode_id for episode_id, cleared in episode_by_id.items() if cleared is None}
        if state and ((state[0] and state[1] not in active_ids)
                      or (not state[0] and state[1] is not None)):
            return True

        cases = connection.execute(
            "SELECT c.case_id,c.identified,c.canonical_awb,c.conversation_id,c.episode_id,"
            "r.case_id,r.operator,r.evidence,r.reconciled_at,r.episode_id,r.action,r.evidence_ref "
            "FROM stop_recovery_cases c LEFT JOIN stop_recovery_reconciliations r USING(case_id)"
        ).fetchall()
        case_episode_ids = set()
        allowed_actions = {"suppression_recorded", "suppression_verified", "case_reconstructed"}
        for (case_id, identified, awb, conversation_id, episode_id, reconciliation_case,
             operator, evidence, reconciled_at, reconciliation_episode, action, evidence_ref) in cases:
            if (identified != 1
                    or not Database._valid_recovery_identifiers(conversation_id, awb)
                    or episode_id not in episode_by_id
                    or not is_valid_identifier_text(case_id)):
                return True
            if episode_id in legacy_dispositions:
                case_review = connection.execute(
                    "SELECT operator,evidence_ref,reason,disposition,reviewed_at "
                    "FROM stop_recovery_legacy_case_reviews WHERE legacy_episode_id=? AND legacy_case_id=?",
                    (episode_id, case_id),
                ).fetchone()
                if (not case_review or case_review[3] != legacy_dispositions[episode_id]
                        or not Database._valid_legacy_review(
                            case_review[3], case_review[0], case_review[1], case_review[2], case_review[4])):
                    return True
            elif (not reconciliation_case
                    or reconciliation_episode != episode_id
                    or action not in allowed_actions
                    or not all(isinstance(value, str) and value.strip()
                               for value in (operator, evidence, evidence_ref))
                    or not Database._valid_recovery_timestamp(reconciled_at)):
                return True
            case_episode_ids.add(episode_id)
        reviewed_empty_episodes = {
            episode_id for episode_id, disposition in legacy_dispositions.items()
            if disposition == "historically_cleared"
            and not connection.execute(
                "SELECT 1 FROM stop_recovery_cases WHERE episode_id=? LIMIT 1", (episode_id,)
            ).fetchone()
        }
        if set(episode_by_id) != (case_episode_ids | reviewed_empty_episodes):
            return True

        # A reconciliation without its case, or an episode mismatch, indicates
        # damaged recovery evidence and keeps readiness closed.
        reconciliations = connection.execute(
            "SELECT r.case_id,r.episode_id,c.episode_id FROM stop_recovery_reconciliations r "
            "LEFT JOIN stop_recovery_cases c USING(case_id)"
        ).fetchall()
        for case_id, reconciliation_episode, case_episode in reconciliations:
            if not case_id or not reconciliation_episode or reconciliation_episode != case_episode:
                return True
        return False

    def _authorize_reconciliation_operator(self, operator_id: str, operator_token: str) -> None:
        configured_id = os.getenv("STOP_RECOVERY_OPERATOR_ID", "")
        configured_token = os.getenv("STOP_RECOVERY_OPERATOR_TOKEN", "")
        if (len(configured_token) < 32 or not configured_id or not isinstance(operator_id, str)
                or not isinstance(operator_token, str)
                or not hmac.compare_digest(operator_id, configured_id)
                or not hmac.compare_digest(operator_token, configured_token)):
            raise DatabaseUnavailable("STOP recovery operator authorization unavailable")

    def reconcile_stop_recovery_case(self, case_id: str, operator_id: str, operator_token: str, action: str, evidence_ref: str) -> None:
        self._authorize_reconciliation_operator(operator_id, operator_token)
        allowed_actions = {"suppression_recorded", "suppression_verified", "case_reconstructed"}
        if (not is_valid_identifier_text(case_id) or action not in allowed_actions
                or not isinstance(evidence_ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{1,127}", evidence_ref)):
            raise ValueError("valid case, reconciliation action, and evidence reference are required")
        with self.transaction("stop_recovery_reconciled") as connection:
            case = connection.execute(
                "SELECT identified,canonical_awb,conversation_id,episode_id FROM stop_recovery_cases WHERE case_id=?", (case_id,)
            ).fetchone()
            current = connection.execute(
                "SELECT fail_closed,episode_id FROM stop_recovery_state WHERE id=1"
            ).fetchone()
            episode = connection.execute(
                "SELECT started,cleared FROM stop_recovery_episodes WHERE episode_id=?",
                (current[1] if current else None,),
            ).fetchone()
            if (not case or case[0] != 1
                    or not self._valid_recovery_identifiers(case[2], case[1])
                    or not current or not current[0] or case[3] != current[1]
                    or not episode or not self._valid_recovery_timestamp(episode[0])
                    or episode[1] is not None):
                raise DatabaseUnavailable("STOP recovery case is unidentified")
            connection.execute(
                "INSERT INTO stop_recovery_reconciliations(case_id,operator,evidence,reconciled_at,episode_id,action,evidence_ref) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(case_id) DO UPDATE SET operator=excluded.operator,evidence=excluded.evidence,reconciled_at=excluded.reconciled_at,episode_id=excluded.episode_id,action=excluded.action,evidence_ref=excluded.evidence_ref",
                (case_id, operator_id, evidence_ref, self._encode_recovery_timestamp(), current[1], action, evidence_ref),
            )

    def clear_stop_recovery_after_reconciliation(self, operator_id: str, operator_token: str, evidence_ref: str) -> None:
        """Clear only after durable evidence covers every identified affected case."""
        self._authorize_reconciliation_operator(operator_id, operator_token)
        if not isinstance(evidence_ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{1,127}", evidence_ref):
            raise ValueError("a valid recovery clearance evidence reference is required")
        with self.transaction("stop_recovery_cleared") as connection:
            locked = connection.execute(
                "SELECT fail_closed,episode_id FROM stop_recovery_state WHERE id=1"
            ).fetchone()
            if not locked or not locked[0] or not locked[1]:
                raise DatabaseUnavailable("STOP recovery lockout is not in an active episode")
            episode = connection.execute(
                "SELECT started,cleared FROM stop_recovery_episodes WHERE episode_id=?",
                (locked[1],),
            ).fetchone()
            cases = connection.execute(
                "SELECT c.identified,c.canonical_awb,c.conversation_id,c.episode_id,"
                "r.case_id,r.operator,r.evidence,r.reconciled_at,r.episode_id,r.action,r.evidence_ref "
                "FROM stop_recovery_cases c LEFT JOIN stop_recovery_reconciliations r USING(case_id) "
                "WHERE c.episode_id=?", (locked[1],)
            ).fetchall()
            if (not episode or not self._valid_recovery_timestamp(episode[0])
                    or episode[1] is not None or not cases):
                raise DatabaseUnavailable("STOP recovery reconciliation is incomplete")
            for case in cases:
                identified, awb, conversation_id, episode_id = case[:4]
                evidence = case[5:7] + case[10:11]
                if (identified != 1 or episode_id != locked[1]
                        or not is_valid_identifier_text(case[4])
                        or not self._valid_recovery_identifiers(conversation_id, awb)
                        or case[4] is None or case[8] != episode_id
                        or case[9] not in {"suppression_recorded", "suppression_verified", "case_reconstructed"}
                        or not all(isinstance(value, str) and value.strip() for value in evidence)
                        or not self._valid_recovery_timestamp(case[7])):
                    raise DatabaseUnavailable("STOP recovery reconciliation is incomplete")
            connection.execute(
                "UPDATE stop_recovery_episodes SET cleared=? WHERE episode_id=? AND cleared IS NULL",
                (self._encode_recovery_timestamp(), locked[1]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise DatabaseUnavailable("STOP recovery episode changed during clearance")
            connection.execute(
                "UPDATE stop_recovery_state SET fail_closed=0, reason=NULL, updated=?, episode_id=NULL WHERE id=1",
                (time.time(),),
            )

    @staticmethod
    def _valid_operator_evidence(evidence_ref, reason) -> bool:
        return (
            isinstance(evidence_ref, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{1,127}", evidence_ref) is not None
            and isinstance(reason, str)
            and bool(reason.strip())
            and len(reason) <= 2000
        )

    def review_legacy_recovery_case(
        self, legacy_episode_id: str, legacy_case_id: str, operator_id: str,
        operator_token: str, evidence_ref: str, reason: str, disposition: str,
    ) -> None:
        """Persist one authenticated case review without changing legacy evidence."""
        self._authorize_reconciliation_operator(operator_id, operator_token)
        if (not is_valid_identifier_text(legacy_episode_id)
                or not is_valid_identifier_text(legacy_case_id)
                or not self._valid_operator_evidence(evidence_ref, reason)
                or disposition not in {"historically_cleared", "unresolved"}):
            raise ValueError("valid legacy identifiers, evidence, reason, and disposition are required")
        with self.transaction("legacy_recovery_case_review") as connection:
            episode = connection.execute(
                "SELECT started FROM stop_recovery_episodes WHERE episode_id=?", (legacy_episode_id,)
            ).fetchone()
            case = connection.execute(
                "SELECT 1 FROM stop_recovery_cases WHERE case_id=? AND episode_id=?",
                (legacy_case_id, legacy_episode_id),
            ).fetchone()
            if not episode or not isinstance(episode[0], str) or not episode[0].startswith("legacy-v6:") or not case:
                raise DatabaseUnavailable("legacy recovery case is unavailable for review")
            prior = connection.execute(
                "SELECT operator,evidence_ref,reason,disposition FROM stop_recovery_legacy_case_reviews "
                "WHERE legacy_episode_id=? AND legacy_case_id=?",
                (legacy_episode_id, legacy_case_id),
            ).fetchone()
            supplied = (operator_id, evidence_ref.strip(), reason.strip(), disposition)
            if prior:
                if tuple(prior) != supplied:
                    raise DatabaseUnavailable("legacy case already has different review evidence")
                return
            connection.execute(
                "INSERT INTO stop_recovery_legacy_case_reviews(legacy_episode_id,legacy_case_id,operator,evidence_ref,reason,disposition,reviewed_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (legacy_episode_id, legacy_case_id, *supplied, self._encode_recovery_timestamp()),
            )

    def finalize_legacy_recovery_episode(
        self, legacy_episode_id: str, operator_id: str, operator_token: str,
        evidence_ref: str, reason: str, disposition: str,
    ) -> str | None:
        """Attest episode disposition; unresolved history gets a linked fresh episode."""
        self._authorize_reconciliation_operator(operator_id, operator_token)
        if (not is_valid_identifier_text(legacy_episode_id)
                or not self._valid_operator_evidence(evidence_ref, reason)
                or disposition not in {"historically_cleared", "unresolved"}):
            raise ValueError("valid legacy episode, evidence, reason, and disposition are required")
        with self.transaction("legacy_recovery_episode_finalize") as connection:
            episode = connection.execute(
                "SELECT started FROM stop_recovery_episodes WHERE episode_id=?", (legacy_episode_id,)
            ).fetchone()
            if not episode or not isinstance(episode[0], str) or not episode[0].startswith("legacy-v6:"):
                raise DatabaseUnavailable("legacy recovery episode is unavailable for review")
            prior = connection.execute(
                "SELECT operator,evidence_ref,reason,disposition,replacement_episode_id "
                "FROM stop_recovery_legacy_episode_reviews WHERE legacy_episode_id=?", (legacy_episode_id,)
            ).fetchone()
            expected_head = (operator_id, evidence_ref.strip(), reason.strip(), disposition)
            if prior:
                if tuple(prior[:4]) != expected_head:
                    raise DatabaseUnavailable("legacy episode already has different review evidence")
                return prior[4]
            cases = connection.execute(
                "SELECT case_id,fingerprint,canonical_awb,conversation_id,created,identified "
                "FROM stop_recovery_cases WHERE episode_id=?", (legacy_episode_id,)
            ).fetchall()
            reviews = connection.execute(
                "SELECT legacy_case_id,operator,evidence_ref,reason,disposition,reviewed_at "
                "FROM stop_recovery_legacy_case_reviews WHERE legacy_episode_id=?", (legacy_episode_id,)
            ).fetchall()
            review_by_case = {row[0]: row[1:] for row in reviews}
            if len(reviews) != len(cases):
                raise DatabaseUnavailable("legacy episode has cases without review evidence")
            for case_id, *_ in cases:
                review = review_by_case.get(case_id)
                if (not review or review[3] != disposition
                        or not self._valid_legacy_review(
                            review[3], review[0], review[1], review[2], review[4])):
                    raise DatabaseUnavailable("legacy episode has incomplete or mismatched case reviews")

            replacement_id = None
            state = connection.execute(
                "SELECT fail_closed,episode_id FROM stop_recovery_state WHERE id=1"
            ).fetchone()
            if disposition == "unresolved":
                if state and state[0] and state[1] not in (None, legacy_episode_id):
                    raise DatabaseUnavailable("another STOP recovery episode is active")
                replacement_id = uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO stop_recovery_episodes(episode_id,started,cleared,reason) VALUES(?,?,NULL,?)",
                    (replacement_id, self._encode_recovery_timestamp(), f"legacy-review:{legacy_episode_id}"),
                )
                if cases:
                    for old_case_id, _fingerprint, awb, conversation_id, created, identified in cases:
                        valid = (identified == 1 and self._valid_recovery_identifiers(conversation_id, awb))
                        new_case_id = uuid.uuid4().hex
                        fingerprint = hashlib.sha256(
                            f"{replacement_id}\0{old_case_id}\0legacy-review".encode()
                        ).hexdigest()
                        connection.execute(
                            "INSERT INTO stop_recovery_cases(case_id,fingerprint,canonical_awb,conversation_id,created,identified,episode_id) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (new_case_id, fingerprint, awb, conversation_id, time.time(), int(valid), replacement_id),
                        )
                else:
                    unknown_id = uuid.uuid4().hex
                    connection.execute(
                        "INSERT INTO stop_recovery_cases(case_id,fingerprint,canonical_awb,conversation_id,created,identified,episode_id) "
                        "VALUES(?,?,NULL,NULL,?,0,?)",
                        (unknown_id, "legacy-review-unknown-" + replacement_id, time.time(), replacement_id),
                    )
                connection.execute(
                    "INSERT INTO stop_recovery_state(id,fail_closed,reason,updated,episode_id) VALUES(1,1,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET fail_closed=1,reason=excluded.reason,updated=excluded.updated,episode_id=excluded.episode_id",
                    ("legacy_recovery_requires_current_episode_review", time.time(), replacement_id),
                )
            elif state and state[0] and state[1] == legacy_episode_id:
                connection.execute(
                    "UPDATE stop_recovery_state SET fail_closed=0,reason=NULL,updated=?,episode_id=NULL WHERE id=1",
                    (time.time(),),
                )

            connection.execute(
                "INSERT INTO stop_recovery_legacy_episode_reviews(legacy_episode_id,operator,evidence_ref,reason,disposition,reviewed_at,replacement_episode_id) "
                "VALUES(?,?,?,?,?,?,?)",
                (legacy_episode_id, operator_id, evidence_ref.strip(), reason.strip(), disposition,
                 self._encode_recovery_timestamp(), replacement_id),
            )
            return replacement_id

    def stop_recovery_cases(self) -> list[dict]:
        with self._lock:
            connection = self._require_connection()
            rows = connection.execute(
                "SELECT c.case_id,c.canonical_awb,c.conversation_id,c.identified,r.operator,r.evidence,r.reconciled_at,c.episode_id,r.action,r.evidence_ref "
                "FROM stop_recovery_cases c LEFT JOIN stop_recovery_reconciliations r USING(case_id)"
            ).fetchall()
            keys = ("case_id", "canonical_awb", "conversation_id", "identified", "operator", "evidence", "reconciled_at", "episode_id", "action", "evidence_ref")
            return [dict(zip(keys, row)) for row in rows]

    def check(self) -> bool:
        if not self._lock.acquire(timeout=1.0):
            log.warning("database operation=readiness_probe error=lock_timeout")
            return False
        try:
            connection = self._require_connection()
            previous_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
            connection.execute("PRAGMA busy_timeout=1000")
            try:
                healthy = connection.execute("SELECT 1").fetchone() == (1,)
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                self._validate_current_schema(connection)
                if not healthy or version != SCHEMA_VERSION:
                    return False
                with self.transaction("readiness_probe") as probe_connection:
                    self._write_health_probe(probe_connection)
                return True
            finally:
                if not self._poisoned and self._connection is connection:
                    connection.execute(f"PRAGMA busy_timeout={int(previous_timeout)}")
        except Exception as error:
            log.warning("database operation=readiness_probe error=%s", type(error).__name__)
            return False
        finally:
            self._lock.release()

    @staticmethod
    def _write_health_probe(connection: sqlite3.Connection) -> None:
        connection.execute(
            "INSERT INTO db_health_probe(id, checked_at) VALUES(1, ?) "
            "ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at",
            (time.time(),),
        )

    def close(self) -> None:
        with self._lock:
            if self._transaction_active:
                raise RuntimeError("cannot close database during an active transaction")
            connection, self._connection = self._connection, None
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error as error:
                    log.warning("database operation=close error=%s", type(error).__name__)

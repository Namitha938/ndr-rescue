import asyncio
import time

import httpx
import pytest

from app import main
from app.database import Database
from app.suppression import StopSuppressionStore, SuppressionUnavailable
from app.tms import VerificationStatus, WriteResult


def conversation(identifier="C-PHASE-4B1", awb="AWB-PHASE-4B1"):
    now = time.time()
    return {
        "id": identifier,
        "ndr": {
            "ndr_id": f"NDR-{identifier}",
            "awb": awb,
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {"preferred_language": "en"},
            "address": {"city": "Synthetic City"},
        },
        "lang": "en",
        "status": "open",
        "outcome": None,
        "pending": {"action": "payment-mode", "body": {"mode": "prepaid"}},
        "created": now,
        "last": now,
        "reminded": False,
        "timeline": [],
    }


def test_suppression_record_and_conversation_mapping_survive_restart(tmp_path):
    path = str(tmp_path / "dedicated-stop-store.sqlite3")
    first = StopSuppressionStore(path)
    first.initialize()
    first.register_conversation("C-RESTART", "AWB-RESTART")
    first.close()

    second = StopSuppressionStore(path)
    second.initialize()
    assert second.record_conversation_stop("C-RESTART") == "AWB-RESTART"
    second.close()

    after_restart = StopSuppressionStore(path)
    after_restart.initialize()
    assert after_restart.contains("AWB-RESTART") is True
    assert after_restart.conversation_is_suppressed("C-RESTART") is True
    after_restart.close()


def test_suppression_capacity_sets_persistent_global_fail_closed_marker(tmp_path):
    path = str(tmp_path / "bounded-stop-store.sqlite3")
    store = StopSuppressionStore(path, max_records=1)
    store.initialize()
    store.record("AWB-ONE")
    with pytest.raises(SuppressionUnavailable):
        store.record("AWB-TWO")
    store.close()

    reopened = StopSuppressionStore(path, max_records=1)
    with pytest.raises(SuppressionUnavailable):
        reopened.initialize()
    reopened.close()


@pytest.mark.parametrize("alias_kind", ["same_path", "symlink", "hardlink"])
def test_ensure_separate_rejects_filesystem_aliases(tmp_path, alias_kind):
    primary = tmp_path / "primary.sqlite3"
    primary.write_bytes(b"isolated-test-db")
    if alias_kind == "same_path":
        other = primary
    elif alias_kind == "symlink":
        other = tmp_path / "stop-link.sqlite3"
        try:
            other.symlink_to(primary)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation is not supported on this platform")
    else:
        other = tmp_path / "stop-hardlink.sqlite3"
        try:
            import os
            os.link(primary, other)
        except (OSError, NotImplementedError):
            pytest.skip("hard links are not supported on this platform")
    store = StopSuppressionStore(str(other))
    with pytest.raises(SuppressionUnavailable):
        store.ensure_separate(str(primary))


def test_ensure_separate_allows_distinct_missing_paths(tmp_path):
    store = StopSuppressionStore(str(tmp_path / "stop.sqlite3"))
    store.ensure_separate(str(tmp_path / "primary.sqlite3"))


def test_store_and_marker_failure_persist_primary_recovery_lockout(tmp_path, monkeypatch):
    primary_path = str(tmp_path / "primary.sqlite3")
    primary = Database(primary_path)
    primary.initialize()
    c = conversation("C-LOCKOUT", "AWB-LOCKOUT")
    primary.save(c)
    unavailable_store = StopSuppressionStore(str(tmp_path / "absent" / "stop.sqlite3"))
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "suppression", unavailable_store)

    with pytest.raises(SuppressionUnavailable):
        asyncio.run(main.customer(c["id"], "STOP"))
    assert primary.stop_recovery_required() is True
    primary.close()

    restarted = Database(primary_path)
    restarted.initialize()
    monkeypatch.setattr(main, "db", restarted)
    recovered_store = StopSuppressionStore(str(tmp_path / "recovered-stop.sqlite3"))
    recovered_store.initialize()
    recovered_store.register_conversation(c["id"], c["ndr"]["awb"])
    recovered_store.record(c["ndr"]["awb"])
    monkeypatch.setattr(main, "suppression", recovered_store)
    with pytest.raises(SuppressionUnavailable):
        asyncio.run(main.customer(c["id"], "please help"))

    cases = restarted.stop_recovery_cases()
    assert len(cases) == 1 and cases[0]["identified"] == 1
    with pytest.raises(Exception, match="reconciliation is incomplete"):
        restarted.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-100")
    restarted.reconcile_stop_recovery_case(
        cases[0]["case_id"], "operator-test", "x" * 40,
        "suppression_verified", "ticket-101"
    )
    restarted.clear_stop_recovery_after_reconciliation("operator-test", "x" * 40, "ticket-102")
    assert asyncio.run(main.customer(c["id"], "please help")) == []
    recovered_store.close()
    restarted.close()


def test_startup_backfills_legacy_primary_opt_outs(tmp_path, monkeypatch):
    primary_path = str(tmp_path / "legacy-primary.sqlite3")
    primary = Database(primary_path)
    primary.initialize()
    legacy = conversation("C-LEGACY-STOP", "AWB-LEGACY-STOP")
    legacy.update(status="opted_out", tms_opt_out_sync="failed")
    primary.save(legacy)
    primary.save(conversation("C-RECOVERED-STOP", "AWB-RECOVERED-STOP"))
    primary.close()

    store = StopSuppressionStore(str(tmp_path / "legacy-stop-sidecar.sqlite3"))
    store.initialize()
    assert store.record_conversation_stop("C-RECOVERED-STOP") is None
    store.close()
    store = StopSuppressionStore(str(tmp_path / "legacy-stop-sidecar.sqlite3"))
    monkeypatch.setattr(main, "db", Database(primary_path))
    monkeypatch.setattr(main, "suppression", store)

    async def startup():
        async with main.life(main.app):
            assert store.contains("AWB-LEGACY-STOP") is True
            assert store.conversation_is_suppressed("C-LEGACY-STOP") is True
            assert store.contains("AWB-RECOVERED-STOP") is True

    asyncio.run(startup())


def test_stop_is_durable_before_primary_database_failure_and_blocks_after_restart(
    tmp_path, monkeypatch, isolated_stop_store
):
    primary = Database(str(tmp_path / "primary.sqlite3"))
    primary.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    c, _ = main.create(
        {
            "ndr_id": "NDR-RESTART",
            "awb": "AWB-RESTART",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {"preferred_language": "en"},
            "address": {"city": "Synthetic City"},
        },
        "mock-only-key",
    )
    calls = []

    class NoWriteTMS:
        async def write(self, *args):
            calls.append(args)
            raise AssertionError("TMS must not be called when primary persistence is unavailable")

    monkeypatch.setattr(main, "TMS", lambda key: NoWriteTMS())
    primary.close()
    async def stop_request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            return await client.post(f"/api/chat/{c['id']}", json={"text": "STOP"})

    response = asyncio.run(stop_request())
    assert response.status_code == 503
    assert calls == []
    assert isolated_stop_store.contains("AWB-RESTART") is True

    stop_path = isolated_stop_store.path
    isolated_stop_store.close()
    restarted_store = StopSuppressionStore(stop_path)
    restarted_store.initialize()
    monkeypatch.setattr(main, "suppression", restarted_store)
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())

    primary.initialize()
    assert asyncio.run(main.customer(c["id"], "please help")) == []
    assert calls == []
    restarted_store.close()
    primary.close()


def test_unavailable_suppression_storage_returns_no_success_or_tms_write(
    monkeypatch, isolated_stop_store
):
    primary = Database(":memory:")
    primary.initialize()
    monkeypatch.setattr(main, "db", primary)
    monkeypatch.setattr(main, "LOCKS", {})
    monkeypatch.setattr(main, "LOCAL_STOP_BLOCKS", set())
    c, _ = main.create(
        {
            "ndr_id": "NDR-FAIL-CLOSED",
            "awb": "AWB-FAIL-CLOSED",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {"preferred_language": "en"},
            "address": {"city": "Synthetic City"},
        },
        "mock-only-key",
    )
    calls = []

    class NoWriteTMS:
        async def write(self, *args):
            calls.append(args)
            return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock")

    monkeypatch.setattr(main, "TMS", lambda key: NoWriteTMS())
    isolated_stop_store._connection.close()
    async def stop_request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            return await client.post(f"/api/chat/{c['id']}", json={"text": "STOP"})

    response = asyncio.run(stop_request())
    assert response.status_code == 503
    assert calls == []
    with pytest.raises(SuppressionUnavailable):
        asyncio.run(main.customer(c["id"], "yes"))
    reopened = StopSuppressionStore(isolated_stop_store.path)
    with pytest.raises(SuppressionUnavailable):
        reopened.initialize()
    reopened.close()
    primary.close()


def test_suppression_readiness_checks_committed_write_capability(isolated_stop_store):
    assert isolated_stop_store.check() is True
    isolated_stop_store._connection.close()
    assert isolated_stop_store.check() is False
    with pytest.raises(SuppressionUnavailable):
        isolated_stop_store.contains("AWB-READINESS")

    reopened = StopSuppressionStore(isolated_stop_store.path)
    with pytest.raises(SuppressionUnavailable):
        reopened.initialize()
    reopened.close()


def test_state_match_is_not_operation_attribution():
    matched = WriteResult(VerificationStatus.STATE_MATCHED, "readback_match")
    attributed = WriteResult(VerificationStatus.OPERATION_VERIFIED, "provider_operation_id")
    unknown = WriteResult(VerificationStatus.UNVERIFIED, "readback_unavailable")

    assert matched.verification is VerificationStatus.STATE_MATCHED
    assert matched.verified is False
    assert attributed.verification is VerificationStatus.OPERATION_VERIFIED
    assert attributed.verified is True
    assert unknown.verification is VerificationStatus.UNVERIFIED
    assert unknown.verified is False


def test_state_matched_customer_outcome_escalates_without_done_claim():
    # The shared end-to-end fixture exercises the real route and Ops response;
    # this focused assertion protects the customer-facing transition itself.
    from app.agent import handle

    c = conversation()
    class StateMatchedTMS:
        async def write(self, *args):
            return WriteResult(VerificationStatus.STATE_MATCHED, "preexisting_state_match")

    replies = asyncio.run(handle(c, "yes", StateMatchedTMS()))
    assert c["status"] == "human"
    assert c["tms_write_sync"] == "state_matched"
    assert c["human_reason"] == "tms_operation_attribution_unverified"
    assert replies and "cannot verify" in replies[0].lower()
    assert "done, saved" not in replies[0].lower()


def test_operation_verified_is_required_for_completed_customer_response():
    from app.agent import handle

    c = conversation()

    class OperationVerifiedTMS:
        async def write(self, *args):
            return WriteResult(VerificationStatus.OPERATION_VERIFIED, "documented_operation_evidence")

    replies = asyncio.run(handle(c, "yes", OperationVerifiedTMS()))
    assert c["status"] == "resolved"
    assert c["tms_write_sync"] == "operation_verified"
    assert replies and "done, saved" in replies[0].lower()


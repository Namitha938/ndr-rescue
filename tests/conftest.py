import pytest

from app import main
from app.suppression import StopSuppressionStore


@pytest.fixture(autouse=True)
def isolated_stop_store(monkeypatch, tmp_path):
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_ID", "operator-test")
    monkeypatch.setenv("STOP_RECOVERY_OPERATOR_TOKEN", "x" * 40)
    store = StopSuppressionStore(str(tmp_path / "test-stop-suppressions.sqlite3"))
    store.initialize()
    monkeypatch.setattr(main, "suppression", store)
    yield store
    store.close()

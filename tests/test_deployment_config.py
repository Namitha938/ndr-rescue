from pathlib import Path


def test_docker_startup_explicitly_uses_one_uvicorn_worker():
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    contents = dockerfile.read_text(encoding="utf-8")

    assert "--workers 1" in contents

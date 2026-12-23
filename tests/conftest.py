import pytest


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Keep every test away from the real config, jobs and accounts."""
    path = tmp_path / "uci-home"
    path.mkdir()
    monkeypatch.setenv("UCI_HOME", str(path))
    return path

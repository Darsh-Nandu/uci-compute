import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from uci import config
from uci.catalog import load
from uci.providers.kaggle import plain_log


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("uci.engine.Engine.statuses", _local_only)
    from uci.server import create_app
    return TestClient(create_app(8799), base_url="http://127.0.0.1:8799")


def _local_only(self, max_age=30, only="", skip=()):
    from uci.models import ProviderStatus
    names = [n for n in self.providers if not only or n == only]
    return {n: self.providers[n].status() if n == "local" else ProviderStatus(False, "off") for n in names}


@pytest.fixture
def auth():
    return {"Authorization": f"Bearer {config.api_token()}"}


def test_api_needs_token_and_known_host(client, auth):
    assert client.get("/").status_code == 200
    assert client.get("/api/jobs").status_code == 401
    assert client.get("/api/jobs", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/jobs", headers={**auth, "Host": "evil.example"}).status_code == 403
    assert client.get("/api/jobs", headers=auth).json() == []


def test_api_job_round_trip(client, auth):
    body = {"code": "import os; open(os.environ['UCI_OUTPUT_DIR']+'/r.txt','w').write('42'); print('hey')",
            "provider": "local", "timeout": "20s", "env": {"SECRET": "s3cret"}}
    job = client.post("/api/jobs", json=body, headers=auth)
    assert job.status_code == 201, job.text
    assert "s3cret" not in job.text
    url = f"/api/jobs/{job.json()['id']}"
    done = client.get(url, params={"wait": 20}, headers=auth)
    assert done.json()["state"] == "succeeded" and "s3cret" not in done.text
    assert "hey" in client.get(url + "/log", headers=auth).json()["log"]
    assert client.get(url + "/outputs/r.txt", headers=auth).text == "42"
    assert client.get(url + "/outputs/..%2Flog.txt", headers=auth).status_code == 404
    assert client.delete(url, headers=auth).status_code == 204
    assert client.get(url, headers=auth).status_code == 400


def test_api_explains_bad_requests(client, auth):
    assert "exactly one" in client.post("/api/jobs", json={}, headers=auth).json()["detail"]
    reply = client.post("/api/jobs", json={"command": "x", "gpu": "any"}, headers=auth)
    assert reply.status_code == 400 and "No provider can run" in reply.json()["detail"]


def test_mcp_tools(monkeypatch):
    monkeypatch.setattr("uci.engine.Engine.statuses", _local_only)
    from uci import mcp_server
    mcp_server.engine.cache_clear()
    tools = asyncio.run(mcp_server.server.list_tools())
    listed = {t.name for t in getattr(tools, "tools", tools)}
    assert listed == {"list_providers", "check_health", "run_job", "job_status", "job_log", "list_jobs", "cancel_job"}
    job = mcp_server.run_job(code="print('from mcp')", provider="local", timeout="20s")
    status = mcp_server.job_status(job["id"], wait_seconds=20)
    assert status["finished"] and status["exit_code"] == 0 and "from mcp" in status["log_tail"]
    assert "error" in mcp_server.run_job()
    mcp_server.engine.cache_clear()


def test_catalog_and_kaggle_log():
    data = load()
    assert len(data["services"]) >= 15
    assert all(s["sources"] and s["allowance"] for s in data["services"])
    raw = json.dumps([{"stream_name": "stdout", "time": 1, "data": "a\n"}, {"stream_name": "stderr", "time": 2, "data": "b\n"}])
    assert plain_log(raw) == "a\nb\n" and plain_log("plain") == "plain"

"""Local HTTP API and dashboard.

It can run code on the user's accounts, so it listens on 127.0.0.1 only, needs a token,
and rejects foreign Host headers (a web page must not be able to reach it by DNS tricks).
"""
from __future__ import annotations

import secrets
import threading
import time
from importlib import resources
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import __version__, accounts, config, connect, health, servers, store
from .catalog import load as load_catalog
from .engine import Engine
from .models import UCIError
from .requests import make


class JobIn(BaseModel):
    code: str = ""
    command: str = ""
    script: str = Field("", description="Path of a script on this computer")
    args: list[str] = []
    directory: str = Field("", description="Folder on this computer to upload with the job")
    files: dict[str, str] = {}
    name: str = ""
    gpu: str = "none"
    min_vram_gb: int = 0
    timeout: str | int = "30m"
    requirements: list[str] = []
    env: dict[str, str] = {}
    outputs: list[str] = []
    provider: str = ""

    def build(self):
        return make(**self.model_dump())


class ServerIn(BaseModel):
    name: str
    address: str
    port: int = 0
    key: str = ""
    jump: str = ""
    gpu: str = ""
    vram_gb: int = 0
    gpu_count: int = 0
    python: str = ""
    workdir: str = ""


def public(job: dict) -> dict:
    """A job without the values of its environment variables, which may be secrets."""
    request = {**job["request"], "env": {k: "***" for k in job["request"]["env"]}}
    return {**job, "request": request}


def create_app(port: int = 8799) -> FastAPI:
    engine, token = Engine(), config.api_token()
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    def auth(request: Request) -> None:
        given = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not secrets.compare_digest(given.encode(), token.encode()):
            raise HTTPException(401, "Missing or wrong token. Open the link that `uci serve` prints.")

    app = FastAPI(title="UCI", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def check_host(request: Request, call_next):
        if request.headers.get("host") not in hosts:
            return JSONResponse({"detail": "Unknown host"}, 403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'")
        return response

    @app.exception_handler(UCIError)
    async def uci_error(_: Request, exc: UCIError):
        return JSONResponse({"detail": str(exc)}, 400)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return resources.files("uci").joinpath("static/index.html").read_text()

    @app.get("/api/providers", dependencies=[Depends(auth)])
    def providers(fresh: bool = False) -> list[dict]:
        return engine.provider_info(0 if fresh else 60)

    @app.get("/api/revision", dependencies=[Depends(auth)])
    def revision() -> dict:
        """Polled by the dashboard to notice sign-ins, settings and jobs' use of allowances."""
        return {"revision": engine.revision()}

    @app.post("/api/accounts/{account}/use", dependencies=[Depends(auth)])
    def use_account(account: str) -> list[dict]:
        accounts.use(account)
        return engine.provider_info(60)

    @app.post("/api/servers", dependencies=[Depends(auth)], status_code=201)
    def add_server(body: ServerIn) -> dict:
        ref = servers.add(**body.model_dump())
        status = servers.check(body.name)
        return {"name": ref, "ready": status.ready, "detail": status.detail, "setup": status.setup}

    @app.post("/api/connections/{name}/check", dependencies=[Depends(auth)])
    def check_connection(name: str) -> dict:
        engine.sync()
        if name.startswith("ssh:"):
            servers.check(name)                     # also notices its GPU
            engine.sync()
        return health.connections(engine, [name])[0].to_dict()

    @app.post("/api/connections/{name}/{switch}", dependencies=[Depends(auth)])
    def switch_connection(name: str, switch: Literal["enable", "disable"]) -> dict:
        connect.set_enabled(name, switch == "enable")
        return {"name": name, "enabled": switch == "enable"}

    @app.delete("/api/connections/{name}", dependencies=[Depends(auth)], status_code=204)
    def disconnect(name: str) -> None:
        connect.disconnect(name)

    @app.get("/api/health", dependencies=[Depends(auth)])
    def check_health() -> list[dict]:
        engine.sync()
        return [c.to_dict() for c in [*health.system(port), *health.connections(engine)]]

    @app.get("/api/catalog", dependencies=[Depends(auth)])
    def catalog() -> dict:
        return load_catalog()

    @app.post("/api/plan", dependencies=[Depends(auth)])
    def plan(body: JobIn) -> dict:
        return engine.plan(body.build()[0]).to_dict()

    @app.post("/api/jobs", dependencies=[Depends(auth)], status_code=201)
    def submit(body: JobIn) -> dict:
        request, bundle = body.build()
        return public(engine.submit(request, **bundle))

    @app.get("/api/jobs", dependencies=[Depends(auth)])
    def jobs(limit: int = 50) -> list[dict]:
        return [public(job) for job in store.recent(min(limit, 500))]

    @app.get("/api/jobs/{job_id}", dependencies=[Depends(auth)])
    def job(job_id: str, wait: float = 0) -> dict:
        found = engine.wait(job_id, min(wait, 60)) if wait else engine.job(job_id)
        return {**public(found), "outputs": engine.outputs(job_id)}

    @app.get("/api/jobs/{job_id}/log", dependencies=[Depends(auth)])
    def log(job_id: str) -> dict:
        return {"log": engine.log(job_id)[-400_000:]}

    @app.get("/api/jobs/{job_id}/outputs/{name:path}", dependencies=[Depends(auth)])
    def output(job_id: str, name: str) -> FileResponse:
        # Match against the real listing, so `name` can never point elsewhere.
        for item in engine.outputs(job_id):
            if item["name"] == name:
                return FileResponse(item["path"], filename=name.rsplit("/", 1)[-1],
                                    media_type="application/octet-stream")
        raise HTTPException(404, "No such output file")

    @app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(auth)])
    def cancel(job_id: str) -> dict:
        return public(engine.cancel(job_id))

    @app.delete("/api/jobs/{job_id}", dependencies=[Depends(auth)], status_code=204)
    def delete(job_id: str) -> None:
        engine.delete(job_id)

    def keep_workers_alive() -> None:
        while True:
            try:
                engine.recover()
            except Exception:
                pass
            time.sleep(60)

    threading.Thread(target=keep_workers_alive, daemon=True).start()
    return app

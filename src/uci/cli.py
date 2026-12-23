"""`uci` command line."""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import __version__, accounts, config, servers, store
from . import connect as connecting
from .engine import Engine
from .models import ACTIVE, SUCCEEDED, UCIError, parse_duration
from .requests import make, read_requirements

app = typer.Typer(help="Run code on free GPU services through one command.", no_args_is_help=True,
                  pretty_exceptions_enable=False)
out = Console()
err = Console(stderr=True)


def _connections(incomplete: str) -> list[str]:
    return [name for name in Engine().providers if name.startswith(incomplete)]


def _jobs(incomplete: str) -> list[str]:
    return [job["id"] for job in store.recent(50) if job["id"].startswith(incomplete)]


JsonOpt = Annotated[bool, typer.Option("--json", help="Print JSON.")]
JobArg = Annotated[str, typer.Argument(help="Job id, a unique start of one, or 'last'.", autocompletion=_jobs)]
ConnectionArg = Annotated[str, typer.Argument(help="A name from `uci list`.", autocompletion=_connections)]
YesOpt = Annotated[bool, typer.Option("--yes", "-y", help="Do not ask first.")]
COLORS = {"succeeded": "green", "failed": "red", "lost": "red", "cancelled": "yellow", "running": "cyan"}


def _amount(value: float, unit: str) -> str:
    return f"${value:.2f}" if unit == "usd" else f"{value:.1f} h"


def _quota_text(quota: dict) -> str:
    if quota["remaining"] is None:
        return quota["note"]
    text = f"{quota['pool'].upper()}: {_amount(quota['remaining'], quota['unit'])} of {_amount(quota['total'], quota['unit'])} left"
    return text + (f", resets {quota['resets_at'][:10]}" if quota["resets_at"] else "")


def _ago(stamp: float) -> str:
    seconds = time.time() - stamp
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{int(seconds // size)}{unit} ago"
    return "just now"


def _table(*columns: str) -> Table:
    table = Table(box=None, pad_edge=False, header_style="dim")
    for column in columns:
        table.add_column(column, overflow="fold")
    return table


def _ask(text: str) -> bool:
    return sys.stdin.isatty() and typer.confirm(text)


@app.command("list")
def list_connections(as_json: JsonOpt = False,
                     fresh: Annotated[bool, typer.Option("--fresh", help="Ask every service again.")] = False):
    """List every connection: services, accounts and your own servers, with what is left on each."""
    info = Engine().provider_info(0 if fresh else 30)
    if as_json:
        print(json.dumps(info, indent=2))
        return
    table = _table("Connection", "Ready", "Runs", "Left / hardware", "Next step")
    for p in info:
        runs = "any job" if p["auto"] else "[yellow]off[/]" if p["disabled"] else "when named"
        left = escape(p["detail"]) if p["service"] in ("ssh", "local") else "\n".join(escape(_quota_text(q)) for q in p["quotas"])
        table.add_row(p["name"] + (f"\n[dim]{escape(p['address'])}[/]" if p["address"] else ""),
                      "[green]yes[/]" if p["ready"] else "[yellow]no[/]", runs if p["ready"] or p["disabled"] else "-",
                      left if p["ready"] else escape(p["detail"].split("\n")[0][:120]), "" if p["ready"] else escape(p["setup"]))
    out.print(table)


app.command("providers", hidden=True)(list_connections)         # its earlier name


def _connected(ref: str, status) -> None:
    """Report a connection attempt, or raise with what to do next."""
    if not status.ready:
        raise UCIError(f"{ref} is not connected yet: {status.detail.rstrip('.')}. {status.setup}")
    out.print(f"[green]{ref} is connected.[/]")
    if ref.startswith("ssh:"):
        out.print("  " + escape(status.detail))
        return
    for quota in status.quotas:
        out.print("  " + escape(_quota_text(quota.to_dict())))
    if ref in Engine().standby():
        out.print(f"It runs jobs that name it (--on {ref}). To use it for all jobs: uci accounts use {ref}")


@app.command()
def connect(
    service: Annotated[str, typer.Argument(help="kaggle, colab, modal, lightning, or a named account such as kaggle:work.")],
    again: Annotated[bool, typer.Option("--again", help="Sign in again, for example to switch accounts.")] = False,
    credit: Annotated[float | None, typer.Option(min=0, help="lightning, modal: free dollars a month UCI may plan with.")] = None,
    name: Annotated[str, typer.Option(hidden=True)] = "",
    host: Annotated[str, typer.Option(hidden=True)] = "",
    gpu: Annotated[str, typer.Option(hidden=True)] = "",
    vram: Annotated[int, typer.Option(hidden=True)] = 0,
    gpu_count: Annotated[int, typer.Option(hidden=True)] = 0,
    python: Annotated[str, typer.Option(hidden=True)] = "",
):
    """Sign in to a service. For your own machines, use `uci servers add`."""
    if service == "ssh":
        if not (name and host):
            raise UCIError("Give the server a name and address: uci servers add lab me@gpu.example.edu")
        _add_server(name, host, gpu=gpu, vram_gb=vram, gpu_count=gpu_count, python=python)
        return
    base, _, account = service.partition(":")
    if credit is not None:
        if base not in ("lightning", "modal"):
            raise UCIError("--credit is for lightning and modal.")
        config.set_value(base, "free_usd", credit)
    if account and base in accounts.NOTES and account not in accounts.names(base):
        err.print(f"[yellow]Note:[/] {accounts.NOTES[base]}")
    if account and base in ("kaggle", "colab"):
        err.print("Open the link in the browser profile that is signed in to that account.")
    _connected(service, connecting.sign_in(service, again=again, confirm=_ask))


@app.command()
def disconnect(connection: ConnectionArg, yes: YesOpt = False):
    """Remove a named account or one of your servers from UCI."""
    if not yes:
        typer.confirm(f"Remove {connection} from UCI?", abort=True)
    connecting.disconnect(connection)
    out.print(f"Removed {connection}")


@app.command()
def enable(connection: ConnectionArg):
    """Let UCI choose this connection again."""
    connecting.set_enabled(connection, True)
    out.print(f"{connection} is on.")


@app.command()
def disable(connection: ConnectionArg):
    """Stop UCI from choosing this connection. Jobs that name it still run there."""
    connecting.set_enabled(connection, False)
    out.print(f"{connection} is off. Jobs that name it (--on {connection}) still run there.")


@app.command()
def health(
    connection: Annotated[list[str] | None, typer.Argument(help="Check only these. Default: everything.",
                                                              autocompletion=_connections)] = None,
    run_job: Annotated[bool, typer.Option("--run", help="Also run a tiny CPU job on each working connection.")] = False,
    gpu: Annotated[str, typer.Option("--gpu", "-g", help="Make that a GPU job: any, or a model. Uses some allowance.")] = "",
    patience: Annotated[str, typer.Option(help="How long to wait for a test job.")] = "15m",
    as_json: JsonOpt = False,
):
    """Check UCI and every connection. The exit code is 1 if something is broken."""
    from concurrent.futures import ThreadPoolExecutor

    from . import health as checking
    checks = [] if connection else checking.system()
    if all(c.state != checking.FAIL for c in checks):
        engine = Engine()
        checking.select(engine, connection or [])
        if not as_json:
            err.print("[dim]Asking every connection...[/]")
        found = checking.connections(engine, connection)
        checks += found
        ready = [c.name for c in found if c.state in (checking.OK, checking.WARN)]
        if (run_job or gpu) and ready:
            if not as_json:
                err.print(f"[dim]Running a test job on {', '.join(ready)}...[/]")
            seconds = parse_duration(patience)
            with ThreadPoolExecutor(len(ready)) as pool:
                checks += pool.map(lambda name: checking.trial(engine, name, gpu or "none", seconds), ready)
    if as_json:
        print(json.dumps([c.to_dict() for c in checks], indent=2))
    else:
        colors = {checking.OK: "green", checking.WARN: "yellow", checking.FAIL: "red", checking.OFF: "dim"}
        table = _table("Check", "Result", "Time", "Details")
        for c in checks:
            details = escape(c.detail) + (f"\n[dim]{escape(c.fix)}[/]" if c.fix else "")
            table.add_row(c.name, f"[{colors[c.state]}]{c.state}[/]", f"{c.seconds:.1f}s" if c.seconds else "", details)
        out.print(table)
    if any(c.state == checking.FAIL for c in checks):
        raise typer.Exit(1)


@app.command(context_settings={"allow_interspersed_args": False})
def run(
    script: Annotated[str | None, typer.Argument(help="A .py, .sh or .ipynb file.")] = None,
    args: Annotated[list[str] | None, typer.Argument(help="Arguments for the script.")] = None,
    command: Annotated[str, typer.Option("--command", "-c", help="Shell command to run instead of a script.")] = "",
    gpu: Annotated[str, typer.Option("--gpu", "-g", help="none, any, tpu, or a model such as T4, L4, A100.")] = "none",
    vram: Annotated[int, typer.Option(help="Minimum memory per GPU in GB.")] = 0,
    limit: Annotated[str, typer.Option("--time", "-t", help="Time limit, such as 20m or 2h.")] = "30m",
    directory: Annotated[str, typer.Option("--dir", "-d", help="Also upload this folder.")] = "",
    requirements: Annotated[Path | None, typer.Option("--requirements", "-r", help="requirements.txt")] = None,
    pip: Annotated[list[str] | None, typer.Option("--pip", "-p", help="Package to install. Repeatable.")] = None,
    output: Annotated[list[str] | None, typer.Option("--output", "-o", help="File or glob to bring back. Repeatable.")] = None,
    env: Annotated[list[str] | None, typer.Option("--env", "-e", help="KEY=VALUE for the job. Repeatable.")] = None,
    on: Annotated[str, typer.Option("--on", help="Use this connection only.", autocompletion=_connections)] = "",
    name: Annotated[str, typer.Option(help="Name shown in lists.")] = "",
    detach: Annotated[bool, typer.Option("--detach", help="Return at once; the job continues.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Only show where it would run.")] = False,
    as_json: JsonOpt = False,
):
    """Run a script on the best free machine. Options go before the script name."""
    environment = {}
    for item in env or []:
        key, sep, value = item.partition("=")
        if not sep:
            raise UCIError(f"--env needs KEY=VALUE, got {item!r}.")
        environment[key] = value
    request, bundle = make(
        script=script or "", args=args, command=command, directory=directory, name=name, gpu=gpu, min_vram_gb=vram,
        timeout=limit, requirements=(read_requirements(requirements) if requirements else []) + (pip or []),
        outputs=output or [], env=environment, provider=on)
    engine = Engine()
    if dry_run:
        plan = engine.plan(request)
        if as_json:
            print(json.dumps(plan.to_dict(), indent=2))
            return
        for i, c in enumerate(plan.candidates, 1):
            out.print(f"{i}. [bold]{c.provider}[/] {c.offer.count}x {c.offer.accelerator}: {c.reason}")
        for provider, why in plan.rejected.items():
            out.print(f"[dim]-  {provider}: {escape(why)}[/]")
        return
    job = engine.submit(request, **bundle)
    if as_json and detach:
        print(json.dumps(job, indent=2))
        return
    best = job["routing"]["candidates"][0]
    err.print(f"Job [bold]{job['id']}[/] → {best['provider']} ({best['count']}x {best['accelerator']}; {best['reason']})")
    if job["bundle"]["withheld"]:
        err.print(f"[yellow]Not uploaded, look like secrets:[/] {escape(', '.join(job['bundle']['withheld'][:8]))}")
    if detach:
        err.print(f"Follow it with: uci logs -f {job['id']}")
        return
    _follow(engine, job["id"], stream=err if as_json else out)
    if as_json:
        print(json.dumps(engine.job(job["id"]), indent=2))
    raise typer.Exit(_summary(engine, job["id"]))


def _follow(engine: Engine, job_id: str, stream: Console = out) -> None:
    """Print the log as it grows until the job ends. Ctrl-C leaves the job running."""
    path = config.job_dir(job_id) / "log.txt"
    seen, last_state = 0, ""
    try:
        while True:
            job = store.get(job_id)
            state = f"{job['state']}: {job['message']}" if job["message"] else job["state"]
            if state != last_state and job["state"] in ACTIVE:
                err.print(f"[dim]{state}[/]")
                last_state = state
            if path.exists():
                data = path.read_bytes()
                if len(data) < seen:                  # log was replayed from the start
                    seen = 0 if not data else seen
                stream.file.write(data[seen:].decode("utf-8", "replace"))
                stream.file.flush()
                seen = max(seen, len(data))
            if job["state"] not in ACTIVE:
                return
            time.sleep(1)
    except KeyboardInterrupt:
        err.print(f"\nStopped watching. The job is still running: uci logs -f {job_id}, or uci cancel {job_id}")
        raise typer.Exit(130) from None


def _summary(engine: Engine, job_id: str) -> int:
    job, files = store.get(job_id), engine.outputs(job_id)
    color = COLORS.get(job["state"], "white")
    err.print(f"[{color}]{job['state']}[/] on {job['provider']}" + (f": {escape(job['message'])}" if job["message"] else ""))
    if files:
        err.print(f"{len(files)} output file(s) in {config.job_dir(job_id) / 'outputs'}", soft_wrap=True)
    return 0 if job["state"] == SUCCEEDED else 1


@app.command("ps")
def list_jobs(limit: int = 20, on: Annotated[str, typer.Option("--on", help="Only this connection.", autocompletion=_connections)] = "",
              active: Annotated[bool, typer.Option("--active", "-a", help="Only unfinished jobs.")] = False, as_json: JsonOpt = False):
    """List recent jobs."""
    Engine().recover()
    jobs = store.active() if active else store.recent(limit if not on else 100_000)
    jobs = [job for job in jobs if not on or job["provider"] == on][:limit]
    if as_json:
        print(json.dumps(jobs, indent=2))
        return
    if not jobs:
        out.print("No such jobs." if on or active else "No jobs yet. Try: uci run --gpu any script.py")
        return
    table = Table(box=None, pad_edge=False, header_style="dim")
    for column in ("Id", "Name", "State", "Where", "Ran", "Started", "Note"):
        table.add_column(column, overflow="ellipsis", no_wrap=column != "Note")
    for job in jobs:
        ran = ""
        if job["started_at"]:
            seconds = int((job["ended_at"] or time.time()) - job["started_at"])
            ran = f"{seconds // 60}m{seconds % 60:02d}s"
        table.add_row(job["id"], escape(job["name"][:28]), f"[{COLORS.get(job['state'], 'white')}]{job['state']}[/]",
                      f"{job['provider']} {job['offer']['accelerator']}", ran, _ago(job["created_at"]),
                      escape(job["message"].split("\n")[0][:60]))
    out.print(table)


@app.command()
def show(job: JobArg):
    """Print everything known about a job as JSON."""
    engine = Engine()
    print(json.dumps({**engine.job(job), "outputs": engine.outputs(job)}, indent=2))


@app.command()
def logs(job: JobArg, follow: Annotated[bool, typer.Option("--follow", "-f")] = False):
    """Print a job's log."""
    engine = Engine()
    if follow:
        engine.recover()
        job_id = engine.job(job)["id"]
        _follow(engine, job_id)
        raise typer.Exit(_summary(engine, job_id))
    sys.stdout.write(engine.log(job))


@app.command()
def wait(job: JobArg, timeout: Annotated[str, typer.Option(help="Give up after this long, such as 10m.")] = "24h"):
    """Wait for a job to end. The exit code is 0 only if it succeeded."""
    engine = Engine()
    engine.recover()
    final = engine.wait(job, parse_duration(timeout))
    if final["state"] in ACTIVE:
        raise UCIError(f"Job {final['id']} is still {final['state']}.")
    raise typer.Exit(_summary(engine, final["id"]))


@app.command()
def get(job: JobArg, dest: Annotated[Path | None, typer.Argument(help="Default: ./uci-results/ID")] = None):
    """Copy a job's output files into a folder."""
    engine = Engine()
    found = engine.job(job)
    files = engine.outputs(job)
    if not files:
        raise UCIError(f"Job {found['id']} has no output files (state: {found['state']}).")
    dest = dest or Path("uci-results") / found["id"]
    shutil.copytree(config.job_dir(found["id"]) / "outputs", dest, dirs_exist_ok=True)
    out.print(f"Copied {len(files)} file(s) to {dest}", soft_wrap=True)


@app.command()
def cancel(job: JobArg):
    """Stop a job and release its machine."""
    engine = Engine()
    engine.cancel(job)
    final = engine.wait(job, 60)
    out.print(f"{final['id']}: {final['state'] if final['state'] not in ACTIVE else 'cancelling'}")


@app.command("rm")
def remove(job: JobArg):
    """Delete a finished job's log and outputs from this computer."""
    engine = Engine()
    job_id = engine.job(job)["id"]
    engine.delete(job_id)
    out.print(f"Deleted {job_id}")


@app.command()
def clean(older_than: Annotated[str, typer.Option(help="Only jobs that ended longer ago than this, such as 24h.")] = "",
          yes: YesOpt = False):
    """Delete finished jobs, with their logs and results, from this computer."""
    before = time.time() - (parse_duration(older_than) if older_than else 0)
    old = [job for job in store.recent(1_000_000) if job["state"] not in ACTIVE and (job["ended_at"] or job["created_at"]) <= before]
    if not old:
        out.print("Nothing to delete.")
        return
    if not yes:
        typer.confirm(f"Delete {len(old)} finished job(s) with their logs and results? This cannot be undone.", abort=True)
    engine = Engine()
    for job in old:
        engine.delete(job["id"])
    out.print(f"Deleted {len(old)} job(s)")


@app.command()
def catalog(as_json: JsonOpt = False):
    """List every free GPU service UCI knows about, including ones it cannot drive."""
    from .catalog import load
    data = load()
    if as_json:
        print(json.dumps(data, indent=2))
        return
    table = Table(box=None, pad_edge=False, header_style="dim")
    for column in ("Service", "Kind", "Free allowance", "In UCI"):
        table.add_column(column, overflow="fold")
    for item in data["services"]:
        table.add_row(item["name"], item["kind"], item["allowance"], item["uci"])
    out.print(table)
    out.print(f"[dim]Checked {data['checked']}. Details and sources: docs/PROVIDERS.md[/]")


accounts_app = typer.Typer(help="Keep several sign-ins for one service (kaggle, colab, modal).", no_args_is_help=True)
app.add_typer(accounts_app, name="accounts")
AccountArg = Annotated[str, typer.Argument(
    help="SERVICE:NAME, such as kaggle:work. SERVICE alone is its ordinary sign-in.", autocompletion=_connections)]


@accounts_app.command("list")
def accounts_list(as_json: JsonOpt = False):
    """Show the accounts of each service and which one is active."""
    rows = [p for p in Engine().provider_info() if p["service"] in accounts.SERVICES]
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    table = Table(box=None, pad_edge=False, header_style="dim")
    for column in ("Account", "Active", "Ready", "Next step"):
        table.add_column(column, overflow="fold")
    for p in rows:
        table.add_row(p["name"], "" if p["standby"] else "[green]active[/]", "[green]yes[/]" if p["ready"] else "[yellow]no[/]",
                      "" if p["ready"] else p["setup"])
    out.print(table)


@accounts_app.command("add")
def accounts_add(account: AccountArg):
    """Add an account and sign in to it. Same as `uci connect SERVICE:NAME`."""
    accounts.split(account)
    if ":" not in account:
        raise UCIError(f"Name the account, like {account}:work.")
    connect(account)


@accounts_app.command("use")
def accounts_use(account: AccountArg):
    """Make an account the active one, used when UCI chooses."""
    accounts.use(account)
    out.print(f"{account} is now active.")


@accounts_app.command("remove")
def accounts_remove(account: AccountArg, yes: YesOpt = False):
    """Sign an account out of UCI on this computer. The account itself is not touched."""
    if not yes:
        typer.confirm(f"Delete the saved sign-in for {account}?", abort=True)
    accounts.remove(account)
    out.print(f"Removed {account}")


servers_app = typer.Typer(help="Use your own machines: lab servers, cloud VMs, anything with SSH.", no_args_is_help=True)
app.add_typer(servers_app, name="servers")
ServerArg = Annotated[str, typer.Argument(help="The server's short name.",
                                          autocompletion=lambda incomplete: [e.get("name", e["host"]) for e in servers.entries()])]
PortOpt = Annotated[int | None, typer.Option("--port", "-p", help="SSH port, if not 22.")]
KeyOpt = Annotated[str | None, typer.Option("--key", "-i", help="Private key file, such as the .pem of a cloud VM.")]
JumpOpt = Annotated[str | None, typer.Option("--jump", "-J", help="Connect through this machine, me@gateway.")]
GpuOpt = Annotated[str | None, typer.Option("--gpu", "-g", help="GPU model. Found by itself; 'none' never uses it.")]
VramOpt = Annotated[int | None, typer.Option("--vram", help="Memory per GPU in GB.")]
CountOpt = Annotated[int | None, typer.Option("--gpu-count", help="Number of GPUs.")]
PythonOpt = Annotated[str | None, typer.Option("--python", help="Python to run jobs with, such as a conda one.")]
WorkdirOpt = Annotated[str | None, typer.Option("--workdir", help="Folder for jobs on the server, such as /scratch/me.")]


def _add_server(name: str, address: str, **settings) -> None:
    ref = servers.add(name, address, **settings)
    out.print(f"Saved {ref}. Connecting...")
    _test_server(name)


def _test_server(name: str) -> None:
    ref = f"ssh:{name.removeprefix('ssh:')}"
    def say(text):
        return err.print(escape(text), soft_wrap=True)
    status = servers.repair(name, _ask, say) if sys.stdin.isatty() else servers.check(name)
    _connected(ref, status)
    for concern in _concerns(ref):
        err.print(f"[yellow]Note:[/] {escape(concern)}")


def _concerns(ref: str) -> list[str]:
    machine = Engine().providers[ref]
    return machine.concerns() if machine.status().ready else []


@servers_app.command("add")
def servers_add(
    name: Annotated[str, typer.Argument(help="A short name you choose, such as lab.")],
    address: Annotated[str, typer.Argument(help="me@host, me@host:2222, a ~/.ssh/config alias, or a quoted 'ssh -i key me@host'.")],
    port: PortOpt = None, key: KeyOpt = None, jump: JumpOpt = None, gpu: GpuOpt = None, vram: VramOpt = None,
    gpu_count: CountOpt = None, python: PythonOpt = None, workdir: WorkdirOpt = None,
):
    """Add a server and check that UCI can use it. Its GPU is found automatically."""
    _add_server(name, address, port=port, key=key, jump=jump, gpu=gpu, vram_gb=vram, gpu_count=gpu_count,
                python=python, workdir=workdir)


@servers_app.command("list")
def servers_list(as_json: JsonOpt = False):
    """List your servers and their settings."""
    rows = servers.entries()
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        out.print("No servers yet. Add one: uci servers add lab me@gpu.example.edu")
        return
    table = _table("Name", "Address", "GPU", "Other settings")
    for row in rows:
        shown = ("name", "host", "port", "gpu", "vram_gb", "gpu_count")
        gpu = f"{row.get('gpu_count', 1)}x {row['gpu']}" if row.get("gpu", "none") != "none" else "-"
        table.add_row(row.get("name", row["host"]), escape(row["host"] + (f":{row['port']}" if row.get("port") else "")), gpu,
                      escape(", ".join(f"{k}={v}" for k, v in row.items() if k not in shown)))
    out.print(table)


@servers_app.command("test")
def servers_test(name: ServerArg):
    """Connect to a server now. Helps to confirm a new server and to install your key on it."""
    _test_server(name)


@servers_app.command("edit")
def servers_edit(
    name: ServerArg, address: Annotated[str, typer.Option("--address", "-a", help="New address.")] = "",
    port: PortOpt = None, key: KeyOpt = None, jump: JumpOpt = None, gpu: GpuOpt = None, vram: VramOpt = None,
    gpu_count: CountOpt = None, python: PythonOpt = None, workdir: WorkdirOpt = None,
    detect: Annotated[bool, typer.Option("--detect", help="Replace the GPU settings with what the server reports.")] = False,
):
    """Change a server's settings. Give '' or 0 to clear one."""
    changes = dict(port=port, key=key, jump=jump, gpu=gpu, vram_gb=vram, gpu_count=gpu_count, python=python, workdir=workdir)
    if gpu and vram is None:
        changes["vram_gb"] = 0                                    # the old GPU's memory no longer applies
    if address or not detect or any(v is not None for v in changes.values()):
        servers.edit(name, address, **changes)
    if detect:
        servers.check(name, detect=True)
    _test_server(name)


@servers_app.command("remove")
def servers_remove(name: ServerArg, yes: YesOpt = False):
    """Forget a server. Nothing on the server changes."""
    if not yes:
        typer.confirm(f"Forget {name}?", abort=True)
    servers.remove(name)
    out.print(f"Removed ssh:{name.removeprefix('ssh:')}")


@app.command("config")
def configure(
    setting: Annotated[str | None, typer.Argument(help="Such as modal.free_usd.")] = None,
    value: Annotated[str | None, typer.Argument(help="New value. Leave out to see the current one.")] = None,
    edit: Annotated[bool, typer.Option("--edit", help="Open the config file in your editor.")] = False,
):
    """Show or change settings. Without arguments, print where the config file is."""
    path = config.config_path()
    if not path.exists():
        config.write(config.TEMPLATE)
    if edit:
        typer.edit(filename=str(path))
        config.load()                                             # complains if the file is now broken
    elif setting is None:
        out.print(str(path), soft_wrap=True)
    else:
        if value is not None:
            config.change_setting(setting, value)
        print(json.dumps(config.get_setting(setting)))


@app.command()
def serve(port: int = 8799, open_browser: Annotated[bool, typer.Option("--open/--no-open")] = True):
    """Start the dashboard and HTTP API on this computer."""
    import webbrowser

    import uvicorn

    from .server import create_app
    url = f"http://127.0.0.1:{port}/#token={config.api_token()}"
    out.print(f"Dashboard: {url}", soft_wrap=True)
    if open_browser:
        webbrowser.open(url)
    uvicorn.run(create_app(port), host="127.0.0.1", port=port, log_level="warning")


@app.command()
def mcp():
    """Run the MCP server on stdin/stdout, for Claude Code and other AI tools."""
    from .mcp_server import server
    server.run()


@app.command()
def version():
    """Print the version."""
    out.print(__version__)


def main() -> None:
    try:
        app()
    except UCIError as exc:
        err.print(f"[red]Error:[/] {escape(str(exc))}", soft_wrap=True, highlight=False)
        sys.exit(2)


if __name__ == "__main__":
    main()

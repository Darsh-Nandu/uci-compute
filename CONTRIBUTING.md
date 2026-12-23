# Contributing

Bug reports, fixes and new services are welcome. For a larger change, please open an issue first so we can agree on the
approach.

## Set up

```bash
git clone https://github.com/Darsh-Nandu/uci-compute && cd uci-compute
uv venv && uv pip install -e ".[dev]"
.venv/bin/python -m pytest
.venv/bin/ruff check
```

The tests run real jobs on your computer with a temporary home folder. They never contact a service or touch your accounts.
To try things by hand without touching your own setup, point `UCI_HOME` at an empty folder.

## Where things are

| Path | Holds |
|---|---|
| `src/uci/engine.py` | The operations the CLI, API and MCP server share |
| `src/uci/router.py` | How a service is chosen |
| `src/uci/worker.py` | One background process per job, from upload to results |
| `src/uci/providers/` | One adapter per service |
| `src/uci/remote/runner.py` | Runs on the remote machine. Standard library only, Python 3.8 |
| `src/uci/static/index.html` | The dashboard: one file, no build step, nothing loaded from other sites |

## Add a service

Write a class in `src/uci/providers/` with `status`, `offer`, `submit`, `poll`, `fetch`, `cancel` and `cleanup` (see
`base.py`), and list it in `providers/__init__.py`. Please say in the pull request whether you ran it against a real account.

Two rules keep users' accounts safe:

- Use the service's official tool or API, in ways its terms allow.
- Never move a job to another account of the same service because an allowance ran out.

## Pull requests

Keep each one to a single change, add a test that fails without it, and add a line to `CHANGELOG.md`.

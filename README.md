<div align="center">

# UCI: Unified Compute Interface

**One command for all the free GPUs you already have access to.**

[![CI](https://github.com/Darsh-Nandu/uci-compute/actions/workflows/ci.yml/badge.svg)](https://github.com/Darsh-Nandu/uci-compute/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-f2b134)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-2257b8)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
  <img alt="The UCI dashboard: free hours and credit left on each service, a form to start a job, and recent jobs" src="docs/images/dashboard-light.png" width="880">
</picture>

</div>

Kaggle gives you 30 GPU hours a week, Modal $30 of credit a month, and Colab a free GPU when it has one. Each has its own
website, tool and limits. UCI puts them behind one command, together with any server you can reach over SSH.

Give it a script. It picks the service with the most free allowance to spare, uploads your files, streams the log, brings the
results back and cleans up. If a service turns the job down, the next one gets it.

- **Knows what is left.** Reads your remaining hours and credit, and refuses jobs that could cost you money.
- **Four ways in.** Command line, web dashboard, HTTP API, and an MCP server so your AI assistant can run experiments.
- **Your own machines too.** Paste an `ssh` command to add a lab server or cloud VM. UCI finds its GPU.
- **Runs on your computer only.** No UCI account and no server in between. Sign-ins stay with each service's own tool.

## Quick start

You need Linux, macOS or WSL on Windows, and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
uv tool install git+https://github.com/Darsh-Nandu/uci-compute
```
```bash
uci connect kaggle
```
```bash
uci run --gpu any train.py
```

<img alt="A training script running on a free Kaggle GPU from the terminal" src="docs/images/terminal.png" width="640">

That run is [examples/train_digits.py](examples/train_digits.py). Files your script writes to the folder in `$UCI_OUTPUT_DIR`
come back by themselves.

## Services

| Service | Connect with | Free allowance | Tested with a real account |
|---|---|---|---|
| Kaggle | `uci connect kaggle`, and verify your phone on kaggle.com | 30 GPU h and 20 TPU h a week, read live | Yes, GPU, TPU and CPU |
| Modal | `uci connect modal`; GPUs also need a payment method on the account | $30 a month, spend read live | CPU only |
| Your own server or VM | `uci servers add lab me@gpu.example.edu` | Yours | Yes, on servers without a GPU |
| Google Colab | `uci connect colab`; offers to install Google's tool | Not published by Google | Yes, GPU and CPU |
| Lightning AI | Experimental. Needs `LIGHTNING_API_KEY`; `lightning login` does not work yet | The balance you enter | No |

Used Lightning, a Modal GPU or a GPU server with UCI? [Tell us how it went](https://github.com/Darsh-Nandu/uci-compute/issues).
[docs/PROVIDERS.md](docs/PROVIDERS.md) lists every free GPU service we researched, with sources.

## Run jobs

```bash
uci run --gpu T4 --time 2h --dir . -r requirements.txt --output 'checkpoints/*' train.py --epochs 3
```
```bash
uci run --gpu any --dry-run -c 'nvidia-smi'
```

- Options go before the script; everything after it is passed to the script. Scripts can be `.py`, `.sh` or `.ipynb`.
- `--output` brings back more paths or globs. `--dry-run` only shows where the job would go, and why not elsewhere.
- `--dir` uploads a folder. Files that look like secrets (`.env`, keys, tokens) are held back and listed; add your own
  exclusions in `.uciignore`.
- `--time` covers package installs as well as your code. Keep it realistic: UCI reserves that much allowance.
- Ctrl-C stops watching, not the job.

| Command | Does |
|---|---|
| `uci ps`, `uci logs -f ID`, `uci wait ID` | Follow jobs |
| `uci get ID`, `uci cancel ID` | Copy results, stop a job |
| `uci list` | Every connection, whether it works, and what is left on it |
| `uci health` | Check UCI and every connection; `--run` also runs a tiny job on each |
| `uci disable NAME`, `uci enable NAME` | Stop or allow UCI choosing a connection by itself |
| `uci disconnect NAME` | Remove a named account or a server |
| `uci config modal.free_usd 20` | Change a setting; `--edit` opens the file |
| `uci clean --older-than 72h` | Delete old finished jobs with their logs and results |
| `uci --install-completion` | Tab completion for commands, connections and jobs |

## Dashboard

```bash
uci serve
```

Live logs, results to download, and everything the command line knows. Connect a service in the terminal and an open dashboard
shows it within seconds.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/job-dark.png">
  <img alt="A finished training job on Kaggle with its log and output files" src="docs/images/job-light.png" width="880">
</picture>

<details>
<summary>HTTP API</summary>

The API is at `http://127.0.0.1:8799/api` and needs the token from the link that `uci serve` prints, as
`Authorization: Bearer TOKEN`.

| Call | Does |
|---|---|
| `GET /api/providers` | Services and what is left on them |
| `GET /api/health` | The same checks as `uci health` |
| `POST /api/servers` | Add a server: `{"name": "lab", "address": "me@host"}` |
| `POST /api/plan` | Where a job would go, and why not elsewhere |
| `POST /api/jobs` | Start a job: `{"code": "...", "gpu": "any", "timeout": "20m"}` |
| `GET /api/jobs/ID?wait=30` | State and outputs, optionally waiting for the end |
| `GET /api/jobs/ID/log` | Log so far |
| `POST /api/jobs/ID/cancel` | Stop it |

</details>

## For your AI

```bash
claude mcp add --scope user uci -- uci mcp
```

Any other MCP client can start the same `uci mcp` command. Then ask for things like "train this on a free GPU and tell me the
accuracy". The tools are `list_providers`, `check_health`, `run_job`, `job_status`, `job_log`, `list_jobs` and `cancel_job`. Your
AI can spend your allowances with them, so approve `run_job` calls with that in mind.

## Your own servers

<img align="right" width="400" alt="Adding a server in the dashboard" src="docs/images/add-server.png">

Any Linux machine you can reach over SSH works: a lab server, a cloud VM, a friend's workstation. It needs Python 3.8 or newer.
Paste the address, or the whole `ssh` command your provider shows:

```bash
uci servers add vm "ssh -i ~/key.pem ubuntu@203.0.113.7"
```

In a terminal, UCI lets you confirm a new server's fingerprint and offers to install your key. `ssh` asks for any password
itself, so UCI never sees it. `--jump`, `--workdir` and `--python` cover gateways, scratch disks and conda.

<br clear="right">

## Several accounts

Kaggle, Colab and Modal can hold several named sign-ins, for example a personal and a university account:

```bash
uci connect modal:work
```

Pick one for a job with `--on modal:work`, or make it the active one with `uci accounts use modal:work`.

UCI only uses the active account of each service. It never moves a job to another account because the first one ran out, and
the services' rules are yours to keep: [Colab's FAQ](https://research.google.com/colaboratory/faq.html) bans "using multiple
accounts to work around access or resource usage restrictions", and [Kaggle's terms](https://www.kaggle.com/terms) allow one
account per person.

## How it chooses

For each service that fits the GPU, memory and length you asked for, UCI works out what share of the remaining allowance the job
could use at its full time limit. The smallest share wins. Services that bill money after the free credit count three times as
heavily. `--on NAME` skips the choice.

**Money.** Modal and Lightning charge once their credit is gone. UCI refuses any job whose worst case does not fit in the credit
left, minus a small reserve, even with `--on`. It cannot see what you run on those accounts outside UCI while a job is in
progress, so also set a spending limit on the service itself.

## Limits worth knowing

- UCI runs whole jobs on single machines. It does not join machines from different services into one cluster.
- A free machine can disappear, and UCI does not resume a half-finished run elsewhere. Save checkpoints in long jobs.
- Colab may refuse a second machine while one is running.
- Kaggle has no stop command, so cancelling deletes the job's private notebook. GPU and TPU jobs there can wait
  in a queue, and our TPU test waited almost 25 hours. UCI waits up to three days, and waiting uses no allowance.
- Values passed with `--env` are stored in UCI's local database and, on Kaggle, inside the private notebook until it is deleted
  when the job ends. Use tokens you can revoke.
- UCI drives Colab with Google's own command line tool and avoids its SSH mode, which free runtimes can be ended for.
- Runs on Linux, macOS, and Windows inside [WSL](https://learn.microsoft.com/windows/wsl/install). Servers you add must run Linux.

## Contributing

Bug reports, fixes and new services are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Report security problems
[privately](SECURITY.md).

[MIT licensed](LICENSE). UCI is an independent project, not affiliated with any of the services it connects to.

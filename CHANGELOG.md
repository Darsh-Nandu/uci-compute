# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com), and versions follow [Semantic Versioning](https://semver.org).

## [Unreleased]

- Time spent in a queue no longer counts towards a job's limit. Kaggle jobs may wait up to three days for a
  machine; before, UCI gave up after about an hour.
- Kaggle TPUs are now tested with a real account.
- A full disk no longer stops the process that follows a job. It waits for room and then carries on.
- UCI checks that a job's outputs arrived whole before it removes the copy on the service. If they did not, it leaves
  them there and says so.

## [0.1.1] - 2026-12-23

- Google Colab is now tested with a real account, on CPU and a T4 GPU.
- Cancelling a Colab job also ends the local `colab` process at once.
- Colab logs no longer end with UCI's internal result.
- Tested on macOS and WSL.
- On Windows outside WSL, say what to do instead of crashing.

## [0.1.0] - 2026-12-23

First public release.

- Run scripts, notebooks, code or commands on Kaggle, Google Colab, Modal, your own SSH servers or this computer.
- Choose the service with the most free allowance to spare, and try the next one if a service declines.
- Refuse jobs that could cost more than the free credit left on a metered service.
- Command line, local dashboard with light and dark themes, HTTP API, and MCP server for AI assistants.
- Several named accounts for Kaggle, Colab and Modal.
- Health checks, with optional test jobs.
- Lightning AI adapter, experimental: it cannot use a `lightning login` yet.

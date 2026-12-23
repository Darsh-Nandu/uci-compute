# Security

## Report a problem

Please report vulnerabilities privately through
[GitHub's security advisories](https://github.com/Darsh-Nandu/uci-compute/security/advisories/new), not in a public issue.
Fixes go into the latest release.

## What UCI protects, and how

- **Dashboard and API** listen on 127.0.0.1 only, need a random token, and reject foreign `Host` headers. Anyone with the
  token can run code as you, so do not share the link that `uci serve` prints or expose the port.
- **Sign-ins** stay with each service's own tool. UCI does not ask for or store your passwords. Named accounts live in your
  UCI config folder, readable only by you.
- **Uploads** leave out files that look like secrets (`.env`, private keys, tokens) and list them. This is a safety net, not a
  guarantee: check what is in the folder you upload.
- **`--env` values** are stored in UCI's local database and sent to the service that runs the job. Use tokens you can revoke.
- **Results** from remote machines are unpacked with Python's strict archive filter, so they cannot write outside the job's folder.

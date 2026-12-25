# Security Policy

## Scope

Memory Hub Framework stores personal memory content locally in a single SQLite
file and exposes an optional HTTP + MCP server. It ships **no** user data,
tokens or third-party runtime dependencies.

## Reporting a vulnerability

Please report suspected vulnerabilities privately to the maintainers instead
of opening a public issue. Include reproduction steps, affected version and
potential impact. We will acknowledge and triage before public disclosure.

## Security model

- **Authentication**: all HTTP/MCP endpoints except `/health` require
  `Authorization: Bearer <MEMORY_HUB_TOKEN>`. Bind to `127.0.0.1` by default;
  only expose to a network with a strong random token and TLS.
- **Least privilege**: the `distill` agent has all tool permissions denied;
  manager C uses a read-only tool allowlist; finance write and read bridges
  use separate credentials and are disabled by default.
- **Fact integrity**: AI analysis is never written as user fact; quotes are
  verified verbatim against real user messages; confirmed endorsements carry
  both assistant and user provenance.
- **Secrets**: keep `.env`, `embed.env`, `llm.env`, `*.db` out of version
  control (see `.gitignore`). Run `python mh.py secret-scan` periodically.

## Supported versions

`0.1.x` receives security fixes while the 0.x contract evolves.

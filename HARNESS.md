# Gatehouse agent harness

Open this Git repository in both T3 Code chats. Use Fable 5.2 for architecture and Astra 6.2 for defensive review, both at high effort. Haiku 5.5 writes the code and tests. Opus 5.5 predicts and checks observable behavior independently. Sol 6.2 is the backup writer when Arjun transfers a slice. Each slice has one writer.

| Files | Purpose |
| --- | --- |
| [AGENTS.md](AGENTS.md) and [CLAUDE.md](CLAUDE.md) | Shared instructions and Claude’s import of them |
| [.claude/agents](.claude/agents) and [.claude/settings.json](.claude/settings.json) | Fable delegates to the named Haiku writer and Opus tester |
| [.codex/config.toml](.codex/config.toml) and [.codex/agents/builder.toml](.codex/agents/builder.toml) | Astra’s project configuration and the optional Sol builder |
| [.agents/skills](.agents/skills) | Reusable routines for contention, expiry, role transitions, payments, batch recovery and spec changes |
| [tests/conftest.py](tests/conftest.py) and [tests/http_harness.py](tests/http_harness.py) | Local HTTP requests and synchronized request pairs, with one response per caller |
| [.mcp.json](.mcp.json) | Claude’s optional Playwright registration. Codex has its own registration. Gatehouse acceptance runs through HTTP. |

## Fable kickoff prompt

> Read AGENTS.md, event/spec.md, any published addenda, and DECISIONS.md. Start building Gatehouse locally. Design the smallest persistent API, then give the named Haiku `writer` the first slice: Compose startup, health, registration and authenticated `GET /api/me`. Have the named Opus `tester` predict the public results from the spec before seeing Haiku’s work. Run `docker compose up` and time readiness. Verify HTTP 200 with `{"status":"ok"}` at `/api/health` within 60 seconds, registration returns 201, and the registered user can still call `/api/me` with the same token after `docker compose restart`. Keep credentials out of the evidence. Return the local commit, elapsed startup time, observed results and one handoff for Astra’s security review. Keep all work local.

## Astra kickoff prompt

> Read the published spec independently. For the selected slice, identify the principal, tenant boundary, authorized action and permitted durable effect. Review Fable’s design and Haiku’s diff. For a finding, cite the relevant rule, code location, impact and defensive change. For an order or payment, check retries against the persisted order, tickets and ledger. Return the reviewed commit and any unverified conditions.

## Handoff

Arjun relays the design and build reference between chats. Opus observes the identified build through its public API and records actual responses plus a fresh read of durable state. Haiku addresses review findings. On an addendum, retain its exact text, identify which prior behavior changes and check one affected case plus one unchanged case. Keep private runtime logs and fixture credentials out of published evidence.

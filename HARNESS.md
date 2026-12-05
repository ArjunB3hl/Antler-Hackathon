# Gatehouse agent harness

Open this Git repository in both T3 Code chats. Use Fable 5.2 for architecture at high effort. Defensive review is read-only and runs as a native Neon High Antigravity session on Velocity, never as a local Antigravity thread on the Mac; Codex transfers each assignment there and returns the result to Fable. Haiku completed Compose boot and health at `34f984f`. From that handoff, Opus 5.5 High owns implementation, tests, documentation and fixes. A separate Opus tester predicts and checks observable behavior independently. Sol 6.2 is the backup writer when Arjun transfers a slice. Each slice has one writer.

| Files | Purpose |
| --- | --- |
| [AGENTS.md](AGENTS.md) and [CLAUDE.md](CLAUDE.md) | Shared instructions and Claude’s import of them |
| [.claude/agents](.claude/agents) and [.claude/settings.json](.claude/settings.json) | Fable delegates to the named Opus writer and Opus tester |
| [.codex/config.toml](.codex/config.toml) and [.codex/agents/builder.toml](.codex/agents/builder.toml) | Astra’s project configuration and the optional Sol builder |
| [.agents/skills](.agents/skills) | Reusable routines for contention, expiry, role transitions, payments, batch recovery and spec changes |
| [tests/conftest.py](tests/conftest.py) and [tests/http_harness.py](tests/http_harness.py) | Local HTTP requests and synchronized request pairs, with one response per caller |
| [.mcp.json](.mcp.json) | Claude’s optional Playwright registration. Codex has its own registration. Gatehouse acceptance runs through HTTP. |

## Fable kickoff prompt

> Read AGENTS.md, event/spec.md, any published addenda, and DECISIONS.md. Continue from the completed Compose boot and health slice. Give the named Opus `writer` registration and authenticated `GET /api/me`, then assign subsequent slices one at a time. Have the named Opus `tester` predict the public results from the spec before seeing the writer’s work. Run `docker compose up` and time readiness. Verify HTTP 200 with `{"status":"ok"}` at `/api/health` within 60 seconds, registration returns 201, and the registered user can still call `/api/me` with the same token after `docker compose restart`. Keep credentials out of the evidence. Return the local commit, elapsed startup time, observed results and one handoff for Astra’s security review. Keep all work local.

## Security reviewer kickoff prompt

> Read the published spec independently. For the selected slice, identify the principal, tenant boundary, authorized action and permitted durable effect. Review Fable’s design and Opus’s diff. For a finding, cite the relevant rule, code location, impact and defensive change. For an order or payment, check retries against the persisted order, tickets and ledger. Return the reviewed commit and any unverified conditions.

## Handoff

Fable owns **Build First Working API Slice** and is the sole destination for writer, reviewer and judge reports. Every Antigravity process belongs on Velocity. Fable dispatches, retries and messages no local Antigravity thread: for each security range, fix SHA or public-API retest, Fable brings Arjun the exact candidate SHA and scope for approval, and Codex runs the approved Neon session on Velocity and returns the result. The Astra route is retired: **Gatehouse API Acceptance Criteria** receives no handoffs, notices, acknowledgements or retries.

- Fable sends the requirement, exact base and candidate SHAs, review question, and matching local URL when available.
- The security reviewer replies to Fable with the finding ID, severity, evidence, and what still needs runtime verification. Fable assigns the fix to the owning writer and sends the fix SHA back to the security reviewer.
- Keep one handoff per finding and candidate. A queued message is awaiting delivery. Reopen a closed finding when new evidence changes the outcome.
- Fable gives Arjun a short update for a verified milestone or material blocker. Bring him in for a product choice with two observable outcomes, a missing host addendum, or an action requiring his approval.

The Opus tester observes the identified build through its public API and records actual responses plus a fresh read of durable state. The Opus writer addresses review findings. On an addendum, retain its exact text, identify which prior behavior changes and check one affected case plus one unchanged case. Keep private runtime logs and fixture credentials out of published evidence.

## Judge findings and retests

Arjun starts Gemini Neon in the separate `judge-rehearsal` folder with the [judge prompt](docs/gemini-judge.md). The judge prepares cases immediately. Judge and security runs execute as Neon sessions on Velocity, never on the Mac: Fable brings Arjun the candidate SHA and ready scope, Arjun approves, and Codex runs the session there. When a Gemini report arrives outside T3, one copy in Fable’s chat starts triage. Fable handles the handoff to the security reviewer and the writer.

| What Gemini observes | Who acts next | How the case is resolved |
| --- | --- | --- |
| A documented rule fails on a known build | Fable triages. The Opus writer adds a regression check, fixes the cause and returns the fix SHA. | Gemini reruns the original case on the matching build and records the before and after results. |
| Possible tenant exposure, secret disclosure or duplicate financial effect | Fable sends the redacted evidence directly to the security reviewer immediately. The security reviewer checks the committed code and reviews the writer’s fix. | Gemini verifies the public outcome and relevant durable state. The security reviewer reports any remaining code-level concern. |
| Wrong build, unavailable service or broken judge fixture | Fable checks deployment identity and readiness. Gemini repairs its own fixture or expectation when warranted by the spec. | Preserve the original observation, identify what changed and rerun. A verified cold boot that misses the published deadline is a product failure. |
| The spec allows two results | Arjun decides and records the interpretation. | Gemini updates the case with the decision or later addendum, then reruns it. |

Use one line per finding in the handoff: `case ID | build SHA | spec rule | expected | observed and replay | owner | fix SHA | retest result`. A source-code fix or a passing writer test still leaves an independent retest pending.

# Shared working agreement

## Local Docker preflight

On December 5, 2026, Docker Engine 28.0.4 responded on the `desktop-linux` context (linux/arm64), and `docker compose ls` succeeded from this checkout. To recheck, run `docker version` and confirm it shows a Server section. A sandbox socket-permission error calls for the host’s normal Docker access prompt. Once the Compose file exists, verify Gatehouse readiness separately with `docker compose up` and `GET http://localhost:8080/api/health` within 60 seconds.

## Agent roles

Fable leads architecture in the Claude chat. From the selected rule, propose the smallest design that satisfies it. Name the public entry point, the owner of the authoritative state, and what must succeed or fail together. Give the security reviewer one design note with the rule ID, chosen boundary and a trade-off. At the twist, update only the decisions the amendment affects.

Defensive security review is read-only and runs as a native Neon High Antigravity session on Velocity, never as a local Antigravity thread on the Mac. Codex transfers each assignment there and returns the result to Fable’s chat. Hydrogen and the local Neon High child receive no further ranges. Review Fable’s proposed boundary and the resulting patch. Trace who may act on which resource, where the server enforces that rule, and which durable effects a rejected or repeated action may produce. Apply the payment-review skill when money or credits are involved. Return findings against the exact commit with code or test evidence, any gaps, and a remediation for each finding.

Fable is the sole destination for writer, reviewer and judge reports. Every Antigravity process belongs on Velocity: Fable dispatches, retries and messages no local Antigravity thread. For each security range, fix SHA or public-API retest, Fable brings Arjun the exact candidate SHA and scope for approval; Codex runs the approved Neon session on Velocity and returns the result. The Astra route is retired: it receives no handoffs, notices, acknowledgements or retries. Fable coordinates the writer and retest. Escalate unresolved product decisions, missing host input and approval requests to Arjun. Follow the [handoff procedure](HARNESS.md#handoff).

Fable assigns all remaining implementation, tests, documentation and fixes to the named Opus 5.5 High `writer`. Keep the writer and acceptance tester in separate threads. The security reviewer reviews the returned diff. Sol remains available as the Codex `builder` when Arjun assigns it a slice. Give each slice one writer and hand over the current diff before transferring ownership. Fable delegates independent acceptance checks to the named Opus `tester`. Give Opus only the original rule and Arjun’s settled decisions for its prediction. Afterward give it the build reference and disposable fixtures for observation.

### T3 subagent speed

For each Gatehouse child, launch with T3 `delegate_task` and set the assigned model and its `target.options` explicitly. Use these values for implementation, independent testing and re-reviews.

| Assigned model | `target.options` |
| --- | --- |
| Claude Opus 5.5 (`claude-opus-5-5`) | `{"effort":"high","fastMode":true}` |
| Codex Sol 6.2 (`gpt-6.2-sol`) | `{"reasoningEffort":"high","serviceTier":"priority"}` |

For another assigned model, check `orchestrator_capabilities` for that model’s Fast option. If the provider rejects Fast or requires a billing change, report it to Arjun. Keep existing assignments and let active turns finish.

Read `event/spec.md` and any later organizer addenda in `event/` before changing Gatehouse. Keep the original brief verbatim. Save each published addendum in a separate dated file and link it from the README. Record settled judgments in `DECISIONS.md`.

Gatehouse exposes an API on port 8080 with routes under `/api`. Exercise it through HTTP. Build from the published contract, including its mock payment rules. Use the sequence in `README.md` and the role prompts in `HARNESS.md`.

Take one requirement at a time. Arjun owns any interpretation that changes an observable result. Give him two possible outcomes on the same input and the smallest question that distinguishes them. Continue with a requirement that both readings allow.

The assigned writer owns app code, migrations, committed tests and accompanying documentation. Build one working path from the public entry point to durable state. Hand Fable the requirement ID, commit, local URL and disposable fixture identities. Keep that running build fixed until Claude finishes the observation.

Opus predicts the result before seeing design notes, implementation or builder tests. On the identified build, Opus uses the running app and reports the expected result, observed state and replay steps to Fable. Fable routes observed defects to the writer and requests an independent retest. Arjun retains submission sign-off.

At the twist, identify a changed outcome and an earlier behavior that still applies. At submission, check the exact public-facing instructions from a clean clone with `docker compose up`. Preserve both session logs with sensitive values redacted.

## When a judge finds an issue

Gemini Neon reports independent public-API observations to Arjun for relay to Fable. Fable tracks each finding by case ID and candidate commit. Confirm the running build and the cited spec rule first. Route a product mismatch to the Opus writer for a regression test and fix. Route suspected security or money-integrity findings to the security reviewer for read-only review as well. Send environment or fixture failures to the owner of the failing setup. Arjun settles ambiguous rules in `DECISIONS.md`.

Fable brings Arjun the fix SHA and ready scope for approval; the approved Neon session runs on Velocity. Gemini reruns the original case with fresh fixtures and checks an adjacent behavior. Keep the finding open until the independent retest passes, and record both commits and the evidence. See the [judge handoff](HARNESS.md#judge-findings-and-retests).

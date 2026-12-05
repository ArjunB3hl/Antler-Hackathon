---
name: check-role-transitions
description: Verify a role-gated workflow or distinct-person sign-off after a new state or approval rule is introduced.
---

Extract the source state, action, acting identity, organization, required role and resulting state from the spec. Decide with Arjun whether two roles may be exercised by one person, and whether handoff changes who can see the record.

Use named, disposable accounts for the requester, designated reviewer and an ordinary member. For each contractually allowed action, pair it with a denied action in the same starting state. A denied attempt should have the documented result and leave the business object and business history consistent. A separate security audit may legitimately record the denial.

Follow one item end to end. Read it from a fresh session after each transition. Repeat the final sign-off and inspect the number of business effects. If two reviewers act together, assert the distinct signers and the resulting state without fixing their arrival order. Return the smallest state/actor table that demonstrates the rule.

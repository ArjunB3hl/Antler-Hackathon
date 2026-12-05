---
name: handle-spec-change
description: Apply an announced spec amendment while preserving the earlier behaviors and records it still covers.
---

1. Read both versions in `event/spec.md`. Link the affected rule IDs. Write an example whose result changes and one whose result must survive. Include a record created before the amendment if the app already stores them.
2. For an ambiguity, give Arjun one input with both possible results, including its effect on the next action. Mark the dependent assertion open. Continue with the shared parts of the two readings.
3. On the pre-change build, run one test for the new outcome. Record the expected reason it fails. If the current build already passes, explain what existing behavior satisfies the amendment and add a boundary case that protects it.
4. Change the smallest owning code path. If stored records change shape, define their meaning or default, then exercise the upgrade from pre-change data. Keep earlier tests whose source requirements still apply. Name any superseded assertion and cite the amendment beside its replacement.
5. Run the new test, affected earlier tests and the public flow. Hand Claude the amendment, settled decisions and build reference. Put the before/after input, test IDs, migration behavior and observed result in the README’s twist section.

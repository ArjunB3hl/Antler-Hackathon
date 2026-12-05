---
name: verify-contention
description: Verify a shared-capacity or single-transition rule using two ordinary concurrent requests and an independent final-state read.
---

Choose a rule with a globally observable result. Identify the unit being counted, the two permitted actors or actions and the initial state. Write the allowed outcomes without assuming which request wins. Ask Arjun if simultaneous actions have a priority the spec leaves unclear.

Distinguish two new operations from a retry of one intent. If the API defines operation keys, use fresh keys for distinct attempts and reuse the key for a retry. Otherwise label the calls in the test record. Seed a fresh fixture through the app. Submit both valid operations with `send_together` and capture the results in caller order. A transport error leaves that caller’s result unknown.

Read the state again from the public interface. Compare the number of committed effects, the resulting total or final owner, and the matching history entries when exposed. Reconcile that evidence with the responses. For an asynchronous contract, observe its documented completion signal within a stated deadline.

Repeat on fresh fixtures to see different orderings. Report repetitions, observed failures and the commit. A client-side barrier aligns dispatch. The server scheduler controls the interleaving. For load beyond a pair, use the [bounded local load procedure](../../../docs/test-harness.md#correctness-under-load).

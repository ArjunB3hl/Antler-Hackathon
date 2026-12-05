---
name: check-expiry
description: Verify a hold, lease or timed entitlement across its expiry instant using a controlled clock and a public read.
---

Find the event that starts the timer, who measures time, its precision and the rule for equality at the expiry instant. Ask Arjun for the outcome at equality when the wording allows two readings.

Capture one start instant and construct independent fixtures for one supported tick before, exactly at, and one tick after expiry. Use an injectable clock in the test deployment. Keep privileged time controls out of the shipped public API. Run the same confirmation or consumption action for each fixture and read capacity, ownership and history.

Pair a late confirmation and a fresh claim only when the spec defines how an expired resource can be reassigned. Assert the allowed outcomes and the total number of owners. Add one pre-amendment confirmed record if the new rule changes its interpretation. Report clock precision, instants and observed public state.

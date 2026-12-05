# Use the HTTP harness

The prepared suite verifies transport. Its threaded responder is defined inside a test fixture and disappears when the test ends. It gives you a way to practice two-client checks before you know the domain.

## Run one check

Once the test dependencies are installed, this command runs the overlap check from the repository root. [Test setup](../README.md#run-the-tests)

```sh
.venv/bin/python -m pytest -q tests/test_harness.py::test_pair_reaches_two_live_handlers_and_keeps_each_reply
```

The responder waits for both server handlers to arrive before it replies. A serial client fails that test. Separate payloads and caller markers also check that results stay attached to the right caller. The suite additionally checks a normal JSON round trip, a 404, a dropped reply, redirect handling and local-origin restrictions. [Complete working examples](../tests/test_harness.py)

## Use it at kickoff

Import `Request` from `tests.http_harness` in your event-day tests. Pytest supplies `local_api` and `send_together` by fixture name. [Fixture definitions](../tests/conftest.py) · [HTTP client](../tests/http_harness.py)

- `local_api.send(Request(method, path, payload, headers))` performs one HTTP request. The payload and headers are optional. JSON bodies are encoded automatically. Use headers for the app’s documented auth or session cookies.
- `send_together(first, second)` opens two independent connections and releases two worker threads through a barrier. It returns replies in input order, regardless of which finished first. The client cannot choose the database interleaving.
- A reply contains `status`, case-insensitive `headers`, raw `body`, `elapsed_ms` and `error`. Use `reply.json()` when the contract promises JSON. HTTP errors retain their status. A transport failure has `status is None` and a short error name. Follow up with a public read to learn whether the operation committed.
- Set `APP_BASE_URL` to a loopback origin, for example `http://127.0.0.1:8080`. Put the route and query on `Request`. The default is `http://127.0.0.1:8080`. Each call has a five-second socket timeout and follows no redirects. The scaffold performs no automatic retries.

This is the shape of a product test you can complete after the reveal. Define the `case` fixture from the real spec. Its two requests carry the documented identities, paths and input. Its prediction supplies the allowed response pair and before/after assertions. The shipped test suite contains no guessed product routes.

```python
def test_competing_actions(local_api, send_together, case):
    before = local_api.send(case.read_state)
    assert before.status == case.read_status
    case.assert_starting_state(before.json())

    left, right = send_together(case.first_request, case.second_request)
    after = local_api.send(case.read_state)
    history = local_api.send(case.read_history)
    assert after.status == history.status == case.read_status
    case.assert_final_state(after.json(), history.json())
    assert left.error is None and right.error is None
    case.assert_allowed_pair(left, right)
```

When a public history route is absent, use another specified observation such as the current owner plus the list of reservations. A storage read can help diagnose a mismatch, but distinguish it from what a judge can observe through the app. When the contract is asynchronous, poll the documented state with a bounded deadline and report unfinished work separately.

## Correctness under load

Use the local disposable deployment and normal fixture actions. Choose the resource and expected end state before choosing a request count. The following numbers are rehearsal settings Arjun can change.

1. Establish a serial baseline with enough disposable state for the test. Record the rule, starting count or balance, commit, app worker count and test command.
2. Run ten fresh two-client cases. Count success, contract-level rejection, transport error and unexpected server error separately. Reconcile each case’s state. A timeout requires reconciliation even if the peer succeeded. Preserve the first failing seed or fixture ID.
3. If the published load contract needs a wider test, set a small fixed client count, request count and deadline in the app’s event-day suite. Include multiple app workers if that is how the app ships. Measure throughput, error counts and latency alongside the correct durable total. Isolate the payment provider with a local test double when applicable. [Stripe’s load-testing guidance](https://docs.stripe.com/testing)
4. Run once more on a fresh fixture after a restart if persistence is required. Give the judge the command, scale, actual result and one line describing the test’s limits. Two overlapping requests prove that the harness can create contention. A capacity claim needs a workload measurement.

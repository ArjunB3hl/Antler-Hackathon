# Gatehouse build chat

These edited notes follow the December 5 build through integration commit `1bf01fb`. Arjun made the product calls, Fable coordinated the writers, and independent testers checked the running API. Quoted lines are excerpts from Fable’s T3 chat. The test results below belong to the commits named in each entry.

## Base spec · When did an oversized request count as handled?

The server could reject a request while the client was still writing it. On `faf214d`, a client sending a 2 MiB body saw a broken pipe before it could read the API error. The writer fixed the response path in `de2cee6`. An independent tester repeated the requests on `a7ca62a` with a client that finished writing before reading the response.

> “36 of 36 bodies at 2 MB and 8 MB got 413 from a write-then-read client, with no broken pipes.”

The supported behavior has a boundary. Above 16 MiB the connection can still close. The tester recorded that limit alongside the passing result.

## Addendum A · What happens when staff lose their last team?

A staff member assigned only to Music can see Music events, events in its descendant teams, and unassigned events. Removing their last team restores ordinary staff access across the organization. If they led Music, that same removal takes away the authority they had as its lead.

That made one membership change a useful check across features. After removal, a Sports attendee export should become available, a Music refund should be refused for that staff member, and their lead webhook should receive no new Music payment notification. The writers covered these rules across [door access](../tests/test_door_teams.py), [refund permissions](../tests/test_refunds_waitlist_teams.py), and [webhook recipients](../tests/test_webhooks_teams.py). The [team addendum](../event/addendum-a-teams.md) defines the expected behavior.

## Performance · Could an owner list orders within 500 ms?

On `e92369a`, the organization order list took **598.484 ms at p95**. Orders changed the database query to read each page and its line items in one statement. The independent benchmark on `cd33cbe` used 50 clients and 500 requests to that route. All 500 returned HTTP 200, and **p95 fell to 68.325 ms**. The [benchmark record](../README.md#performance) includes the fixture sizes and timings for the other six routes.

## Addendum B · What did checkout reserve, and what did cancellation return?

Orders took the lead because a successful checkout had to reserve both a particular seat and a promo redemption while fixing the ticket price. The writer tested two buyers asking for the same seat and two buyers claiming the final promo use. Those are separate cases so that a working seat lock cannot mask a broken promo limit. The checkout checkpoint was `2e36b1d`. The [pricing and seat rules](../event/addendum-b-promo-transfers-seats-fees.md) explain why cancelling an unpaid order releases the redemption while refunding a paid ticket leaves it used.

Later, two routes produced the same webhook with different fields. A direct refund included both the refund and its order. Cancelling an event sent only the order. **Arjun chose `{refund, order}` for both paths.** Refunds implemented the decision in `686fc93`, and the Webhooks writer checked the payload at the receiving end. Fable described what arrived in the receiver test.

> “cancelling the event produced exactly one `order.refunded` for the paid order, with data keys exactly `{refund, order}`.”

The receiver test was merged into `integration` at `1bf01fb`. The [decision register](../DECISIONS.md) records the other spec interpretations and their status.

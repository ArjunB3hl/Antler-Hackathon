# My chat logs

These are highlights from my December 5 T3 Code chat with Fable. I’ve included a few quotes and the commits where the team checked the results.

## Large requests

On `faf214d`, sending a 2 MiB request could break the connection before the client saw the error. The writer fixed it in `de2cee6`. An independent tester tried again on `a7ca62a`. Fable shared the tester’s result.

> “36 of 36 bodies at 2 MB and 8 MB got 413 from a write-then-read client, with no broken pipes.”

For requests over 16 MiB, the connection can still close.

## What happens when someone leaves their last team?

A staff member assigned only to Music can see events in Music and its subteams, plus events with no team. Once they leave their last team, they can see events across the organization again. They also lose any permissions they had as Music lead.

That gave us three things to check. The former lead should be able to export the Sports attendee list again. A Music refund should be refused. Their old lead webhook should stop receiving Music payment notifications. [Team rules](../event/addendum-a-teams.md) · [Attendee tests](../tests/test_door_teams.py) · [Refund tests](../tests/test_refunds_waitlist_teams.py) · [Webhook tests](../tests/test_webhooks_teams.py)

## A slow order list

Our target was 500 ms at the 95th percentile. On `e92369a`, the order list took 598 ms by that measure. The Orders writer changed the database query to fetch each page and its line items together. On `cd33cbe`, an independent tester ran 500 requests with 50 clients. All 500 succeeded, and the 95th percentile fell to 68 ms. [Full benchmark](../README.md#performance)

## Seats, promo codes, and refunds

Checkout reserves a seat and a promo use and records the ticket price. The writer tested two races separately. In one, two buyers wanted the same seat. In the other, they wanted the last use of a promo code. The tests landed in `2e36b1d`. Cancelling an unpaid order frees the promo use. Refunding a paid ticket leaves it used. [Checkout rules](../event/addendum-b-promo-transfers-seats-fees.md)

I chose to include both the refund and the order in the webhook when an event is cancelled, just as we do for a direct refund. The writer made the change in `686fc93`. Fable reported what the receiver saw.

> “cancelling the event produced exactly one `order.refunded` for the paid order, with data keys exactly `{refund, order}`.”

The receiver test landed in `1bf01fb`. [Decision register](../DECISIONS.md)

# When would I trust an agent-written payment endpoint?

## The answer I’d give the interviewer

> First I’d write down who can pay, who sets the amount, and what one successful payment must change. I’d trace those rules through the server and database, then have a second agent test the running app with disposable accounts. I’d ask it to retry the same payment and try two legitimate purchases against the last available funds. I want to see the resulting balance, orders and history. If a processor is involved, I’d also match our order to its sandbox record after a lost response and a repeated webhook. Any unexplained second charge or mismatch blocks release. I’d keep the failing case as a regression.

If they ask for an example, use **two different purchases** and **one purchase retried**. The first tests a shared limit. The second tests whether one intent can produce a second charge. A single green test can easily hide the difference.

## What I’d inspect and observe

| Question | Evidence I’d ask for |
| --- | --- |
| Who is allowed to act on this resource? | The server derives identity from authentication, checks tenant, object and role at the mutation, and enforces separation of duties if specified. Demonstrate an authorized fixture’s success and a different fixture’s denial. Verify the denied action created no business effect. |
| Where did the amount and currency come from? | A priced order uses server-owned prices, currency and discounts. A user-entered transfer is validated against the contract. Use the currency’s valid minor units or exact decimal rules, including zero-decimal currencies where applicable. Test a valid boundary and an out-of-range or over-precision amount. [OWASP payment guidance](https://cheatsheetseries.owasp.org/cheatsheets/Third_Party_Payment_Gateway_Integration_Cheat_Sheet.html) |
| What makes a local debit atomic? | Trace the balance check, protected write and business-history insert across a single transaction or equivalent durable constraint. Then verify final state after two authorized competing operations. A process-local lock alone cannot coordinate multiple app processes. |
| How does the system recognize the same intent? | Scope the logical key to the correct owner and operation. Persist a durable uniqueness rule and bind the key to its request parameters. Retry an identical request, including after a restart. A reused key with changed amount follows the documented conflict rule and cannot silently create another effect. [Stripe idempotency semantics](https://docs.stripe.com/api/idempotent_requests) |
| How would I know we lost track of a charge? | Preserve an opaque order ID, operation ID, provider ID and meaningful status. Record one test where the acknowledgement is lost. Look up the existing operation and reconcile before any new attempt. Log correlation IDs and outcomes while keeping secrets, card data and authorization headers out of logs. [OWASP verification and logging](https://cheatsheetseries.owasp.org/cheatsheets/Third_Party_Payment_Gateway_Integration_Cheat_Sheet.html) |

For the budget rehearsal only, assume a settled balance of 100 and a ban on overdrafts. Give two members separate operation IDs for spends of 80. The acceptable final state is one posted purchase, one declined attempt and 20 remaining. An audit trail may include the decline. Count the posted business entries and compare the committed purchase ID across history and response.

## When the spec requires a payment provider

1. Use a sandbox, test credentials and provider-hosted payment collection where it meets the brief. Choose one sandbox order ID. Create the local order durably and use a stable provider idempotency key for retries of the same operation. A database transaction alone cannot cover an external charge. [Stripe testing](https://docs.stripe.com/testing) · [Stripe idempotency](https://docs.stripe.com/api/idempotent_requests)
2. Treat a lost reply as an **unknown outcome**. Look up the payment by stored reference or retry by the provider’s documented semantics. Check the provider object’s status, amount, currency and order mapping. Keep the local order pending or reconcilable until there is evidence for its next state. [Stripe PaymentIntents](https://docs.stripe.com/payments/payment-intents) · [OWASP payment verification](https://cheatsheetseries.owasp.org/cheatsheets/Third_Party_Payment_Gateway_Integration_Cheat_Sheet.html)
3. Verify the webhook with the official SDK, the raw body and the endpoint’s signing secret. Durably accept verified work before acknowledging it. Deduplicate delivery IDs and make fulfillment idempotent on the order or payment itself. For out-of-order events, reconcile the current provider object and allowed state transitions. A browser redirect alone cannot authorize fulfillment. [Stripe webhooks](https://docs.stripe.com/webhooks)
4. Exercise successful payment, decline, missing acknowledgement, repeated notification and app restart. Use the provider’s sandbox support for normal individual payment flows. Run local load checks with a deterministic provider stub. A stub can show the app’s retry behavior, while a separate sandbox case establishes integration with the provider. [Stripe testing and load guidance](https://docs.stripe.com/testing)

For a judged integration, the app must still boot on a clean clone. If the brief requires processor access, establish how the judges will supply sandbox credentials. Identify which test uses a local adapter and which test actually reached the processor. [Event startup rules](https://luma.com/o8vtmi41)

**Release decision.** Record the reviewed commit, tests, observed ledger or order state, sandbox reference where applicable, and any open mismatch. For an actual live launch, Arjun would also want a reconciliation owner, an alert on mismatches and a way to pause new charges while settling in-flight orders. A hackathon can demonstrate those checks with test data.

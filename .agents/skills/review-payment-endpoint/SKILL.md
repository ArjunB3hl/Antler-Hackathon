---
name: review-payment-endpoint
description: Review Gatehouse mock payments and refunds for order ownership, permitted state transitions, inventory, ticket issuance and ledger consistency.
---

Read the orders, refunds and ledger sections of [the official spec](../../../event/spec.md), plus applicable addenda. Trace an order from buyer identity and server-priced line items to committed tickets and ledger entries.

For a paid order, verify the buyer can pay a pending, unexpired hold. A decline leaves it pending. Two payment attempts may produce only one successful payment, one ledger entry and one ticket per unit. A zero-total order issues tickets immediately with no payment ledger entry. Inspect the resulting order, tickets and org-wide ledger summary through fresh reads.

Check refunds as a single operation over the selected tickets. An invalid ticket must leave the entire batch unchanged. Replaying a successful refund with the same key must preserve the original effect. Record the tested commit, responses and durable totals. Keep full card numbers and tokens out of logs and evidence.

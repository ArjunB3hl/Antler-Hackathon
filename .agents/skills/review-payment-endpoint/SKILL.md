---
name: review-payment-endpoint
description: Review a proposed payment or credit mutation against its authorization, amount, retry and settlement contract, and collect release evidence.
---

Read the rule and list the trusted actor, debit or charge unit, authoritative amount source, allowed transitions and durable evidence of success. Separate a local credit ledger from a provider-backed charge. Ask Arjun about any undefined reservation or approval semantics.

Trace one accepted request and one denied request from identity through storage. Check server-side ownership and role, validated bounds and precision, and the atomic boundary for the ledger or order. For distinct concurrent operations, verify the governing total. For one retried operation, verify one committed effect. Compare caller-visible balance or order, history and identifiers after a fresh read.

If the spec names a payment provider, follow the [provider-specific checks](../../../docs/payment-review.md#when-the-spec-requires-a-payment-provider). Verify the sandbox result against the local order. Include a lost response, a duplicate authenticated notification and recovery after a local restart. Keep the evidence free of credentials and card details.

Return the rule, test IDs, observed before/after state and any remaining uncertainty. A code review, model score or successful HTTP status alone leaves a money-moving change open. Arjun decides readiness from the recorded result.

-- Addendum B, contract R1.1: the fee and tax part of each ledger entry.
-- Orders writes them on payment entries, refunds-waitlist on refund entries.
-- ADD COLUMN with a constant default rewrites no rows, so the append-only trigger is not involved.

ALTER TABLE ledger_entries ADD COLUMN fee_cents bigint NOT NULL DEFAULT 0;  -- fee part of this entry
ALTER TABLE ledger_entries ADD COLUMN tax_cents bigint NOT NULL DEFAULT 0;  -- tax part of this entry

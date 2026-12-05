---
name: check-batch-recovery
description: Verify a batch import or background job across interruption, retry and ambiguous item identity.
---

Identify what the spec counts as one batch and one item. Record whether a repeated identifier means a duplicate, an update or an error. Ask Arjun if mixed-validity input commits all rows, selected rows or none.

Choose a short fixture with recognizable IDs. Capture the starting state and expected per-item outcomes. At kickoff, use a test-only worker checkpoint or controlled adapter to pause after a known durable write. Resume the same logical job using its documented interface. Avoid sleeps as a substitute for a known checkpoint.

Compare public row IDs, values, counts and job status with the prediction. Redeliver the same logical batch and then a genuinely different batch to check the scope of deduplication. Preserve one old-format fixture if the amendment changes row shape or identity. Report the interruption point, replay steps and observed records.

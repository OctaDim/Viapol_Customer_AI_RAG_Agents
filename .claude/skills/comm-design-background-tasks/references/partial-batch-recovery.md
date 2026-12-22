# Recover a partly completed external batch

Before dispatch, durably identify each recipient and part with a stable operation key. Persist confirmed progress and external result IDs in one local transaction. A failed transaction leaves the confirmed pair intact and the attempt available for reconciliation. Distinguish confirmed progress, transient refusal with confirmed absence of effect, and unknown outcome.

Before dispatch, recheck the current lease, owner and part state. Check ownership on result writes. Protect the interval between the lease check and dispatch with an effect-side guarantee such as idempotency for the same key or receiver-enforced fencing. Continue independent parts when the contract permits.

Before deciding whether to retry an unknown external result, read `harness/common/skills/comm-retry-external-operations/SKILL.md`. Reconcile with the original key. Confirmed effect restores progress and result IDs together without sending again. Inconclusive reconciliation leaves the part pending for authoritative service evidence or operator reconciliation. Retry within the API idempotency contract or after reliable confirmation of no effect.

Example: a batch sends a document to A and B. Use controlled time, durable-state reads after restart and separate counts of send calls and accepted effects.

| Induce | Observe |
| --- | --- |
| A accepted, response lost, lookup inconclusive | A awaits reconciliation, one call and effect for A. B completes with saved ID. |
| Pause worker before dispatch, advance past lease, let new owner finish, resume original worker | Only the new owner sends and commits. One accepted effect. |
| A confirmed, local result transaction fails | Prior confirmed pair intact. After restart, saved key resolves unknown attempt. Reconcile to commit new progress and ID together, with no extra send. |
| Next part refused temporarily with confirmed absence of effect | Resume at that part when eligible. Earlier confirmed part has the same call count. |

# Synchronize queued actions

Define sync triggers and outcomes. Send original ID, user and object. Show accepted or processing separately from synced. Retain records until a confirmed result or terminal denial. On denial stop retries and show the reason and next step.

При потере ответа прочитай файл `harness/common/skills/comm-retry-external-operations/SKILL.md`. Keep the outcome unknown, reconcile by original ID and verify one server change.

Save required original state and check current server conditions before applying. Apply eligible actions. Auto-resolve only agreed conflicts, preserving required changes. Otherwise keep server state and show the cause and next step.

Before implementing new actions during sync, show the behavior, obtain approval and record it in the contract. Update processed records only. Test by delaying A, saving B, confirming A and later syncing B with original ID and attribution.

Define dependencies and readiness signals. Apply dependents after confirmed results. Keep them pending on delay, temporary failure or unknown outcome. On terminal rejection show status and next step without applying dependents. Allow independent actions where the contract permits.

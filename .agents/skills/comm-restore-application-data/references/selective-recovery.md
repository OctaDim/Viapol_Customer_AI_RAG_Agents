# Undo a specific change

- Identify each target and prove its actual state immediately before the change from a reliable history, snapshot or equivalent source. Preserve the distinction between an absent value and a stored value. Restore version markers needed by downstream processing and test the next normal step. Stop before writing if evidence is missing. Name the record and the missing evidence.
- Derive the expected current state from the result of the change being undone. When the contract supports field-level restoration and independent later edits can be proven, compare the affected fields and preserve those edits. Otherwise compare the entire record revision with its revision immediately after that change.
- Check and write the whole related set atomically using the project's transaction or equivalent concurrency mechanism. Keep the check effective through commit. If any target conflicts, change none and report the record and failed condition. Test a conflict before preflight and another between preflight and commit. Verify the later edit and the other record survive both attempts. Test a proven independent edit and an unchanged set.

## Preview and apply

A command supporting both modes defaults to a read-only preview, including no external recovery actions. Show source, recovery point, targets, proposed changes and blockers in a plan that can be selected later. For an authorized write require explicit selection of the plan. Before writing recheck source, target and expected state and enforce the atomic checks through commit. Reject the whole plan on changed conditions and explain the reason and how to regenerate it. Verify that a current plan restores the whole set.

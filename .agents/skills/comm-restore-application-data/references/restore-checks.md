# Check a restoration

- Agree which entities, dependencies, required schema and database safeguards must survive the recovery. Update the inventory and its checks when an entity that must be restored is added.
- Before the first write, create an agreed consistent copy of the current state of affected data and dependencies. Check integrity, coverage and the ability to return to precisely that pre-write state using the project's procedure. Stop before any write if the copy cannot be created or validated. Report the failed condition.
- In rehearsal and on the recovered database, reconcile the full agreed inventory, records and dependencies. Verify the actual definitions and behavior of important constraints and agreed triggers. Exercise allowed and rejected operations and affected normal application paths. Name missing entities or deviations and report unavailable checks before declaring success.

# Check schema and version transitions

Seed supported source revisions with representative data using their actual columns, constraints and defaults. Use project migrations for schema and data changes. Bypass cached target state for transition, failure and run side-effect tests. Test empty startup if migrations initialize fresh installs.

Check revision, integrity, ordinary reads and writes, and allowed and rejected operations for affected constraints or triggers. Induce mid-run failure and verify retry or recovery. Compare migrated columns of affected tables with models. Report the table and missing column. Require each exception's approved mismatch and reason. Detect and remove stale exceptions.

Agree both versions' reads, writes and invariants at each stage. Alternate writes and cross-reads on one transitional database. Retire the old representation separately when all active dependants are ready. Verify normal reads and writes afterwards.

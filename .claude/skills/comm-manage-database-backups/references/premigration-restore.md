# Prepare and test the protected copy

Before every production migration use the DB's supported mechanism to make a consistent protected copy. Restore it from its own set in isolation. Check revision, critical data and application behavior. Measure recovery time and establish how to preserve writes after the recovery point. If loss is unacceptable and preservation unproved, agree a write pause before starting.

Block production if the protected set is incomplete or a required restore check fails. Rehearse partial migration failure and verify service recovery within the agreed time and later-write loss limits.

---
name: comm-restore-application-data
description: Use when planning, rehearsing or performing application data recovery, including undoing a specific change, selective rollback, restore preview or apply, and checking recovered data or database safeguards.
---

# Restore application data

## Production prerequisite

For a production target, locate the installed `comm-manage-production-rollout`
`SKILL.md` before planning, requesting approval or acting. Reuse its complete
text if already received and its bytes match the installed copy. Otherwise
read the full installed file. Record the installed path and how its text was
obtained. Follow its confirmation procedure. If unavailable or unreadable,
report the gap and stop before changing production.

## Recovery workflow

1. Identify source, recovery point, target, affected data and later writes. Prefer
   targeted restoration when it covers the required scope and preserves other
   changes. Когда восстанавливаешь отдельное изменение, связанные записи либо
   проектируешь, проверяешь или применяешь план команды, прочитай файл
   `harness/common/skills/comm-restore-application-data/references/selective-recovery.md`.
2. Перед репетицией, записью или проверкой восстановления прочитай файл
   `harness/common/skills/comm-restore-application-data/references/restore-checks.md`.
   Rehearse with a consistent copy in an authorized isolated environment.
3. Show exact scope, effects on later writes and rehearsal results. Obtain
   authorization for the target. Check current revisions, require a verified
   copy of the affected current state before writing and stop if scope,
   evidence or authorization changes.
4. Verify the recovered data and application behavior. Report restored scope,
   preserved or lost writes and unresolved checks.

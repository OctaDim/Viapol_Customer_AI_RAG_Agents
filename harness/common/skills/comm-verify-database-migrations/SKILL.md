---
name: comm-verify-database-migrations
description: Use when testing or applying database migrations, checking schema drift or migration history after a branch update, or rehearsing production changes.
---

# Verify database migrations

Resolve the command's database from configuration precedence and match the agreed target. If unclear, stop before applying. Explain the settings, what is unknown and which data or schema objects could change. Get an explicit decision, then recheck the target and access.

After updating a branch that contains migrations, verify dependencies, order and expected endpoints with project tools. Repair revision references and apply every expected step from the new base to the agreed target in isolation.

Когда проверяешь схему, переход между ревизиями, совместимость версий или ветку после обновления основы, прочитай файл `harness/common/skills/comm-verify-database-migrations/references/test-migration.md`.

Когда готовишь или репетируешь production-миграцию, прочитай файл `harness/common/skills/comm-verify-database-migrations/references/production-migration.md`.

Report source and target revisions, tested routes, evidence and any condition blocking deployment. Keep production authorization with the rollout procedure.

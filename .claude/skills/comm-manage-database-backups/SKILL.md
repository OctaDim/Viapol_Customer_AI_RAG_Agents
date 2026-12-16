---
name: comm-manage-database-backups
description: Use when preparing or checking database backups, setting retention or disk thresholds, or protecting pre-migration backups.
---

# Maintain database recovery points

Schedule ordinary copies at distinct recovery points. Record ID, source database, revision and creation time. Give each set its own base and increment files, required transaction logs and metadata, including duplicated files shared with another point. Restore from any complete set while all others are unavailable. Count only complete, integrity-checked ordinary sets.

Retain each pre-migration copy and its entire set indefinitely, outside the ordinary minimum. Preserve it during manual or automatic cleanup, direct deletion requests, policy changes and disk pressure.

Когда согласовываешь хранение, очищаешь копии или проверяешь место перед резервным копированием либо миграцией, прочитай файл `harness/common/skills/comm-manage-database-backups/references/retention-and-space.md`.

Перед подготовкой и проверкой предмиграционной копии прочитай файл `harness/common/skills/comm-manage-database-backups/references/premigration-restore.md`.

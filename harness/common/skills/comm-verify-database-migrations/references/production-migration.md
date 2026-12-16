# Rehearse production changes

Before implementation specify source and target revisions, preserved data and relations, allowed transformations and deletions. Check critical records, values, links and control totals. Block critical loss or irreversible changes without verified recovery.

For existing production use an isolated protected copy of real state with suitable DB versions, extensions, settings and volume. Prevent production connections and effects. Run the release artifact and procedure. Compare before and after, check integrity and reads and writes, and measure duration, locks and disk. Rehearse both versions if they overlap. Repeat affected checks after material changes.

Перед подготовкой предмиграционной копии прочитай файл `harness/common/skills/comm-manage-database-backups/SKILL.md`.

Recheck target, source revision and artifact. Require rehearsal, critical-data checks and successful backup restore. Afterwards check actual revision, integrity, critical data and ordinary flows. Apply rehearsed recovery on divergence.

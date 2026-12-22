---
name: comm-update-git-branch
description: Use when starting the first task on a new working branch, syncing local main before branch creation or around a PR to remote main, catching up after a confirmed merge outside the session, or resuming deferred work.
---

# Update a working branch

Inputs: task, repository/branch, agreed dependencies and authorized update.

1. Before changes read `harness/common/skills/comm-commit-task-stages/references/work-safety.md` and `harness/common/skills/comm-verify-project-facts/references/git-base-state.md`. Verify the target and inspect divergence and both changesets.
2. Перед сверкой `main` в указанных случаях и перед первой задачей на рабочей ветке
   прочитай файл `harness/common/skills/comm-update-git-branch/references/checked-main.md`.
   Перед выбором другого способа сохранения работы прочитай файл `harness/common/skills/comm-update-git-branch/references/methods.md`.
   Agree unresolved choices and incorporate required target changes before resuming work.
3. On conflicts or semantic overlap read `harness/common/skills/comm-update-git-branch/references/conflicts.md`. Stop dependent edits if intent or authority is unclear.
4. Recheck the target; verify combined behavior on the result via comm-test-project-behavior, comm-assess-project-tests and comm-run-project-checks for apps, or comm-validate-harness-instructions for harness.

Если обновлённая ветка содержит миграции БД, перед их проверкой прочитай файл
`harness/common/skills/comm-verify-database-migrations/SKILL.md`.

Report `old=<SHA or unknown>`, `target=<SHA or unknown>`, `result=<SHA or not created>`, preserved work, checks and gaps. Authorizations for remote actions, PR, local mutation during PR and protected harness remain separate.

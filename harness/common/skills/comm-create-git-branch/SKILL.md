---
name: comm-create-git-branch
description: Use when creating a new independent task or feature branch, especially from another unfinished branch or when its base or name is uncertain.
---

# Create a task branch

Inputs: agreed task/outcome, repository and authorized local operation.

1. Перед изменениями прочитай файл `harness/common/skills/comm-commit-task-stages/references/work-safety.md`.
   Прочитай файл `harness/common/skills/comm-verify-project-facts/references/git-base-state.md`
   for remote/integration identity, freshness and checked SHAs.
2. Перед созданием рабочей ветки прочитай файл `harness/common/skills/comm-update-git-branch/references/checked-main.md`
   и подтверди общий SHA локальной `main` и `main` на согласованном remote.
   Это требуется и при прямом указании удалённого SHA. Создай ветку от общего SHA.
   Для отложенной или зависимой работы сначала примени `comm-update-git-branch`.
3. Перед выбором имени или созданием ветки прочитай файл `harness/common/skills/comm-create-git-branch/references/naming.md`.
   Unknown task/outcome, prefix, remote or collision needs the user's answer.
4. После проверки имени и прямо перед созданием ещё раз подтверди общий SHA.
   При продвижении remote повтори сверку. Создай только новую ветку с явным SHA.
   If other state changes or the host prevents creation, stop and report.
   Choose checkout/worktree placement within authority and work-safety limits.
5. Verify exact name, HEAD equals selected SHA, and preserved edits/staging.
   Report task, branch, source SHA and freshness limits.
   Перед первой задачей на новой ветке заново примени `comm-update-git-branch`,
   даже если создание и начало задачи происходят в одном сеансе.

Done: the intended local branch exists on the verified base.
Commit, push, PR, harness execution and publication retain their own gates.

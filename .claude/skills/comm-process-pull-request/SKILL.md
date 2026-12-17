---
name: comm-process-pull-request
description: Use when opening or merging a PR, choosing squash or remote deletion, or following up after a PR merged outside the session.
---

# Process a PR

Confirm repository, head, base and authorized scope.

For an adopted work-branch-to-`main` route, before preparation read
`harness/common/skills/comm-process-pull-request/references/checked-main.md`.
Otherwise before opening show and await one explicit choice:

1. Обычный PR (pull request)
2. PR (pull request) + squash-merge
3. PR (pull request) + squash-merge + удаление remote ветки

Reuse clear approval for this PR and scope. Task approval and green checks
grant no PR/merge.

PR operations and cleanup are local-branch read-only for agents and tools.
Never use `gh pr merge --delete-branch`. Allow user manual deletion.
For a PR to agreed remote `main`, sync separately within authorized scope
before opening, before merging and after confirmed merge, including outside the
session. Before syncing read `harness/common/skills/comm-update-git-branch/references/checked-main.md`.

Перед созданием, правкой или слиянием PR прочитай файл `harness/common/skills/comm-check-publication-data/SKILL.md` и файл `harness/common/skills/comm-commit-task-stages/references/message-transfer.md`. Выполни описанные проверки.
Перед созданием PR или правкой его описания прочитай файл `harness/common/skills/comm-process-pull-request/references/preparation.md`;
перед слиянием в вариантах 2 и 3 прочитай файл `harness/common/skills/comm-process-pull-request/references/merge.md`;
перед удалением в варианте 3 прочитай файл `harness/common/skills/comm-process-pull-request/references/remote-deletion.md`.

Report PR URL, actual stage results, SHAs and gaps. Protected harness and
production require separate permissions.

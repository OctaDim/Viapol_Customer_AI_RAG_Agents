---
name: comm-install-harness
description: Use when installing or moving harness packages, updating a receiving project's harness, or proposing changes to the shared project skeleton.
---

# Install the chosen package mode

Confirm target and existing files. Перед установкой или правкой шаблона прочитай
файл `harness/common/skills/comm-install-harness/references/checks.md`.
Common is mandatory. Refuse project-only.

1. Check authorization and scope. Use common-only for an absent project or
   combined for an existing project, which must stay byte-for-byte identical.
   На стадии публикации рабочих копий прочитай файл
   `harness/common/skills/comm-publish-harness-instructions/SKILL.md`.
2. Перед установкой или запуском тестов прочитай файл
   `harness/common/skills/comm-install-harness/references/testing.md`.
   For transfer or update from this source harness, run only harness tests
   with an explicit pytest target and installation checks.
3. Install full canonical sources, native copies and resources. Check clean
   and existing-project installations, repeat startup in both and run the
   negative checks. Preserve target test configuration and use uv for Python dependencies.
4. При подключении Common Harness к новому проекту прочитай файл
   `harness/common/skills/comm-agree-github-actions-workflow/SKILL.md` для оценки CI.
   Continue the authorized install while the CI decision is pending.

Done: isolated installations work without source-project or author-global
dependencies. Use the portable startup check and approved entrypoints. Verify
resources, links and copy equality, and report Codex and Claude Code discovery
and loading independently for both modes. For startup warnings/errors
use the diagnosis skill. Template changes follow the separate approvals in
`checks.md`.

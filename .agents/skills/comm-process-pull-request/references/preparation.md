# Prepare the PR

Verify repository, head, base and intended commits. Resolve ambiguity with the user.
Перед описанием изменений PR прочитай файл `harness/common/skills/comm-verify-project-facts/references/git-integration.md`.
Describe task changes since the merge base separately from target advancement.
Attribute missing target-only additions to base advancement until the actual
merge delta shows their removal. Judge effects against the merge-time base.
Apply this to revision summaries and limitations.
Preparation includes only necessary ordinary publication to the agreed remote.
Use the project template for problem/result, actual checks with SHA,
environment and evidence, and failed/unrun checks with reasons.
Use `comm-run-project-checks` for application reports,
`comm-validate-harness-instructions` for harness reports and
`comm-protect-harness-evidence` to preserve evidence.
Update the scope and version and verify the saved text.

Immediately before opening a PR to agreed remote `main`, reconfirm both
SHAs match. On target advancement repeat separate sync, reassess intended
commits and rerun affected checks.

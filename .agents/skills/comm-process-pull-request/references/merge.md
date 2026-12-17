# Merge the checked PR

## Перед слиянием

For a PR to agreed remote `main`, finish separate sync before final merge
checks. On target advancement repeat sync and affected checks before merging.

Clear the exact outgoing scope and squash message through
`comm-check-publication-data`. Stop before any merge call on incomplete review.
Recheck repository, PR, head/base names and SHAs, open/non-draft status and
required checks/reviews on expected head or tested integration SHA.
Перед оценкой гонок цели прочитай файл `harness/common/skills/comm-verify-project-facts/references/git-base-state.md`.
`--match-head-commit` protects only the head. Keep all merge gates.

## Подтверждение результата

Require `MERGED`. Verify result SHA on intended integration and actual delta
from its real base. Inspect unexpected changes or loss. Target advancement
does not require tree equality or patch-id/file-list equivalence. On mismatch,
preserve local/remote refs, report and await a decision.
After confirmation, sync agreed remote `main` as a separate operation.

# Fast-forward local main

Run separately from PR operations, during authorized preparation or after confirmed merge. A manually opened PR merged without an active session waits for the first authorized follow-up.

1. Verify the remote main SHA and record local main. Check index, working tree, untracked files and all worktrees for a main checkout.
2. Fast-forward with `git fetch <remote> refs/heads/main:refs/heads/main` without force. Preserve state on divergence, edits or an occupied main.
3. Recheck remote and local SHA; reassess on advancement. Report remote SHA, local SHAs before/after, PR and merge SHA when applicable.

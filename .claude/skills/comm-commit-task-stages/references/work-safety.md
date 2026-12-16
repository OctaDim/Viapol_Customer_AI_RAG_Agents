# Before a Git mutation

Identify repository/worktree, branch/HEAD, intended operation and relevant
staged, unstaged and untracked changes; distinguish owned, foreign and unknown.
Preserve foreign edits and their exact staging, including shared files.
Never stash, commit, reset, clean or move unrelated work to make a clean tree.
Checkpoints retain the commit owner's gates.

Do not overlap an unsafe operation with an active writer to affected files,
index or shared refs. Coordinate completion or authorized isolation; never
stop another writer automatically. Worktrees are optional and share some refs/config.
Unknown ownership or unsafe overlap blocks dependent mutation: explain and wait;
independent reads may continue. Inspect again when relevant state changes.

For a protected-entrypoint migration, commit only the explicitly owned stage and exact files. Stage the approved templates and their working copies only at the authorized publication stage. Never generate a canonical template from the working AGENTS.md or a retired START.md. Verify the installed checker and fresh starts in isolated installations.

## Verify commit file completeness

Inventory task paths with `git status --porcelain=v1 -z --untracked-files=all -- <task-paths>`. Reconcile staged, unstaged and untracked task paths with
the explicit commit set. Include authorized `README.human.md` paths in this
inventory and keep their bodies out of agent context. Programmatic checks
may report paths, errors and results. Record the reason for each task path
left outside the commit.

For every commit, record the full parent SHA, explicit paths and future tree
ID or file modes and blob IDs. Before agreeing paths or running `git add`,
overlay their exact additions, replacements and deletions onto the parent.
For `git commit --only --`, use the selected Git-normalized worktree versions.
Use a parent-seeded temporary index for Git calculations and preserve the real
index, including unrelated staged entries.

From the selected blobs, recursively follow required file links, read
instructions and bundle members. Include request → candidate `SKILL.md` →
nested resources. Resolve relative links from the referring file. Map a
candidate's own installation paths to its exact candidate files, even when
a published copy exists. Use declared paths for other owners. Stop on
ambiguous mappings. Visit each resolved path once, including in cycles.

Read dependencies from the future tree, including unchanged parent blobs.
Worktree-only and unrelated index entries cannot satisfy a dependency.
Report unresolved required paths with reference chains and reasons. Request
all additions outside authorized scope together. An unresolved required
dependency blocks the commit.

When committing the creation of an INBOX request, enumerate its full
Git-bound artifact set, including authorized linked materials and required
dependencies. Keep matching parent blobs as dependencies. After all
applicable checks pass and authority covers the exact set, automatically
stage the selected unstaged versions and untracked files by explicit path.
Commit that set together. Preserve unrelated edits and index entries.
Apply publication-data and evidence protection before staging. Missing
staging alone does not require renewed approval.

Immediately before committing, rebuild and traverse the tree the exact
command will write. Recheck after any change to parent, paths or versions.
Record the checked inputs and blockers or successful result.

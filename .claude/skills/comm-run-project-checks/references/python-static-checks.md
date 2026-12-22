# Ruff and mypy for Python changes

Find the project's Ruff, mypy and test commands, working directory, configuration,
configured targets and environment. Use the project's uv invocation where applicable.
If a required tool or setup is missing, report the gap and agree the necessary
environment change under the existing dependency procedure.

## During development

After each completed Python change, run Ruff on changed files and mypy on affected
modules and relevant callers, using the project's configuration. Use the configured
mypy scope when narrower targets change imports or miss affected callers. Fix
in-scope findings and rerun affected checks. Report pre-existing out-of-scope
findings separately. Limit Ruff autofixes to authorized files. Include the project's
format check when configured.

## Final full suite

On the same stable revision, run Ruff and mypy over their complete configured
targets and run the project's full test suite. Run the independent checks even
if one fails or is unavailable. After code or relevant configuration changes,
repeat the final set. A project aggregate command suffices if its outputs identify
the scope and actual result of each check.

Record command, scope and result separately for Ruff, mypy and tests. A failed
required check fails the overall result. A missing or skipped required check keeps
it incomplete with the reason recorded. Report overall success only after all
required checks pass on that revision.

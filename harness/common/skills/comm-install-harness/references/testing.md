# Tests

## Transfer and update

From the receiving root, run only harness tests and installation checks:

```sh
PYTEST_ADDOPTS= PYTEST_PLUGINS= PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  .venv/bin/python -m pytest -c harness/common/testing/pytest.ini \
  --confcutdir=harness/common/testing harness/common/testing/tests
```

Exclude receiving app and project tests, including `harness/project`. Keep its
pytest config intact. Never use `.`, the root, or the full runner for transfer.
In a fixture with all three test groups, add `--collect-only -q` to check node IDs,
then run the command to confirm only the harness tests execute.

Check first and repeat startup in clean common-only and with an existing
`harness/project`. Verify that the existing project's file set and bytes stay
unchanged, and working instructions match the canon. Observe discovery and
loading in real sessions for each client and scenario.

Report separately:

- **Harness tests** — command, scope, exit, passed/failed/skipped counts.
- **Codex** — version, command, status and observed result per mode and start.
- **Claude Code** — the same fields from its own sessions.

Set each client's status from its own results: «пройдено», «не пройдено» or
«не проверено». Explain skips. Collection alone does not count as a pass.

## Environment and general project testing

Python 3.9+. Reuse `.venv` and sync as needed. Startup needs no test dependencies.

```sh
uv venv .venv
uv pip sync --python .venv/bin/python harness/common/testing/requirements.lock
```

Для общего прогона, выбора целей и проверки зависимостей или покрытия
прочитай файл `harness/common/docs/2026-10-06-run-tests.md`.
До полного прогона изменённого Python-кода прочитай файл
`harness/common/skills/comm-run-project-checks/references/python-static-checks.md`.

For whole-project tasks use `.venv/bin/python -m pytest .` or
`.venv/bin/python harness/common/scripts/run_tests.py`. Merge root scope,
both inbox ignores and import mode into active config without shadowing it.
Keep app plugins enabled. Justify extra exclusions. For a target use
`-c CONFIG TARGET` as needed. Report actual scope, exit and gaps.

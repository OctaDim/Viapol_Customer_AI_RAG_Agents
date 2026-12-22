---
name: comm-release-main-by-tag
description: Use when preparing or verifying an annotated-tag release to staging or production on the checked main route.
---

# Выпустить проверенный SHA main по тегу

Входы — согласованный remote, целевой SHA удалённой `main`, проектные проверки, среда и маршрут выпуска.

1. Уточни точный SHA. Предложи только staging либо staging с выпуском в production. Перед подготовкой тега, сверкой CI или ручного выпуска прочитай файл `harness/common/skills/comm-release-main-by-tag/references/release.md`.
2. Перед отправкой тега получи явное поручение на маршрут и SHA. Для production сначала прочитай файл `harness/common/skills/comm-manage-production-rollout/SKILL.md` и получи отдельное подтверждение выкладки до её триггера. Перед внешним действием прочитай файл `harness/common/skills/comm-check-publication-data/SKILL.md` и проверь материалы.
3. Подтверди фактический запуск и прохождение обязательных этапов для того же артефакта. Отдельно укажи запуск, доставку и проверку поведения.

Результат — тег, SHA, ссылки на прогоны, подтверждённая среда и артефакт либо отчёт о блокере.

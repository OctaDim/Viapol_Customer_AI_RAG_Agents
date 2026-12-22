---
name: comm-publish-checked-work-branches
description: Use when preparing a feature branch, pushing a checked SHA, or verifying a published PR head on an agreed direct-to-main route.
---

# Проверить и опубликовать рабочую ветку

Входы — явно согласованный маршрут, remote, фича, рабочая ветка и обязательные проверки проекта.

1. Перед созданием ветки прочитай файл `harness/common/skills/comm-create-git-branch/SKILL.md`. На каждую фичу нужна короткоживущая ветка от подтверждённого SHA удалённой `main`. Проверь чистоту исходной копии, включая индекс и неотслеживаемые файлы. При правках остановись и сохрани их. Локальная `main` подходит только при совпадении SHA. Ручная ветка проходит те же проверки.
2. Для проверок прочитай файл `harness/common/skills/comm-run-project-checks/SKILL.md`. После каждого законченного изменения запускай точечные проверки.
3. Перед push и перед открытием PR прочитай файл `harness/common/skills/comm-publish-checked-work-branches/references/preparation.md`. Выполни общий цикл и получи допуск для конкретного действия. Для открытия PR следуй `comm-process-pull-request`.

Результат — точный опубликованный SHA, проверенный опубликованный head для PR или отчёт о блокере.

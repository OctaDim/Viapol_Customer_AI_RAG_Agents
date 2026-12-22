---
name: comm-agree-github-actions-workflow
description: Use when assessing, proposing, or changing a project's GitHub Actions CI, including onboarding a new project to Common Harness.
---

# Согласуй CI проекта

Сверь workflow, правила веток, штатные команды и покрытие обязательных сценариев. Переиспользуй подходящие workflow и jobs. Предлагай изменения для подтверждённых пробелов. Зафиксируй решение, если GitHub Actions не нужен. Продолжай согласованную установку Common Harness независимо от решения по CI.

Перед предложением workflow или проверкой его результатов прочитай файл `harness/common/skills/comm-agree-github-actions-workflow/references/proposal.md`. Согласуй workflow, среду и события до изменений. Проверь разрешения на пилот, репозиторий, настройки GitHub и пробную выкладку. Используй согласованную среду для штатных событий. Для диагностики уточни цель и объём и дождись явного подтверждения.

Фиксируй проверяемую ревизию и результаты. Когда CI блокирует слияние, подтверди фактическое действие защиты. Операции с PR и production выполняй по процедурам `comm-process-pull-request` и `comm-manage-production-rollout` в пределах их разрешений.

Результат — записанное решение проекта и границы согласованного workflow. Результаты прогона и открытые условия связаны с SHA и средой.

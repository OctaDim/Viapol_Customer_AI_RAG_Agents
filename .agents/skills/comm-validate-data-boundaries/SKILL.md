---
name: comm-validate-data-boundaries
description: Use when designing or changing data flows, validating requests and responses, replacing an imported dataset, acting on parser or LLM output, or comparing their runs.
---

# Входящие и исходящие данные

Для затронутых потоков зафиксируй контракт, модель Pydantic и точку проверки. В модели задай типы, обязательность, допустимые значения и ограничения. Явно задай строгие типы и структуру, если их требует контракт. Проверяй вход и результаты парсеров, агентов и моделей до прикладного использования, а фактический исходящий результат — до передачи. При ошибке останови зависимое действие или отправку и обработай ошибку по контракту.

Неясный способ применения Pydantic, ограничение или исключение согласуй до затронутой реализации. Зафиксируй вопрос и ответ в документах выбранного маршрута и проверь реализацию по согласованному решению. Если Pydantic недоступен в затронутой среде, перед согласованием прочитай файл `harness/common/skills/comm-validate-data-boundaries/references/platform-validator.md`.

Через штатные входы проверь корректный поток, пропуск обязательного поля, неверный тип и нарушение ограничения на входе, а также ошибку на выходе. Для строгого контракта проверь отказ на применимых нарушениях, включая лишнее поле и строку вместо числа.

- При полном импорте с заменой прочитай файл `harness/common/skills/comm-validate-data-boundaries/references/full-import.md`.
- Перед действием по извлечённым значениям прочитай файл `harness/common/skills/comm-validate-data-boundaries/references/extracted-values.md`.
- При сравнении прогонов парсера или модели прочитай файл `harness/common/skills/comm-validate-data-boundaries/references/comparable-runs.md`.

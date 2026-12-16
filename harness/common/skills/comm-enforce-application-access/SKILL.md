---
name: comm-enforce-application-access
description: Use when designing or reviewing consent records, per-user quotas, browser CSRF protection, access-denial responses, record or archive permissions, or document parser resource access.
---

# Проверка прикладного доступа

Определи применимые операции, чьё действие или право система проверяет, основу проверки и разрешённый результат. Проводи проверку до записи подтверждения, учёта персонального лимита, изменения данных, чтения записи или получения ресурса. Зафиксируй поведение при отказе в контракте проекта.

- Для подтверждения от имени человека или раздельных лимитов прочитай файл `harness/common/skills/comm-enforce-application-access/references/participants.md`.
- Для запросов браузера с автоматически прилагаемыми учётными данными или разных причин отказа в API и клиенте прочитай файл `harness/common/skills/comm-enforce-application-access/references/browser-and-denials.md`.
- Для прав чтения записей, доступа к хранилищу и архиву или разбора входящих документов с внешними ссылками прочитай файл `harness/common/skills/comm-enforce-application-access/references/data-and-documents.md`.

В штатных точках входа подтверди допустимое действие и безопасный отказ. После отказа проверь затронутое состояние и фактический вывод. Сообщи результат, недостающий контракт и сценарии, которые не удалось проверить.

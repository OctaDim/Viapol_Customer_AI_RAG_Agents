---
name: comm-design-application-data-audit
description: Use when designing or verifying audit trails for application data changes, including one-off fixes, rollbacks, and correlated audit records.
---

# Audit application data changes

Agree auditable events, required evidence, retention and failure behavior in the project contract. Cover normal UI and API operations, background jobs, imports and one-off agent fixes. Reuse sufficient existing history and fill only confirmed gaps.

Когда определяешь состав или способ записи аудита, проверяешь сбой записи либо готовишь разовую правку, прочитай файл `harness/common/skills/comm-design-application-data-audit/references/record-changes.md`.

Когда требуется восстановить начальное состояние, связать исправление или откат с исходным событием либо сверить несколько представлений аудита, прочитай файл `harness/common/skills/comm-design-application-data-audit/references/verify-history.md`.

Verify through ordinary entry points and compare audit evidence with persisted data. Treat missing or unlinked required evidence as incomplete audit and apply the contract's failure behavior. Report observed results and unresolved decisions.

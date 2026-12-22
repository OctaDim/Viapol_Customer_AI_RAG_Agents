---
name: comm-design-offline-sync
description: Use when designing or checking offline app behavior, durable queued actions, conflicts, and synchronization after reconnecting.
---

# Design and verify offline behavior

Define the permitted local data and actions, server-only actions, response deadline, and user-visible states in the project contract. Use the contract for access, retention and any operator decisions. Resolve missing behavior before implementing the affected path.

Когда проектируешь или проверяешь отображение без связи либо сохранение разрешённых действий, прочитай файл `harness/common/skills/comm-design-offline-sync/references/offline-behavior.md`.

Когда проектируешь или проверяешь синхронизацию, конфликты, новые действия во время синхронизации или зависимости, прочитай файл `harness/common/skills/comm-design-offline-sync/references/sync-queue.md`.

Verify the affected scenarios through ordinary entry points. Compare local queue, server state and visible outcome across loss and recovery. Report observed results and unresolved decisions.

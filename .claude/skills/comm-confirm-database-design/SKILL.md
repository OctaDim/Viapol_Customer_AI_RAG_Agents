---
name: comm-confirm-database-design
description: Use when designing SQL schemas, startup, migrations, queries, transactions or sessions, agreeing field storage or empty-value searches, or choosing how to implement automatic changes to application data, including requested DB triggers.
---

# Agree database design

1. Inspect stack, schema, migration history, startup, owners and approvals
   read-only. Respect read-only references.
2. Прочитай файл `harness/common/skills/comm-confirm-database-design/references/choices.md`.
   Use the automatic changes section when choosing how to automate data changes.
   Check applicable SQL schema/initialization, query and resource choices
   independently. For any DB, check field storage and empty-value decisions
   when relevant. Record each approval and source or mark OPEN. Preserve
   approval scopes and delegated details.
3. For an OPEN choice recommend an approach and obtain explicit agreement.
   Compare all three alternatives for each applicable OPEN SQL block. A request
   to choose autonomously calls for a recommendation. Until approval, keep work
   read-only and defer dependent plans, specifications, code and decision records.
4. Run applicable checks. Save decisions, scope, reasons, exceptions, delegations
   and questions where authorized. Flag blocked recording; honor approvals for
   other work.
5. Reopen material changes or new decisions only. Clarify ambiguous answers.
   Elapsed time, urgency, UI defaults and code do not establish approval.

Done when applicable decisions cover the work, checks are accounted for and
records are saved or pending permission. Deployment, production access and
protected-harness writes require their own authorization.

# Acceptance matrix for migrated behavior

Pin the source revision and the revision of any conflicting implementation. Observe behavior through ordinary entry points. Record the chosen behavior and link the approved decision for each conflict. Common revisions can appear above the matrix.

For each scenario record the source observation and its evidence, the preserved or approved changed result, and the target check, environment and status. Link the actual check or run. Source checks establish source behavior. A target status requires a check of the target implementation in the named environment. Leave unrun target acceptance pending.

Example: web scheduler, source legacy-r1, alternate backup-r1. IDs stand for checks and decisions.

| Scenario and observed source result | Target contract | Target check | Environment and status |
| --- | --- | --- | --- |
| S1: saved entry appears in list | Preserve list entry with chosen date | T1: submit and reopen list | Local browser, passed |
| S2/S3: source asks for date and time, alternate asks for date | D1: new entries accept and store date only | T2: submit and inspect stored fields | Test installation, passed |
| S4: source entry displays stored time 09:30 | Preserve that time on old records | T3: migrate source fixture and open entry | Migration fixture, passed |
| S5: calendar entry reappears after sign-in | Preserve the same result | T4: create from calendar and sign in again | Target installation, pending |

Check sensitivity by keeping S2 green and making the new form ask for time. T2 fails and the target status records the failure.

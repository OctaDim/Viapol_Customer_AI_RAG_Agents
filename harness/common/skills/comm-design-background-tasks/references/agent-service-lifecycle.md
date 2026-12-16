# Job lifecycle in long-running agent services

Use the contract's stable job ID. Verify status and effects through normal interfaces.

## Accept and report a job

- Delay saving, start and delivery separately. Distinguish receipt, accepted/queued, running, completed/delivery pending, and delivered. Acknowledge only after saving a restartable job.
- Restart after acceptance and before execution. Process the saved job normally.
- Fail saving. Return the contractual error or refusal with no accepted or running job.
- Repeat the same ID while queued, running, completed/delivery pending, and delivered. Return current status each time. Verify one job and execution.

## Prepare for maintenance

Define maintenance intake, queuing and running behavior. Preserve accepted jobs and stop launches before interruption.

- Keep an awaiting job queued. Restart after the active job finishes or pauses safely with resumption supported. Check readiness before processing resumes.
- If neither is possible in time, postpone maintenance, report why and keep running the job.

## Reconcile after an interruption or loss of contact

Reconcile by ID with the worker or durable records. Reuse confirmed completed results.

- Lose contact and rediscover a running attempt. Observe it without relaunching.
- Confirm interruption. Resume at a verified checkpoint without repeating effects. Restart only under contractual safe replay guarantees.
- Make both sources inconclusive. Retain unknown status and apply the safe retry policy. Verify zero new attempts without safe replay.

## Deliver the saved result

Save results before sending. Track execution and delivery independently. Retrieve results without re-execution.

- Retry the same result after send failure or restart under the safe retry policy. Test both together. Verify one execution and mark delivered after contractual confirmation.
- If cancellation is supported, define its effect on pending delivery. Cancel after execution and before delivery. Verify completed status and contractual result handling.

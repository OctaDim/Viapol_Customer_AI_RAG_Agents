# Record changes and handle audit failure

Record the object, actual change, time and actor or process. Distinguish initiator and executor when required. Keep old and new values only when needed and permitted. For secrets record the fact and kind of change without either value.

Reuse history that meets the contract and unambiguously identifies affected objects. For a one-off fix use the ordinary audited path when suitable, or record equivalent evidence. Include the task reference. A bulk entry suffices if each changed object and its change can be reconstructed. Compare with persisted data and exclude unchanged objects.

Confirm success only after saving the audit record or its durable, restartable input. Apply the contract on failure and distinguish failed attempts if recorded. Test an ordinary change, a one-off fix, reuse without duplicates, and failed audit storage. For deferred recording, restart and verify completion without duplicates.

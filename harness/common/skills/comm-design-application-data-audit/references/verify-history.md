# Verify event history

If the contract requires history from creation, reuse sufficient ordinary history or record creation and the actual permitted initial values. Record only the fact and kind of a secret change. Create and edit an object, then compare both reconstructed values with the values persisted at each step.

Preserve earlier events within retention and data protection limits. Record a correction or rollback separately and link it to the original by stable event ID. Verify the original survives, the new event identifies the actor and actual change, and the resulting state matches it.

Use a shared stable event ID for each change across required audit views. Make two changes to one object and correlate every required record separately for each event. Remove the second event from one view in the test and verify that its audit is incomplete even when the first event is present. Apply the contract's failure behavior.

# Offline display and durable actions

By the contract deadline on delay or loss, show an allowed local copy as last confirmed, with freshness unverified, or show unknown if absent. Enable only permitted offline actions. Handle explicit denial under access rules. On a successful recovery response refresh data and clear the freshness marker.

Before acknowledging an action, durably save its payload, stable ID, original user and object. Show pending after successful storage. Report a failed save as unconfirmed. Preserve attribution across account and object switches and follow contract visibility and logout retention rules.

Test with and without a copy, denial, successful refresh, offline restart, separate account and object switches including outbound attribution, and failed storage.

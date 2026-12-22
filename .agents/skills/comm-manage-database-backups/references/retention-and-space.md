# Retention and disk capacity

Agree ordinary expiration, storage cap, minimum free space and minimum usable copies with the user. Record them in configuration. Keep at least two suitable ordinary sets. Delete expired ordinary sets whole, oldest first, preserving the configured minimum and the newest usable sets when all have expired. Warn if allowed cleanup cannot free enough space. Preserve pre-migration sets under every condition.

Agree warning thresholds for database and backup disks. The application monitors free space and warns while action is still possible. Before backup or migration separately budget for copy size, database growth, temporary files and logs. State affected disk, free space and risk before starting. Block on insufficient capacity.

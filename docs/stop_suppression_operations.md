# STOP suppression storage operations

## Storage contract

The application stores STOP suppression in a separate SQLite file configured by `STOP_DB`. By default it is `${DB}.stops.sqlite3` (`ndr-stops.sqlite3` when `DB=:memory:`). It is independent of the main conversation database and is used before a STOP can trigger any TMS request. Conversation-to-AWB mappings are backfilled at startup from the primary database and saved for new conversations.

The store has separate fixed limits of 100,000 conversation mappings, 100,000 AWB suppression records, and 100,000 unmapped conversation blocks. AWB lookups use the shared trimmed, Unicode-casefolded identity while original values remain available in primary conversation data. It does not automatically delete opt-outs. Capacity writes a persistent global fail-closed marker; storage errors also attempt to create a generic `<STOP_DB>.lockout` marker. If a STOP request cannot write either the STOP store or marker, the app records a global recovery lockout plus the identified canonical AWB and conversation ID in the primary SQLite database. If identification fails, it records an unidentified case. Startup and readiness refuse service while that primary lockout is set. These mechanisms use existing local files and add no paid service.

Run exactly one application worker. AWB locks are process-local and reference-counted; two worker processes do not share them and may execute conflicting TMS mutations concurrently. Do not increase worker count unless a shared coordination mechanism is implemented and reviewed. The repository Docker command selects one worker; the deployed count has not been verified.

Durability across process restart requires a persistent filesystem. Durability across container replacement requires `STOP_DB` to point to an attached persistent mount. The default path follows `DB`, so when `DB` is on a persistent mount the sidecar is alongside it; verify this configuration in the actual host. Ephemeral hosting cannot guarantee STOP retention across replacement.

## Recovery after storage failure

1. Keep customer automation, polling, reminders, and evaluation traffic disabled while investigating. Do not restart repeatedly or clear the sidecar to make readiness pass.
2. An authorized operator checks the `STOP_DB` mount, free space, ownership/permissions, and whether the primary and suppression paths are separate. Never expose file contents in support tickets or logs. If a lockout marker exists, do not delete it until the underlying storage and all affected STOP cases have been reconciled.
3. If the file is damaged, preserve it for incident review. Restore a known-good backup to a separate file while the application is stopped. A live SQLite file must be copied with SQLite's backup API, not a raw filesystem copy.
4. Run SQLite integrity validation against the restored copy, confirm the expected schema and that the persistent mount is attached, then set restrictive file permissions and configure `STOP_DB` to that file.
5. If any STOP request received a 503 while durable suppression was unavailable, treat that affected shipment as still opted out. Review every case in the primary `stop_recovery_cases` table for the active `stop_recovery_episodes.episode_id`. Identify unknown cases from an approved source; record each affected AWB in the restored sidecar and verify its conversation mapping. A recovery episode is created on each new global lockout. Case records and operator evidence carry that episode ID, so evidence from a previous cleared episode cannot be reused. For each identified case, an authorized offline maintenance tool must call the internal reconciliation method with `STOP_RECOVERY_OPERATOR_ID`, `STOP_RECOVERY_OPERATOR_TOKEN`, a supported action (`suppression_recorded`, `suppression_verified`, or `case_reconstructed`), and a durable ticket/evidence reference. The operator ID, action, evidence reference, episode, and timestamp are stored in `stop_recovery_reconciliations`. This is operator attestation, not independent proof that the sidecar or TMS was correct. Clearing additionally requires an authorized operator and a clearance reference, and is rejected until every case in the active episode has valid evidence. An unidentified case cannot be reconciled. There is no public recovery endpoint; do not expose a database write route to customers. Legacy v5 recovery evidence is retained for audit but is not trusted by v6; old active recovery cases remain blocked and require fresh review. The v6-to-v7 migration also preserves old SQLite timestamps as untrusted legacy text because SQLite `REAL` affinity erased whether an earlier value was a boolean or numeric string. Such episodes and reconciliations cannot pass readiness or clearance validation automatically and require an operator-led recovery plan; do not rewrite their timestamps to make them pass. The v7-to-v8 migration backfills NFC-normalized AWB identities and records newly equivalent source strings as collisions. Remove the sidecar lockout marker only while stopped and after all affected cases are reconciled. If completeness is uncertain, leave automation disabled.
6. Restart the service, verify database readiness and suppression-store startup, then re-enable polling and customer automation only after an operator confirms the suppression records are available.

Do not delete STOP entries as routine cleanup. Any retention or removal process requires an approved policy and a separately reviewed administrative tool.

## Evidence limits

The primary lockout, recovery episodes and cases, sidecar, and marker are local SQLite/filesystem state. Readiness and startup remain blocked if recovery evidence is incomplete even when the global flag is unexpectedly clear. If sidecar and marker writes fail but the primary DB remains writable, its episode and case survive restart. If all three writes fail, no local system can preserve STOP knowledge across process and machine loss; no restart-safe claim is possible. The running process fails closed, but automation must remain disabled and affected cases must be reconstructed from an approved external operational source before recovery. Tests do not verify disk attachment, backup automation, container replacement behavior, or production filesystem durability. Alias validation resolves canonical paths and checks filesystem identity for existing paths; a residual time-of-check/time-of-use race remains if paths are replaced between validation and SQLite opening. Recovery operator environment variables do not provide an online administrative interface; they enable only the internal audited maintenance path.

## Identity collision and legacy recovery review

Ingestion and customer mutation paths use the same canonical AWB lock. Lock order is ingestion NDR de-duplication lock then AWB lock; customer paths use conversation lock then AWB lock. No path acquires an earlier lock while holding the AWB lock. If primary-database collision persistence fails, the app stores the canonical AWB, original AWB spellings, and source references in `awb_ambiguities` in the STOP sidecar. The marker is read at startup and checked before automated mutations. An operator may resolve it only through the authenticated offline utility after checking the source records and supplying the configured operator identity/token, durable evidence reference, and reason:

```powershell
python scripts/review_legacy_recovery.py resolve-ambiguity --stop-db C:\path\to\stops.sqlite3 --awb AWB-123 --evidence INC-124 --reason "Compared both approved source records"
```

That command writes an audit row to `awb_ambiguity_resolutions` before deleting the active marker in the same sidecar transaction. If a primary collision row exists, clearing the sidecar marker does not unblock the AWB; the primary collision remains authoritative. Do not remove these records manually. If ambiguity-marker persistence fails, the app attempts a global fail-closed sidecar state and filesystem marker. After investigating the cause and affected cases, an authorized operator can resolve the exact active sidecar generation using the steps below.

Each global sidecar lockout has a durable generation. The sidecar database is authoritative for the active generation; the filesystem marker is a second fail-closed signal. The application commits the new generation and trigger audit before starting marker synchronization. If the process exits after that commit, startup repairs the marker using that exact database generation. A marker creation or replacement failure does not roll back the committed lockout: the database retains the active generation with pending or mismatch status and readiness remains blocked. If the SQLite transaction fails normally, the application attempts the filesystem marker fallback. If the process is forcibly terminated before the first SQLite commit, or both the transaction and marker fallback fail, no durable lockout is guaranteed; the fallback cannot run after hard process termination. Keep automation stopped and reconstruct affected cases from approved records when persistence is uncertain. Before resolving, obtain the exact active generation with the offline utility:

```powershell
python scripts/review_legacy_recovery.py sidecar-lockout-generation --stop-db C:\path\to\stops.sqlite3
```

Then resolve only that generation:

```powershell
python scripts/review_legacy_recovery.py resolve-sidecar-lockout --stop-db C:\path\to\stops.sqlite3 --generation GENERATION_ID --evidence INC-125 --reason "Reviewed affected cases and restored sidecar integrity"
```

Resolution compares the supplied generation against the active database generation while holding a SQLite write transaction. It checks and removes only a matching marker under that same transaction; concurrent lockout triggers wait and receive a new generation afterward. Generation candidates are checked against historical audit rows inside the write transaction. A stale generation or mismatched marker is audited and rejected. If the database says a generation is active but its marker is missing, startup and readiness remain blocked; startup may recreate the marker for that exact database generation. An authenticated operator can resolve the exact generation after reviewing the missing-marker condition, and the audit records that decision. For an unexpected or malformed marker, use `repair-sidecar-lockout-marker` with the exact active generation, operator credentials, evidence reference, and reason. Repair does not clear the lockout; resolve it separately after the marker matches. A marker left after the database has recorded a clear is treated as an orphan, audited, and converted to a new lockout with a fresh generation rather than reusing the old ID. Repeating an identical successful resolution is idempotent. Restart the service and verify readiness. If both primary collision persistence and every sidecar/filesystem lockout mechanism fail, the current process globally blocks automation, but restart protection is impossible if all local persistence is lost. Do not resume service without reconstructing affected cases from approved records.

For a mismatched or malformed marker, the authenticated repair command is:

```powershell
python scripts/review_legacy_recovery.py repair-sidecar-lockout-marker --stop-db C:\path\to\stops.sqlite3 --generation GENERATION_ID --evidence INC-126 --reason "Reviewed marker and active sidecar generation"
```

The marker generation format is exactly 32 lowercase hexadecimal characters (the application's UUID-hex format). The utility rejects any other generation string. Store the sidecar and marker on persistent storage, preserve their backups together, and do not manually edit or delete either one.

The v6-to-v7 timestamp migration keeps old timestamp values as `legacy-v6:<SQLite type>:<old value>` and never treats them as trusted. Review is offline and has no public HTTP endpoint. Stop automated traffic, make a verified backup, set `STOP_RECOVERY_OPERATOR_ID` and a random `STOP_RECOVERY_OPERATOR_TOKEN` of at least 32 characters, and use the explicit primary database path. For each case, record a separate evidence reference, reason, and decision:

```powershell
python scripts/review_legacy_recovery.py review-case --db C:\path\to\primary.sqlite3 --episode EPISODE_ID --case CASE_ID --decision historically_cleared --evidence INC-123 --reason "Reviewed the approved historical record"
```

Use `--decision unresolved` when the historical case still needs recovery. Repeat `review-case` for every case in the episode. Partial reviews remain not-ready. Once every case has the same explicit decision, record an episode-level attestation:

```powershell
python scripts/review_legacy_recovery.py finalize-episode --db C:\path\to\primary.sqlite3 --episode EPISODE_ID --decision historically_cleared --evidence INC-123 --reason "Operator attests all case reviews are complete"
```

For an `unresolved` decision, finalization preserves the legacy episode and creates a linked fresh episode with trusted new timestamps and copied cases. It remains locked until each new case is reconciled through the authenticated recovery methods and the new episode is cleared. Invalid or unidentified historical identifiers remain blocked. Repeating an identical case review or episode finalization is idempotent; conflicting repeat evidence is rejected. A `historically_cleared` decision records attestation without rewriting legacy timestamps or deleting prior evidence. Operator attestation documents a human review; it is not independent provider/TMS verification. Keep the backup and evidence references under the applicable retention policy.

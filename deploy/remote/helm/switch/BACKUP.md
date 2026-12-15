# Backing up Switch

This chart **does not ship backup jobs**, by design. A backup that writes to a
PersistentVolume on the same cluster shares the storage backend it is meant to
protect, and every serious Kubernetes environment already has stronger, portable
primitives: CSI **VolumeSnapshots**, managed-database backups, and cluster-wide
tools like **Velero**. Use those. This doc says what to back up and how.

## What to back up (and why)

| Data | Where | Why it matters |
|------|-------|----------------|
| **Postgres** | PVC `<release>-postgresql-data` (managed mode) or your external DB | Everything: rooms, messages, attachments, accounts, inline skill files, and the retained `mattermost` database of an install that once deployed it. **This is the single most important thing to back up.** |
| **Skill blobs (if S3 enabled)** | Your `switchCore.skills.storage.s3.bucket` (under `s3.prefix`) | Skill file contents when `switchCore.skills.storage.mode` is `s3` (or during migration). Postgres only holds the metadata and SHA-256 digest for `storage='s3'` rows. |
| Retained Mattermost files | PVC `<release>-mattermost-data` | Only on an install upgraded from a release that deployed Mattermost; nothing mounts it now. See the chart README. |

`<release>` is your Helm release name (`kubectl get pvc` to see the real names).

## Option 1 — CSI VolumeSnapshots (recommended)

If your cluster has a CSI driver with snapshot support (EKS/GKE/AKS and most
managed clusters do) and the external-snapshotter installed, snapshot the PVCs
directly. This is point-in-time and consistent, and does not fight the
ReadWriteOnce mount. See `samples/volumesnapshot.example.yaml`.

Automate snapshots on a schedule with a tool like
[snapscheduler](https://backube.github.io/snapscheduler/) or Velero.

## Option 2 — Postgres logical dumps

Portable and cluster-independent. Run against the DB (bundled or external):

```sh
kubectl exec -it <release>-postgresql-0 -- \
  pg_dumpall -U postgres | gzip > switch-$(date +%F).sql.gz
```

Managed Postgres (RDS / Cloud SQL / Azure): prefer the provider's automated
backups / PITR.

## Option 3 — Velero (cluster-wide)

[Velero](https://velero.io/) backs up Kubernetes resources **and** PVs (via CSI
snapshots or restic/kopia file backup) to object storage, and restores them —
the most complete DR story. Back up this release's namespace on a schedule.

## S3 skill blob bucket (when S3 storage is enabled)

If `switchCore.skills.storage.mode` is `s3`, Postgres backups alone do not
contain the bytes of `storage='s3'` rows:

- Enable **bucket versioning** on the skills bucket so accidental deletes or
  point-in-time Postgres restores can recover objects that were deleted after
  the database snapshot.
- Add a **lifecycle rule to expire noncurrent versions** (and expired object
  delete markers) after your recovery window (for example 7–30 days).
- **Retention note:** while versioning is on, deleted skill files (including
  organization/workspace purges) remain in noncurrent versions until that
  noncurrent expiry window passes. Choose the expiry window to match your
  backup retention and data-deletion commitments.

## Restore sketch

1. Restore/attach the PVs (from VolumeSnapshot or Velero) **before** installing,
   or install with persistence pointing at the restored volumes.
2. For a Postgres logical dump: `gunzip -c dump.sql.gz | psql -U postgres`.
3. Keep `clientIdentity.serverName` **identical** to the original — every
   client id embeds it, so changing it orphans all accounts even with the data
   restored.
4. If S3 skill storage is enabled, verify every `storage='s3'` row against the
   bucket before opening traffic:
   ```sh
   kubectl exec deploy/<release>-switch-core -- switch-skill-storage verify --deep
   ```
   A non-zero exit lists missing or corrupt objects and the skills/agents they
   affect; restore any missing object versions from the bucket's version history
   before serving.

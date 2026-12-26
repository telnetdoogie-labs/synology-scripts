# Convert a Hyper Backup Cloud Backup into a Hyper Backup Vault Backup

[hbk_convert.py](./hbk_convert.py), [hbk_round.sh](./hbk_round.sh), [hbk_repair.py](./hbk_repair.py), [hbk_targetinfo.py](./hbk_targetinfo.py), [hbk_removed.py](./hbk_removed.py)

These scripts turn a Hyper Backup backup made to a cloud service (Dropbox, for example) into one that Hyper Backup Vault can host, keeping its version history. Once converted, the source NAS relinks to it as a **Remote NAS device** task and keeps backing up into the same chain.

Hyper Backup can't do this itself. A cloud backup downloaded to a NAS (with `rclone`, for example) is in a different format (`bkpType=cloud`, `formatType=cloud_image`), so Vault doesn't list it and the relink wizard shows "No directories available".

> [!WARNING]
> This is reverse engineered and not supported by Synology. It was used on two real backups (about 100 GB with about 1,300 versions, and about 900 GB with about 1,370 versions) with Hyper Backup and Hyper Backup Vault 4.2.2-4262 on DSM 7. `hbk_repair.py` with `--cands` and `--free-missing` was also used on one backup with 4.3.0-4324. Other versions may differ.
>
> Keep the downloaded original (`_cloud_original/NAME.hbk`) until the converted backup has passed an integrity check, completed backups, and rotated (deleted) at least one old version.

## Requirements

- Hyper Backup Vault on the NAS that stores the backup (the target NAS)
- The shared folder for the backup on a **Btrfs** volume. Each build is a reflink clone, which takes almost no space.
- DSM's built-in `python3`
- A small **native reference backup** in the same shared folder, named `NAME_Test.hbk`. Create it with a normal Hyper Backup task from the source NAS to the target's Vault (a tiny folder is enough) and run it once. The scripts copy a few native-only files from it.
- An SSH login on both NASes with `sudo`

`NAME` below is the backup's folder name without `.hbk`, for example `MyNAS` for `MyNAS.hbk`.

## The scripts

| Script | What it does |
| --- | --- |
| `hbk_convert.py` | The converter: `verify` (hash-check the download), `selftest` (prove the Guard generator on the reference) and `build` (make a converted copy). Only ever reads the original. |
| `hbk_round.sh` | Drives the rounds: `prep`, `build`, `save`. Keeps every result, never deletes anything, and moves replaced builds to `_old`. |
| `hbk_repair.py` | Repairs a converted backup in place: applies one check's count corrections, removes file versions whose data is gone, adds missing candidates, and frees index entries that point at a missing bucket. Report-only unless given `--apply`. Needs `hbk_convert.py` in the same folder. |
| `hbk_targetinfo.py` | Shows the target's status row, or resets it to `ready` after a failed check (`--ready`). |
| `hbk_removed.py` | Read-only report of the file versions the conversion removed: per share, how many, which versions and dates, and sizes. |

## Conversion

Copy the scripts to your home folder on the target NAS. Put the downloaded backup in the shared folder as `NAME.hbk`.

1. **Prepare (once).** Moves the download to `_cloud_original/NAME.hbk`, checks the converter against the reference, then checks every file against the hashes the cloud backup stored. Both results must say `PASS`.

   ```
   NAME=MyNAS bash ~/hbk_round.sh prep
   ```

2. **Build.** Applies every saved round of corrections, swaps the new build in, and restarts Vault. It must end with `Swapped in`.

   ```
   NAME=MyNAS bash ~/hbk_round.sh build
   ```

3. **Relink (first round only).** On the source NAS, in Hyper Backup: create a data backup task, choose **Remote NAS device**, pick the target NAS, choose to relink an existing task, and select `NAME.hbk`.

4. **Clear the Restore Only lock (before every check).** A failed integrity check puts the source NAS's task into **Restore Only**, which disables the check. On the source NAS:

   ```
   sudo synopkg stop HyperBackup
   sudo cp /var/packages/HyperBackup/var/config/task_state.conf /var/packages/HyperBackup/var/config/task_state.conf.bak
   sudo sed -i 's/^state="RestoreOnly"/state="Backupable"/' /var/packages/HyperBackup/var/config/task_state.conf
   sudo cat /var/packages/HyperBackup/var/config/task_state.conf
   sudo synopkg start HyperBackup
   ```

   This changes every task in Restore Only on that NAS, so check the output.

5. **Check.** On the source NAS, run **Check backup integrity** on the task.

6. **Save.** On the target NAS. On failure, this keeps the check's corrections as the next round.

   ```
   NAME=MyNAS bash ~/hbk_round.sh save
   ```

Repeat steps 2, 4, 5 and 6 until `save` says `PASSED`. Expect three to five rounds: the first checks report many reference-count corrections, later ones far fewer.

### The last round: corrections in place

When a check reports only `ci_ref` corrections and the build has removed broken file versions (step `4c2` in its log), apply that round's corrections to the checked backup in place instead of building again. A rebuild would apply them in a different order and leave some of them off. With Vault stopped, on the target NAS:

```
sudo synopkg stop HyperBackupVault
mkdir -p "/volume1/Hyper Backup/_old"
cp -r --reflink=always "/volume1/Hyper Backup/MyNAS.hbk" "/volume1/Hyper Backup/_old/MyNAS_before_repair.hbk"
python3 ~/hbk_repair.py --hbk "/volume1/Hyper Backup/MyNAS.hbk" --safety "/volume1/Hyper Backup/_old/MyNAS_before_repair.hbk" --apply --skip-drop --fix-counts ~/detect_MyNAS_4
python3 ~/hbk_targetinfo.py --hbk "/volume1/Hyper Backup/MyNAS.hbk" --ready
sudo synopkg start HyperBackupVault
```

Use the newest `detect_NAME_N` folder, and a new safety copy name each time. Then clear the lock, check, and save again.

### When it passes

1. Turn on the task's schedule on the source NAS and run one backup.
2. Restore a few files from the oldest, a middle and the newest version to a scratch folder, and check them.
3. Watch the first scheduled rotation (deletion of an old version). If it fails, look at `/var/packages/HyperBackupVault/var/log/hyperbackupvault.log` on the target NAS.
4. After a few backups and a rotation, delete `_old`, `_build`, the `NAME_Test.hbk` reference and its task, and `~/detect_NAME_*`. Keep `_cloud_original/NAME.hbk` until you're sure.

## What the build does

- Clones the download, renames its files to the native layout, and removes the cloud-only parts
- Adds the native-only files: lockers, `_dup` copies, empty databases, a candidate (deduplication) entry for every file and symlink name, and a header-only candidate file
- Applies each saved round of reference-count corrections, and frees index entries that only point at deleted buckets
- With `--drop-broken`: removes the file versions whose data the cloud copy lost (see below)
- Rebuilds every chunk's cite count from the index's own pointers
- Updates the backup's type, task settings and target status to their native values
- Regenerates the Guard databases (CRC32 of every metadata and index file) and validates the result

## What can be removed

A cloud copy can be missing parts of its index (whole 8 MiB index windows) or point at deleted buckets. A file version that depends on missing data can't be restored, and Hyper Backup fails when it later tries to delete it. `--drop-broken` (used by `hbk_round.sh`) removes those versions from the version lists; everything else keeps its full history. The build log (step `4c2`) shows what was missing and how many versions were removed.

To see what was removed, compare the original with the converted backup (read-only):

```
python3 ~/hbk_removed.py --before "/volume1/Hyper Backup/_cloud_original/MyNAS.hbk" --after "/volume1/Hyper Backup/MyNAS.hbk"
```

File names are stored encrypted, so the report shows the share, versions, dates, sizes and status, not paths. In the two backups converted so far, everything removed was small metadata files in old versions, and no file lost its newest copy.

## Repairing a converted backup that fails rotation

If an already converted backup fails to rotate with `Bug: no cand-ID found` or `unlinking chunks ... failed` in the Vault log, stop Vault, make a safety copy, and run `hbk_repair.py` on it. Run it first without `--apply` to see what it would do:

- No option besides `--apply`: puts back the `_dup` copies left by the unfinished deletion, and removes file versions whose chunks are gone
- `--cands`: adds a candidate entry for every file and symlink name. Backups converted before symlinks got one need this once a rotation frees a symlink.
- `--fix-counts DIR`: applies one integrity check's count corrections
- `--skip-drop`: skips removing file versions
- `--free-missing`: frees chunk-index entries that point at a missing bucket, when nothing uses them

It leaves the pending deletion for Vault to finish. Then reset the target status with `hbk_targetinfo.py --ready`, start Vault, clear the Restore Only lock on the source NAS, and run a backup before the integrity check. The failed deletion leaves its version marked `Need-unlink` in `Config/version_info.db`. The integrity check skips that version, so every count the version still holds shows as one too many (`vf_ref` and `pf_ref` rows with a difference of 1), and the check fails. The backup's rotation finishes the deletion and lowers those counts itself. Don't apply such corrections with `--fix-counts`: the counts would then be lowered twice. To see whether a version is still waiting (read-only):

```
python3 - "/volume1/Hyper Backup/MyNAS.hbk/Config/version_info.db" <<'EOF'
import sqlite3, sys, urllib.parse
c = sqlite3.connect('file:' + urllib.parse.quote(sys.argv[1]) + '?mode=ro', uri=True)
print(c.execute("select id, status from version_info where status != 'Complete'").fetchall())
EOF
```

An empty list means none is. Then run the integrity check.

If the backup or the check fails within seconds and the Vault log shows `Invalid state[write-begin] for reentrant begin`, Vault's roll-back finished without error but left the Guard marked as mid-write. Stop Vault and run `hbk_repair.py` without `--apply`. Only if it reports `main files that differ from their _dup copy: 0`, set the Guard state to `ready` and reset the target status:

```
sudo synopkg stop HyperBackupVault
sudo cp "/volume1/Hyper Backup/MyNAS.hbk/Guard/config.json" ~/MyNAS_guard_config.json.bak
sudo sed -i 's/"state":"write-begin"/"state":"ready"/' "/volume1/Hyper Backup/MyNAS.hbk/Guard/config.json"
sudo cat "/volume1/Hyper Backup/MyNAS.hbk/Guard/config.json"
python3 ~/hbk_targetinfo.py --hbk "/volume1/Hyper Backup/MyNAS.hbk" --ready
sudo synopkg start HyperBackupVault
```

The `cat` output must show `"state":"ready"`. Then try again.

If the integrity check then reports only `Pointing to bad bucket index or bucket, offset[BUCKET][POSITION], [ci offset:N]`, a failed deletion removed a bucket but left its chunk-index entries. The check doesn't list every such entry: in one case it reported one entry for each of two missing buckets, out of 13,109. With Vault stopped and a new safety copy, `--free-missing` scans the whole chunk index and frees every entry that points at a missing bucket when nothing uses it (count 0 and cite 0). Without `--apply` it only reports them. If any is still in use, it frees none and lists them: a file version still needs that bucket.

```
python3 ~/hbk_repair.py --hbk "/volume1/Hyper Backup/MyNAS.hbk" --safety "/volume1/Hyper Backup/_old/MyNAS_before_free.hbk" --skip-drop --free-missing
python3 ~/hbk_repair.py --hbk "/volume1/Hyper Backup/MyNAS.hbk" --safety "/volume1/Hyper Backup/_old/MyNAS_before_free.hbk" --apply --skip-drop --free-missing
```

Then reset the target status, start Vault, clear the Restore Only lock, and run the check again.

The safety copy, the repair and the integrity check can each take an hour or more on a large backup. Over SSH, start the long ones with `nohup ... > file.log 2>&1 &`, so a dropped connection doesn't stop them halfway.

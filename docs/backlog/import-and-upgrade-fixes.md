# Watched folders and upgrades that fail safely

## What it is

Five faults found while reviewing the docs, each reproduced on a scratch database:

- **An undone import can lose its file.** A watched folder set to delete files after import deletes one whose
  import has been undone, so the transactions and the file are both gone.
- **A failed upgrade can leave the app unable to start.** The database is left partly upgraded, and the next start
  stops on the leftovers.
- **Restoring an old backup hides duplicates that need a look.** They come back marked as settled.
- **A file whose import failed stays listed after it is imported by hand**, until it is dismissed or changed.
- **A file that could not be deleted is never tried again**, even after its permissions are fixed.

**Where it stands:** accepted, not started. The rules are in [`../data-model.md`](../data-model.md) → *Watched
import folders* and *Schema evolution*.

**Done when:**

- a file whose import was undone stays in its folder, whatever the source's delete setting
- a statement with no activity, which has no import, is still deleted as set
- a migration that fails at any point leaves the version and every table of the old database as they were, and the
  next start runs the upgrade again
- restoring a backup from before v61 marks the same duplicates for review as upgrading that database does
- a test fails when a migration changes data and is neither registered in `POST_RESTORE_DATA_INIT` nor listed as
  an exception with its reason
- importing a failed file by hand clears it from the waiting files at the next scan
- a failed delete is tried again at every scan, and its Task clears when it succeeds

## Where each one is

- **The delete:** `_purge_pass` in `routers/import_export/watch.py` reads the file's state and hash, and undoing an
  import changes neither. It has to require that the batch is still completed.
- **The upgrade:** `init_db` and `run_migrations` rely on Python opening the transaction, which it does at the
  first data change and not at an `ALTER TABLE`. v51 also uses `executescript`, which commits everything before it.
  The tables `init_db` creates before the migrations can stay, since they are created only when missing.
- **The restore:** v61 (`_duplicate_rows_carry_their_review_substate`) fills `review_substate` and is not
  registered. Other migrations that change data and are not registered need the same look, to be listed or
  registered.
- **The failed import and the failed delete:** `_worth_reading` passes over both states, and `_purge_pass` selects
  only `imported` and `duplicate`. A failed import must not be run again unattended, only recognized by its hash.

**To check when this is built:** an Amazon file with discarded rows is left importable again on purpose, but its
card is completed, so the delete may still take it.

# Appending RefIDs to Folders

After digitization, each `JPC_AV_xxxxx` folder in a batch is linked to its item record in ArchivesSpace. The operation:

- records the media file's runtime as the Duration in the record's Physical Characteristics and Technical Requirements note, and fills a blank physical details where it applies;
- appends the record's RefID (the 32-character ref ID ArchivesSpace assigns) to the folder's name: `JPC_AV_00001/` becomes `JPC_AV_00001_refid_<RefID>/`.

The command is `jpc-rename`, which runs the script `refid_appending/aspace-rename-directories.py`. It writes to ArchivesSpace and renames real folders on disk; it never changes Airtable. `JPC_AV_xxxxx` is the catalog number: `CATALOG_NUMBER` in Airtable, the Component Unique Identifier in ArchivesSpace.

The processing manual owns the rules the tool applies: folder naming in [section 1.F](https://github.com/JPC-AV/documentation_jpc_av/blob/main/JPC_AV_Processing_Manual.md#1f-directory-names-after-archivesspace-linking), the two fields in [section 0.B](https://github.com/JPC-AV/documentation_jpc_av/blob/main/JPC_AV_Processing_Manual.md#0b-fields-populated-via-directory-processing-script). For the full option list and outputs, see `jpc-rename --help`.

**Contents:** [Before you start](#before-you-start) - [The after-digitization sequence](#the-after-digitization-sequence) - [Running a batch](#running-a-batch) - [How the tool decides](#how-the-tool-decides) - [Problems and recovery](#problems-and-recovery) - [The log](#the-log) - [Running the tool directly](#running-the-tool-directly)

## Before you start

**Setup.** Follow the [JPC AV Tools Quick Start](../QUICK_START.md) and activate the tools' Python environment. Folder work needs one more program, `mediainfo`, which reads the runtimes. If it is installed, this prints its location:

```bash
command -v mediainfo
```

It is usually installed already - vrecord and other tools the team uses bring it with them. If not, the [quick start](../QUICK_START.md#1-before-you-begin) shows how to install it.

**Environment.** Every run needs `--env production` or `--env sandbox`. There is no default, and a command never switches to another environment.

**The folders are real in either environment.** `--env sandbox` changes only which ArchivesSpace is used: a real sandbox run still renames the folders, with the sandbox records' RefIDs, which may not match production. Try the sandbox only on disposable copies of the folders. The sandbox is refreshed from production from time to time, so sandbox records are temporary practice.

**The batch folder.** `BATCH` below is the folder that directly holds the digitized `JPC_AV_xxxxx` folders, such as `/Volumes/AV_DRIVE/batch`. Dragging it from Finder into Terminal gives its full path; quote a path with spaces.

## The after-digitization sequence

Replace `ENV` with `production` or `sandbox` - the same on every step. Sandbox work stops before DAMS ingest, and sandbox rename runs use disposable copies: the folders are renamed in either environment.

1. Dry run - check every selected folder:

   ```bash
   jpc-rename --directory BATCH --env ENV --dry-run
   ```

2. Real run - read the PLAN, then type `yes`:

   ```bash
   jpc-rename --directory BATCH --env ENV
   ```

3. DAMS ingest, outside these tools (production only).

4. About a day after ingest, check which items are live in MADS (no `--env`: it reads the public MADS site; options and results are in [Importing and Updating Data](../data_import_export/IMPORTING_AND_UPDATING_DATA.md#check-which-items-are-live-in-mads)):

   ```bash
   jpc-mads --directory BATCH
   ```

For optical-disc batches, add `--mp4` to both `jpc-rename` commands:

```bash
jpc-rename --directory BATCH --env ENV --dry-run --mp4
jpc-rename --directory BATCH --env ENV --mp4
```

## Running a batch

### 1. Dry run

The dry run checks every selected folder as a real run would, reading only, and shows each folder's outcome ("Would update ArchivesSpace record", "Would rename directory") and a "FOLDERS - dry run" summary. Nothing is written or renamed; the log is saved. Check that:

- the opening `Target` line names the environment you meant, and `Media` the format;
- `Targets selected` is the number of `JPC_AV_xxxxx` folders you expect to process: those whose names carry no RefID yet, including any the run refuses (if none, check that `BATCH` directly holds them); with `--check-stamped` ([Checking stamped folders](#checking-stamped-folders---check-stamped)), the stamped folders count too. For example, a batch of two such folders and three already stamped ones shows `Targets selected 2` and `Already stamped (skipped) 3`;
- `Already stamped (skipped)` and `Not recognized` are reported apart from the selected folders. `Already stamped (skipped)` counts folders whose names already carry a RefID: they were skipped, and their records and media were not checked. The name alone does not show which ArchivesSpace the RefID came from, or that the record is complete. `Not recognized` lists other `JPC_AV_` entries to look at;
- each failed folder is fixed ([Refused folders](#refused-folders)) and dry-run again, or left as it is. The real run checks every selected folder afresh: one whose problem has cleared shows its changes in the PLAN and goes ahead after your `yes`; one still refused is left unchanged, and the others go ahead.

### 2. Real run: the PLAN and yes

The real run checks every selected folder again, reading only, then shows the PLAN:

```text
PLAN - what this run will change (nothing written yet)

  JPC_AV_00001
    update   Duration (none) -> 01:15:42
    rename   folder -> JPC_AV_00001_refid_b645fa3ffd01ad7364c9658f83fdceda
...
  JPC_AV_04144
    refused  2 media files found (JPC_AV_04144.mkv, JPC_AV_04144_v2.mkv) - expected exactly one - left as it is

  Records:  50 to update, 2 already up to date (not rewritten)
  Folders:  52 to rename
  Refused:  1 (left as they are - see the PLAN)

  About to write to ArchivesSpace (PRODUCTION) and rename folders

  Type yes to go ahead, anything else to cancel:
```

Each folder shows its current and new Duration, any fill (`Physical details (blank) -> 'SD video, color, sound'`) and its new name - or `already up to date` (record not rewritten, folder still renamed), or `refused` and why. Check the environment before typing `yes`: the opening `Target` line always names it, and `About to write` names it whenever a record will be updated.

Only `yes` writes. Anything else, Ctrl-C at the prompt included, cancels: nothing is written or renamed. When nothing would change, nothing is asked.

After `yes`, only the PLAN's folders are processed, each read again just before it is written and refused if its planned changes no longer match ("changed after the PLAN"). The record is updated first, then the folder renamed. If the update fails, nothing is renamed; a successful update is not rolled back if the rename fails.

### 3. Read the result

```text
FOLDERS
  Targets selected      53
  Done                  52
  Failed                 1

CHANGES MADE
  ArchivesSpace records updated                50
  Folders renamed                              52
  Records already correct (not rewritten)       2

NEEDS ATTENTION
  JPC_AV_04144  failed
      JPC_AV_04144: 2 media files found (JPC_AV_04144.mkv, JPC_AV_04144_v2.mkv) - expected exactly one. Skipping.
```

**FOLDERS** counts each folder once: done, already up to date, partly done (some changes kept, others not), failed (refused folders included), outcome unknown, or not reached (the run stopped first). Apart from those, a batch run counts the folders skipped because their names already carry a RefID (`Already stamped (skipped)`; the log names them) and lists any other `JPC_AV_` entries it did not recognize (`Not recognized`); neither changes the exit status. **CHANGES MADE** counts only confirmed changes that were kept. **NEEDS ATTENTION** names each unfinished folder: what was done, the problem and any manual fix.

## How the tool decides

### Which folders it reads

Only folders directly inside `BATCH` are checked - nothing deeper - and only those named exactly `JPC_AV_` followed by digits. A folder whose name already carries a RefID (`JPC_AV_xxxxx_refid_<RefID>`) does not match, so a batch run skips it, in either environment, without checking its record or media; RESULT counts it as already stamped. A run with `--check-stamped` takes it in and checks it ([Checking stamped folders](#checking-stamped-folders---check-stamped)). The name alone does not show which ArchivesSpace the RefID came from, or that the record is complete. A `JPC_AV_xxxxx` folder with such a folder for the same `JPC_AV_xxxxx` beside it is refused ([Checks before anything is written](#checks-before-anything-is-written)). A symlinked `JPC_AV_xxxxx` folder is refused, and so is a `JPC_AV_xxxxx` entry whose type could not be checked: each is selected and counted as failed, never followed, and nothing is changed for it. Any other entry whose name starts `JPC_AV_` - a misspelled or damaged name, a file, or a file or symlink named like a stamped folder (never followed) - is listed as not recognized and left alone. So is a stamped name whose type could not be checked, without `--check-stamped`; the unstamped folder for the same `JPC_AV_xxxxx` is then refused. With `--check-stamped`, such an entry stops the run instead. A name with a trailing space or an unusual character is shown in quotes, with that character made visible.

Each run handles one media format and reads only the media file. The default is a vrecord `.mkv` delivery:

```text
JPC_AV_00001/
├── JPC_AV_00001.mkv
├── JPC_AV_00001_2024-02-07_checksums.md5
├── JPC_AV_00001_qc_metadata/
└── JPC_AV_00001_vrecord_metadata/
```

With `--mp4`, an optical-disc package from [makeiso-video.py](https://github.com/JPC-AV/optical_disc_jpc_av):

```text
JPC_AV_14180/
├── JPC_AV_14180.iso
├── JPC_AV_14180_manifest.json
└── access_JPC_AV_14180/
    ├── JPC_AV_14180.mp4                    the runtime is read from here
    └── JPC_AV_14180_access_manifest.json
```

Only the `JPC_AV_xxxxx` folder itself is renamed; everything inside keeps its name, the media file included, and no checksum manifest changes. Only the direct tool's `--rename-media` renames the media file ([Running the tool directly](#running-the-tool-directly)). Audio deliveries are not yet handled ([manual Appendix B](https://github.com/JPC-AV/documentation_jpc_av/blob/main/JPC_AV_Processing_Manual.md#appendix-b-open-questions-and-items-under-discussion)).

### Checks before anything is written

A folder that fails a check is refused and left as it is; the others go ahead.

1. **One folder for the item:** no folder for the same `JPC_AV_xxxxx` that already carries a RefID sits beside it (or, with the direct tool's `--single`, is named in the same run). Multiple folders then claim one record and the tool cannot tell which is right, so this one is refused before its record is looked up or its media read, and the refusal names all involved paths. In a batch run the stamped folder is still counted as already stamped. Its RefID is not compared with ArchivesSpace (except with `--check-stamped`, which looks up the RefIDs first and then refuses both folders, reading neither runtime): a matching RefID would not show which folder holds the right media. If an entry with such a name cannot be checked (a disk or permission error), or with `--single` the folder holding the target cannot be listed, the folder is refused too: the refusal says what could not be checked, and never counts that entry as a folder.
2. **One record:** the `JPC_AV_xxxxx` matches exactly one item record in the AV resource, with a valid RefID. A failed search is reported as such, never as "not found".
3. **One media file, named after the folder:** exactly one `.mkv` in the folder (with `--mp4`, one `.mp4` in `access_JPC_AV_xxxxx/`), named exactly after the folder, letter case included. A `JPC_AV_00002.mkv` inside `JPC_AV_00001/` is refused, never measured. macOS `._` files are ignored.
4. **A runtime:** `mediainfo` reads an `hh:mm:ss` runtime from it within 60 seconds and reports no problem.
5. **A free name:** no folder with the new name exists.
6. **One title:** with `--mp4`, not a multi-title disc (`JPC_AV_14180_title02.mp4` and so on), which has no single runtime.

### What changes in ArchivesSpace

- **Duration:** every existing Duration entry, in any Physical Characteristics and Technical Requirements note, is set to the runtime; other entries are kept. A record without one gets the Duration list, and the note if it has none. Reruns never duplicate it ([exact structure](../data_import_export/docs/CSV_TO_ASPACE_MAPPING.md#added-after-digitization-aspace-rename-directoriespy)).
- **Physical details:** a blank value is set to `SD video, color, sound` on a record with exactly one extent. An existing value is never changed, so corrections made in ArchivesSpace survive reruns. A record with no extent or several gets no fill. That is not policy: its extents are corrected and its physical details set by hand ([manual 3.E](https://github.com/JPC-AV/documentation_jpc_av/blob/main/JPC_AV_Processing_Manual.md#3e-when-to-use-file-vs-item-level)). The PLAN does not flag such a record; only the log mentions it. Tapes that differ (BW, silent, HD) are set by hand, before or after the run ([manual 7.C](https://github.com/JPC-AV/documentation_jpc_av/blob/main/JPC_AV_Processing_Manual.md#7c-physical-details-for-extent)).
- A record that already has this runtime and needs no fill is not rewritten.

## Problems and recovery

### Refused folders

Fix what the reason names ([Checks before anything is written](#checks-before-anything-is-written)), then run the same commands again: without `--check-stamped`, the folders renamed so far are skipped; with it, they are checked again.

| Reason (in part) | What to do |
|---|---|
| no item-level record with this Component Unique Identifier | Check the `JPC_AV_xxxxx` and `--env`; a new item needs its record first ([Importing and Updating Data](../data_import_export/IMPORTING_AND_UPDATING_DATA.md)) |
| N item-level records share this Component Unique Identifier | Clean up the duplicates in ArchivesSpace |
| search failed | Connection or server problem; run again |
| no .mkv (or .mp4) file found, N media files found, does not match directory name | Fix the folder's contents; for an optical-disc batch, add `--mp4` |
| no access_JPC_AV_xxxxx/ directory found | Incomplete optical-disc transfer, or `--mp4` used on an `.mkv` batch (check the `Media` line) |
| Could not extract a valid runtime | Check the file, and that `mediainfo` is installed |
| MediaInfo reported a problem while reading | Its runtime was not used; the reason gives MediaInfo's own words. Run again. If it repeats, check that the file opens and plays |
| MediaInfo timed out reading | The read passed the 60-second limit, which doesn't show why. Run again. If it repeats, run it on-site or through Screen Sharing |
| `JPC_AV_xxxxx` is in N folders | Multiple folders claim one item; the refusal names all involved paths. Compare them and find out which run gave the stamped folder its RefID. A rename that failed part way may have left a placeholder: that run's log names it and says how to recover. The tool changes none of them. "At least N folders" means part of the check could not be done (it says what), so there may be more |
| could not check the folder for another folder for `JPC_AV_xxxxx` | Direct tool's `--single` only: the folder holding it could not be listed. Make sure it can be, then run again |
| could not check ... named like another folder for `JPC_AV_xxxxx` already stamped with a RefID | An entry with a stamped folder's name could not be checked, so whether it is a second folder for the item is unknown. Find out what it is and make sure it can be read, then run again |
| could not check ... whether it is a folder or a symlink is not known | A disk or permission error stopped the check of the `JPC_AV_xxxxx` entry itself, so it was not opened or followed. Make sure it can be read, then run again |
| could not check another target named `JPC_AV_xxxxx` | Direct tool's `--single` only: another target of that name could not be checked, so this one was left alone too. Make sure it can be, then run again |
| Target directory already exists | Find out which folder is right before changing either |
| changed after the PLAN | Run again |
| multi-title disc | See below |

A login problem or a missing `BATCH` folder stops the run with an error and no RESULT; see the [Quick Start](../QUICK_START.md) for login problems.

### Multi-title discs

`jpc-rename` refuses a multi-title disc every time, so rerunning never finishes one:

1. Complete the record by hand in ArchivesSpace. Which runtime to record - one per titleset or a single aggregate - is not yet decided; consult before proceeding ([manual Appendix B](https://github.com/JPC-AV/documentation_jpc_av/blob/main/JPC_AV_Processing_Manual.md#appendix-b-open-questions-and-items-under-discussion)). Enter its Duration as manual [4.D.iv](https://github.com/JPC-AV/documentation_jpc_av/blob/main/JPC_AV_Processing_Manual.md#4div-physical-characteristics-and-technical-requirements-note) describes, and its physical details if blank.
2. If the folder's name carries no RefID yet, rename just that folder with the direct tool. `--no-update` reads no media file and changes no record, which is why the record work comes first. A folder already stamped needs no rename, and this command refuses it: step 1 is all it needs.

   ```bash
   cd ~/github/jpc/aspace_jpc_av
   python3 refid_appending/aspace-rename-directories.py --single PATH --no-update --mp4 --env production
   ```

   `PATH` is that `JPC_AV_xxxxx` folder. The tool checks the record, shows a PLAN with the new name and asks for `yes`.

### Unfinished folders and interruptions

- **Partly done:** the record was updated but the folder not renamed. Fix the reason shown and run again: the record comes out already up to date and the folder is renamed.
- **Outcome unknown:** a write was interrupted or its result is unknown; nothing is rolled back. Compare the record in ArchivesSpace and the folder on disk with the PLAN and RESULT before running again (for an uncertain rename, NEEDS ATTENTION gives both possible folder locations).
- **A manual fix named:** do it first, for example deleting an empty placeholder folder the run could not remove.
- **Ctrl-C** while the batch folder is being listed, while `--check-stamped` checks RefIDs, or while planning, writes nothing and shows no RESULT; at the prompt it cancels. While writing, it stops the run, and RESULT shows what each folder reached. In a dry run, Ctrl-C while the folders are previewed stops the run the same way: a folder it interrupted counts as failed, never as already up to date, and what was only proposed is shown as proposed, never as done.

Before running again, deal with every folder that is partly done, has an unknown outcome or has a manual fix named. A refused folder can be fixed or left as it is: the next run checks it again, refuses it if the reason still holds, and the others go ahead. Then dry-run with the same `--env`.

## Checking stamped folders (--check-stamped)

A folder can carry a valid RefID while its record still lacks the runtime - for example after a sandbox run on the working folders, or a rename-only run. An ordinary run skips such folders unread. `--check-stamped` takes them in too, beside the ordinary folders: it checks their RefIDs, then gives their records the same updates as any other folder, keeping their names. Preview first, then run the same command without `--dry-run`, keeping `--check-stamped`, the same `--env` and, for discs, `--mp4` - without the flag, the real run skips the stamped folders and what the preview showed for them is not applied. It cannot be combined with `--no-update`.

```bash
jpc-rename --directory BATCH --env production --check-stamped --dry-run
jpc-rename --directory BATCH --env production --check-stamped
```

**The RefID check comes first.** Before any runtime is read, every RefID stamp in the selection - in a folder name or a media file name - is checked. Some fail on their names alone, with no lookup: a misshapen stamp, or a media file whose stamp names a different `JPC_AV_xxxxx` from its folder's. A stamped entry that could not be checked fails too. Every other stamp is looked up in ArchivesSpace by its `JPC_AV_xxxxx` (never by the stamped name) and fails if it does not match its item record, or if it cannot be confirmed: no item record, several, a failed search, or a record without a valid RefID. If any stamp fails, the whole run stops. "STOPPED BEFORE WRITING" lists every one, with the folder's (or media file's) RefID and the record's when it is known. Nothing is measured, written or renamed, and no RESULT follows (exit 1). This check runs before a preview and before a real run's PLAN alike. A media file named for another item but carrying no stamp is not part of it: it refuses only its own folder (see Checks before anything is written), and the others go ahead.

**Then each folder is checked** as in any run - previewed in a dry run, planned in a real one:

- A stamped folder keeps its name, and its media file keeps its own: "Folder name kept". Its media file is `JPC_AV_xxxxx.mkv` or `JPC_AV_xxxxx_refid_<RefID>.mkv`, or with `--mp4` the access copy `access_JPC_AV_xxxxx/JPC_AV_xxxxx.mp4`. Its record is compared, and updated, by the same rules as any other: "Would update ArchivesSpace record" means it still lacks this runtime or the physical details fill; "Record already up to date" means no automatic change is due. That does not show that every field is filled: a record with several extents, or none, never gets the physical details fill, so review those by hand.
- An ordinary folder is handled as without the flag: its update and its rename.
- A folder that fails only its own check is refused, and the others go ahead: two folders for one `JPC_AV_xxxxx` (both refused, after any visible RefID stamps are checked), media that could not be listed, several media files, an empty stamped media file (probably a placeholder from an earlier run: find and verify the real media first; nothing is deleted), or an ordinary folder holding a media file already stamped with its RefID (a rename may have stopped part way: inspect the folder with that run's log).

**In a real run**, the PLAN lists every folder - a stamped one with "Folder name kept" - and `Folders:` counts the stamped names kept beside the folders to rename. It asks once for `yes`. A folder with nothing to change is read once, while planning: it is shown as already up to date and not processed again. When no folder needs a change, nothing is asked. After `yes`, each approved folder is checked again just before its change, from fresh reads: that it is still a folder (not gone, a symlink or a file), its media file names, its record and its runtime. A folder whose plan no longer holds is refused, and the others go ahead - including an ordinary folder that now holds a media file stamped with its own RefID (a rename may have stopped part way: inspect it with that run's log).

**A lost identity stops the run.** After the RefID check, the run stops at the item where an identity that was confirmed is lost: a stamped folder whose record's lookup or fetch fails or gives another record, or that can no longer be checked; or a media file, in any folder, whose RefID stamp cannot be confirmed. RESULT says where and why (exit 1), and no work after that item is started. A lookup or fetch that fails for an ordinary folder only refuses that folder, as in any run, and the run goes on. Not reached counts only the work not yet started: a later folder already shown as up to date or refused stays so.

- In a dry run, the previews already done stand. Nothing is written or renamed.
- While planning, no PLAN is shown, and nothing is asked, written or renamed.
- After `yes`, the changes made before the stop stand - nothing is rolled back - and RESULT shows what each folder reached. Check the folders it shows as done, partly done or of unknown outcome against the log, ArchivesSpace and the disk before running again. A rerun of the batch without `--check-stamped` skips the folders renamed so far; with it, they are checked again. Leave out `--check-stamped` only as step 6 below allows. With the direct tool's `--single`, give each folder's current path - a renamed folder has a new name - or only the folders not yet done.

Follow steps 1-5 below for the item it names.

**What a matching RefID cannot show.** It shows that the folder belongs to that item record. It cannot show which ArchivesSpace stamped the folder: the sandbox is copied from production, so the records they share have the same RefIDs. That is why each record is compared as well.

**Time.** Each stamped folder that gets past the RefID check has its record looked up again and its media file read - in a real run twice when it has a change: for the PLAN, and again just before the change - so a batch with many stamped folders takes considerably longer than an ordinary run. If two folders claim the same `JPC_AV_xxxxx`, the tool checks any visible RefID stamps and measures neither folder; nothing is measured after a stop at the RefID check, nor for a folder whose media cannot be listed.

**If it stops:**

1. Leave the folder and media file names as they are.
2. "The ArchivesSpace search failed" - a connection or server problem. Run the same command again once it is back.
3. "RefID mismatch" - check the `--env` of this run and of the run that stamped the folder: a sandbox run stamps sandbox RefIDs, which may not match production.
4. In the ArchivesSpace staff interface of the environment you meant, search for the item's Component Unique Identifier (`JPC_AV_xxxxx`) and compare its RefID with the RefID in the folder name or media file name that the stop names - both, when it names both.
5. The log names every RefID checked and what was found.
6. To go on with the ordinary folders meanwhile - only after a run on a batch folder (`--directory`, or the direct tool's `-d`), and only when every `JPC_AV_xxxxx` the stop names, in a folder name or a media file name, has its own folder named `JPC_AV_xxxxx_refid_<RefID>` in that same batch folder - run that same batch folder again without `--check-stamped`: stamped folders are then skipped, unread, and a folder beside a stamped folder for the same `JPC_AV_xxxxx` is still refused. A media file in a stamped folder may be stamped for another `JPC_AV_xxxxx`: that number needs its own stamped folder there too.
7. Otherwise - a stop from the direct tool's `--single` (its paths can be in different folders, and a run on one batch folder does not see a stamped folder in another), a "Malformed RefID stamp", a stamped media file in a folder whose name has no RefID, a `JPC_AV_xxxxx` without its own stamped folder, or any doubt - do not run without `--check-stamped`: it does not protect that `JPC_AV_xxxxx`. Leave out every `JPC_AV_xxxxx` the stop names, wherever its folders are, and go on only with the folders of other `JPC_AV_xxxxx`, as in step 8.
8. To go on with chosen folders, give them to the direct tool ([Running the tool directly](#running-the-tool-directly)) with `--single`, from the tools repository folder, with the `--env` you intend and, for discs, `--mp4` - first as a preview, then, once you have checked it, without `--dry-run` to update them:

   ```bash
   cd ~/github/jpc/aspace_jpc_av
   python3 refid_appending/aspace-rename-directories.py --single "$ITEM" --env production --check-stamped --dry-run
   python3 refid_appending/aspace-rename-directories.py --single "$ITEM" --env production --check-stamped
   ```

   `ITEM` holds the full path of the folder itself: type `ITEM=`, drag the folder from Finder into Terminal, press Return, then run the command. To check several, give all the paths after one `--single` (a second `--single` is refused).
9. Try the sandbox only on disposable copies of the folders.

## The log

Every run saves `rename_YYYYMMDD_HHMMSS_PID.log` in `~/aspace_rename_reports/`, or in `rename_reports/` inside the `logs_dir` folder set in `creds.py` - dry runs and cancelled runs too, but not a run stopped by an argument or `creds.py` problem. The run prints its path ("Saved log:"). It holds every message, timestamped, and is the run's only record.

If writing the log fails after it opens - a full or disconnected disk - the run starts no further change. It prints "NOT saved log:" and "The log is incomplete. Retain the displayed outcomes before closing Terminal." (exit 1, or 130 if the run was also interrupted with Ctrl-C).

## Running the tool directly

`jpc-rename` accepts only `--directory`, `--env`, `--dry-run`, `--check-stamped`, `--mp4` and `--no-color`. The script has further options for exceptions; its help lists them all. Run it from the tools repository folder with the environment active:

```bash
cd ~/github/jpc/aspace_jpc_av
python3 refid_appending/aspace-rename-directories.py --help
```

Its batch folder option is `-d PATH`. Run directly, it uses the only environment in `creds.py`; with several configured, it requires `--env NAME`.

- `--single PATH [PATH ...]` - these `JPC_AV_xxxxx` folders themselves, in place of `-d`. The folder holding each one is also looked at, for a folder already stamped for the same `JPC_AV_xxxxx` ([check 1](#checks-before-anything-is-written)). With `--check-stamped`, every folder in it that claims the same `JPC_AV_xxxxx` - ordinary or stamped - is checked as well, with its media file names, so a bad RefID stamp there stops the run; such a folder is checked, never previewed or changed. Other items in that folder are left out.
- `--no-update` - rename only; no media file is read, nothing is written to the record. The renamed folder is skipped by every later run unless `--check-stamped` is given, so its record gets no Duration from the tool until such a run. Use it only when the record is already complete.
- `--check-stamped` - also take in folders already stamped with a RefID: each RefID is checked first, then they are previewed (with `--dry-run`) or updated where needed, keeping their names ([Checking stamped folders](#checking-stamped-folders---check-stamped)); with `--single`, a stamped folder can be named directly. Refused with `--no-update`, and when `--single` or `-d` is given more than once (give all the paths after one `--single`).
- `--no-rename` - update ArchivesSpace only; the folder keeps its name, so a later run selects it again.
- `--rename-media` - also rename the media file to `JPC_AV_xxxxx_refid_<RefID>.mkv`. Only for `.mkv` batches (refused with `--mp4`, whose manifests record the inner names). It renames a media file only with its folder; a stamped folder's media file is never renamed. Before it proposes a media rename, it checks only the checksum files directly in the item folder whose names end in `.md5`, `.sha1`, `.sha256`, `.sha512` or `_fixity.txt` (such as `JPC_AV_00001_fixity.txt`), and refuses the folder when one of them names the media file or cannot be read, since the rename would orphan that entry. It looks for the media file's exact name, with the same capitals, in UTF-8 (or plain ASCII) text: a manifest saved as UTF-16, or one that writes the name with different capitals, is not caught. Checksum lists inside subfolders, and files with other names, are not checked, and the tool changes no checksum file. If one of them names the media file, leave out `--rename-media` for that folder, so the media file keeps its name.

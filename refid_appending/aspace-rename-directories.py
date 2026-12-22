"""ArchivesSpace Directory Processing Script - extracts video runtime, updates the
ASpace phystech (Physical Characteristics and Technical Requirements) note, and
renames directories to include the record's ref_id."""

import collections  # ItemLookup
import contextlib  # capturing a screen block so the log file gets it too
import copy  # the record to write is built on a copy of the one read
import io  # in-memory buffer for that capture
import os  # Library for interacting with the operating system (e.g., files, directories)
import stat  # S_ISREG for the manifest scan
import sys  # Library for system-specific parameters and functions
import logging  # Library for logging messages (e.g., info, warnings, errors)
import subprocess  # Library for running external commands and capturing their output
import re  # Library for working with regular expressions (text pattern matching)
import shlex  # quoting the logged command
import argparse  # Library for parsing command-line arguments
import time  # Library for timing operations
from datetime import datetime  # Library for date/time formatting
from pathlib import Path  # Library for working with file paths

# The repo root holds what the tool folders share: aspace_client.py,
# console.py and creds.py.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# All ArchivesSpace API safety (HTTP, retries, verified lookups, scope-locked
# writes) and environment selection live in the shared client
# (aspace_client.py at the repo root). Constants are read THROUGH the module
# (aspace_client.X): the environment is selected in main() after argument
# parsing, so an import-time snapshot would capture the pre-selection None.
import aspace_client
from aspace_client import ASpaceClient
from console import (Colors, print_status, print_run_header, print_result,  # shared display
                     print_saved, print_section, render_options, help_screen,
                     styled_parser)

# Import optional logs_dir (may not exist in older creds.py files)
import creds_loader  # noqa: E402
logs_dir = creds_loader.setting("logs_dir", "")

# Output Configuration - a custom logs_dir gets a per-script subfolder so the
# import/export/rename tools sharing one creds setting don't interleave files.
# Nothing is created when the script loads: setup_logging() makes the folder
# and the log file once the arguments have been checked, so -h or a mistyped
# flag leaves no file behind.
DEFAULT_OUTPUT_DIR = os.path.expanduser("~/aspace_rename_reports")
OUTPUT_DIR = os.path.join(logs_dir, "rename_reports") if logs_dir else DEFAULT_OUTPUT_DIR
# Timestamp + PID: two runs started in the same second must not share a log
# (the file handler appends, so both runs would write into one file).
LOG_FILE = f"{OUTPUT_DIR}/rename_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{os.getpid()}.log"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"

# The log file only: screen blocks drawn with the shared helpers (the run
# header, RESULT) are written here as plain lines, so the file keeps them
# without the screen showing them twice.
FILE_LOG = logging.getLogger("rename.file")
FILE_LOG.propagate = False

# A log call passes extra=OK for a confirmed success; the screen marks it
# [OK]. Every other INFO line is [>].
OK = {"status": "ok"}


class PlainFormatter(logging.Formatter):
    """Strips ANSI escape codes - the on-disk log is the audit trail of what
    was written to the catalog and must be readable as plain text."""

    ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

    def format(self, record):
        return self.ANSI_RE.sub("", super().format(record))


_SCREEN_MARKS = {
    "ok": ("GREEN", "[OK]"),
    "DEBUG": ("DIM", "[.]"),
    "INFO": ("CYAN", "[>]"),
    "WARNING": ("YELLOW", "[!]"),
    "ERROR": ("RED", "[X]"),
    "CRITICAL": ("RED", "[X]"),
}
_IN_FOLDER = False  # screen lines are indented under the folder being processed


class ScreenFormatter(logging.Formatter):
    """The screen's view of a log message: the shared status marks, no
    timestamp, indented under the current folder. A traceback stays in the
    log file; the screen says where to find it."""

    def format(self, record):
        key = "ok" if getattr(record, "status", None) == "ok" else record.levelname
        color, mark = _SCREEN_MARKS.get(key, ("", "   "))
        text = record.getMessage()
        if record.exc_info:
            text += " (details in the log)"
        indent = "  " if _IN_FOLDER else ""
        if record.levelname == "DEBUG":
            return f"{indent}{Colors.DIM}{mark} {text}{Colors.RESET}"
        return f"{indent}{getattr(Colors, color)}{mark}{Colors.RESET} {text}"


class LogFileHandler(logging.FileHandler):
    """The run's log file. A write or flush that fails (a full or
    disconnected disk) is recorded in `problem` - the first one, by kind -
    instead of logging's own report on stderr; nothing about it is logged
    through this handler. The run checks it before each change
    (log_problem) and before saying the log was saved (finish_log)."""
    problem = None

    def _record(self, error):
        if self.problem is None:
            self.problem = (getattr(error, "strerror", None) or type(error).__name__
                            if error is not None else "write failed")

    def handleError(self, record):
        self._record(sys.exc_info()[1])

    def flush(self):
        try:
            super().flush()
        except (OSError, ValueError) as e:
            self._record(e)

    def finish(self):
        """Flush and close the file, then detach it so nothing more is
        written: -> the problem, or None when every line reached the file."""
        try:
            self.close()
        except (OSError, ValueError) as e:
            self._record(e)
        for logger in (logging.getLogger(), FILE_LOG):
            logger.removeHandler(self)
        return self.problem


LOG_HANDLER = None   # this run's LogFileHandler, once setup_logging made it


def log_problem():
    """Why this run's log could not be written, or None."""
    return LOG_HANDLER.problem if LOG_HANDLER is not None else None


def finish_log():
    """Close the log - flushing it - and only then say, on the screen (not in
    the log it describes), whether it was saved whole. -> the problem."""
    problem = LOG_HANDLER.finish() if LOG_HANDLER is not None else None
    if problem:
        print_saved([], failed=[("log", LOG_FILE)])
        print_status("error", f"Writing the log failed ({problem}). The log is incomplete. "
                              f"Retain the displayed outcomes before closing Terminal.")
    else:
        print_saved([("log", LOG_FILE)])
    return problem


class LogStopped(Exception):
    """A record update NOT sent because this run's log could not be
    written: definitely not applied, never an uncertain write."""

    def __init__(self, problem):
        super().__init__(f"the log could not be written ({problem})")
        self.problem = problem


class RenameClient(ASpaceClient):
    """The shared client with this run's log guard on every catalog write
    attempt - the resend after a 412 re-login included, which happens
    inside the shared client. Each attempt first puts its intent in the
    log; once the log cannot be written, the write is not sent (a definite
    local stop, raised as LogStopped). Reads, login and logout go straight
    through."""

    def _do_request(self, method, endpoint, data=None, retry_count=0):
        if method != "GET" and LOG_HANDLER is not None:
            FILE_LOG.info(f"Sending a catalog write ({method}) to ArchivesSpace"
                          f"{' again after re-login' if retry_count else ''}")
            problem = log_problem()
            if problem:
                self.last_failure_definitive = True   # nothing was sent
                raise LogStopped(problem)
        return super()._do_request(method, endpoint, data, retry_count)


def setup_logging(verbose=False):
    """Create the reports folder and this run's log file, and send every
    message to both: the screen (marks, no timestamps) and the file (every
    message, timestamped, plain - including the shared client's messages,
    which log through the same root logger)."""
    global LOG_HANDLER
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    file_handler = LOG_HANDLER = LogFileHandler(LOG_FILE)
    file_handler.setFormatter(PlainFormatter(LOG_FORMAT))
    screen = logging.StreamHandler(sys.stdout)
    screen.setFormatter(ScreenFormatter())
    root = logging.getLogger()
    # Any handler already here is Python's default stderr one, installed by
    # an earlier module-level logging call; left in place it would print
    # every message a second time.
    for handler in root.handlers[:]:
        root.removeHandler(handler)
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(screen)
    root.addHandler(file_handler)
    FILE_LOG.setLevel(logging.INFO)
    FILE_LOG.addHandler(file_handler)
    return file_handler, screen


def show(draw, *args, **kwargs):
    """Draw a screen block with a shared helper, and write the same lines,
    plain, into the log file once (the shared helpers only print)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        draw(*args, **kwargs)
    text = buf.getvalue()
    sys.stdout.write(text)
    sys.stdout.flush()
    for line in PlainFormatter.ANSI_RE.sub("", text).splitlines():
        if line.strip() and set(line.strip()) - set("-="):
            FILE_LOG.info(line.rstrip())


def folder_heading(name):
    """Start a folder's block: its name on the screen, a marker in the log."""
    global _IN_FOLDER
    _IN_FOLDER = False
    print(f"\n{Colors.BOLD}{name}{Colors.RESET}", flush=True)
    FILE_LOG.info(f"Processing directory: {name}")
    _IN_FOLDER = True


# ==============================
# HELP MENU
# ==============================

# One source of truth for the option lists - rendered into both the -h
# screen and the short list shown on argument errors.
TARGET_OPTIONS = [
    ("-d, --directory PATH", "(pick one)", "A folder holding JPC_AV_<digits> subfolders"),
    ("--single PATH [PATH ...]", "(pick one)", "These JPC_AV_<digits> folders themselves"),
]
OPTIONS = [
    ("-n, --dry-run", "", "Preview: reads ArchivesSpace, writes and renames nothing"),
    ("--no-update", "", "Rename only - leave ArchivesSpace records untouched"),
    ("--no-rename", "", "Update ArchivesSpace only - rename nothing"),
    ("--check-stamped", "", "Also take in folders already stamped - each ref_id checked first"),
    ("--rename-media, --rename-mkv", "", "Also rename the media file to include the ref ID (.mkv only)"),
    ("--mp4", "", "Optical-disc .mp4 transfers instead of .mkv (see MEDIA FORMAT)"),
    ("--env NAME", "", "Target environment from creds.py (required when several are configured)"),
    ("-v, --verbose", "", "Show debug detail too"),
    ("--no-color", "", "Disable colored output"),
]

HELP_TITLE = "Update ArchivesSpace and rename AV folders"


def get_colored_help():
    """The -h screen, in the shared layout."""
    C = Colors
    return help_screen(HELP_TITLE, [
        ("DESCRIPTION", f"""    For each JPC_AV_<digits> folder of digitized media:
    {C.GREEN}1.{C.RESET} Reads the media runtime (mediainfo) into the Duration of the record's
       Physical Characteristics and Technical Requirements note
    {C.GREEN}2.{C.RESET} Fills a blank extent physical_details with "{PHYSICAL_DETAILS_DEFAULT}"
       {C.DIM}(existing values kept; single-extent records only){C.RESET}
    {C.GREEN}3.{C.RESET} Renames the folder to JPC_AV_<digits>_refid_<ref_id>
       (the folder only: the media file keeps its name unless --rename-media)

    With -d, a folder whose name already carries a ref_id
    (JPC_AV_<digits>_refid_<ref_id>) is skipped without reading its record
    or media, unless --check-stamped is given; FOLDERS counts these, and
    the log names them. A JPC_AV_<digits> entry that is a symlink, or
    whose type cannot be checked (a disk or permission error), is selected
    and fails - it is never followed. Other entries that begin JPC_AV_ (a
    near-miss name, a file, a symlink) are listed as not recognized and
    left alone. So is a stamped name whose type cannot be checked, but
    then the unstamped folder for its JPC_AV_<digits> is refused too.

    --check-stamped also takes in the folders already stamped with a
    ref_id, so a stamped folder whose record still lacks its Duration (or a
    blank physical_details that can be filled) can get it. First, before
    any runtime is read, every ref_id stamp in the selection - in folder
    names and media file names - is checked. Some fail on their names
    alone, with no lookup: a misshapen stamp, or a media file whose stamp
    names a different JPC_AV_<digits> from its folder's. A stamped entry
    whose type cannot be checked fails too. Each remaining stamp is looked
    up in ArchivesSpace by its JPC_AV_<digits> and fails if it does not
    match its item record or cannot be confirmed (no item record, several,
    a failed search, a record without a valid ref_id). If any stamp fails,
    the whole run stops (STOPPED BEFORE WRITING). An unstamped media file
    named for another JPC_AV_<digits> is not part of this check: it refuses
    only its own folder. A stamped folder keeps its name and its media
    file's (JPC_AV_<digits>.mkv or JPC_AV_<digits>_refid_<ref_id>.mkv); its
    record is compared, and updated, by the same rules as any other.
    Ordinary folders in the same batch are handled as they are without the
    flag. With --dry-run the run is a preview. Without it, the PLAN shows
    every folder and asks once; each approved folder is then checked
    again - its type, its media file names, its record - just before it is
    changed. A folder with nothing to change is read once, while planning,
    and shown in the PLAN; when no folder needs a change, nothing is asked.
    After a preview, run the same command without --dry-run, keeping
    --check-stamped, --env and --mp4. It cannot be combined with
    --no-update.

    After the ref_id check, the run stops at the item where an identity
    that was confirmed is lost: a stamped folder whose record's lookup or
    fetch fails or gives another record, or that can no longer be checked;
    or a media file, in any folder, whose ref_id stamp cannot be confirmed.
    A lookup or fetch that fails for an ordinary folder only refuses that
    folder. In a preview, the previews already done stand. While planning,
    no PLAN is shown and nothing is written or renamed. After yes, what was
    done before it stands - nothing is rolled back. Not reached counts only
    the work not yet started: a later folder already shown as up to date or
    refused stays so.

    A matching ref_id cannot show which ArchivesSpace (production or
    sandbox) stamped the folder. A stamped folder that gets past the ref_id
    check has its record looked up again and its runtime read - in a real
    run twice when it has a change: for the PLAN, and again just before the
    change - so a batch with many of them takes considerably longer than an
    ordinary run. If two folders claim the same JPC_AV_<digits>, the tool
    checks any visible ref_id stamps and measures neither folder; nothing
    is measured after a stop at the ref_id check, nor for a folder whose
    media cannot be listed.

    "Record already up to date" means no automatic change is due: the
    Duration already matches, and no blank physical_details can be filled.
    It does not show that every field is filled: a record with several
    extents, or none, never gets the physical_details fill - review those
    by hand.

    A JPC_AV_<digits> folder is refused when a folder for the same
    JPC_AV_<digits>, already stamped with a ref_id, sits beside it or is
    named with --single: the tool cannot tell which one is right, so no
    runtime is read and nothing is changed for that item (with
    --check-stamped, their ref_ids are still looked up first). The refusal
    names every folder involved.

    With --single and --check-stamped, the folder holding each named one is
    searched too: every folder there that claims the same JPC_AV_<digits> -
    ordinary or stamped - is checked, with its media file names, so a bad
    stamp there stops the run. Such a folder is checked, never previewed
    or changed; other items there are left out.

    A real run first shows the PLAN - every change, folder by folder - and
    writes only after you type yes; each folder is checked again just
    before it is written. The record is updated before anything is renamed,
    and nothing is renamed when the update fails. Every message goes to a
    timestamped log file."""),
        ("USAGE", f"""    From the tools repository folder (cd ~/github/jpc/aspace_jpc_av):
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py -d PATH [options]
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py --single PATH
          [PATH ...] [options]"""),
        ("OPTIONS", render_options(TARGET_OPTIONS) + "\n" + render_options(OPTIONS) + """

    --rename-media renames a media file only with its folder. Before it
    proposes that, it checks the checksum files directly in the folder
    (names ending .md5, .sha1, .sha256, .sha512 or _fixity.txt), and refuses
    the folder when one of them names the media file or cannot be read.
    Checksum lists in subfolders, or with other names, are not checked: if
    one of them names the media file, leave out --rename-media so its name
    stays as it is. A stamped folder's media file is never renamed, and no
    checksum file is ever changed."""),
        ("MEDIA FORMAT", "one per run", f"""    .mkv {C.DIM}(default){C.RESET}  JPC_AV_00001/JPC_AV_00001.mkv
    --mp4           JPC_AV_14180/access_JPC_AV_14180/JPC_AV_14180.mp4
                    {C.DIM}only the top folder is renamed; --rename-media is refused{C.RESET}"""),
        ("IF --check-stamped STOPS", f"""    STOPPED BEFORE WRITING lists each ref_id that could not be confirmed.
    Nothing was written or renamed, and no runtime was read.
    {C.GREEN}1.{C.RESET} Leave the folder and media file names as they are.
    {C.GREEN}2.{C.RESET} Check the --env of this run and of the run that stamped the folder
       (its log): a sandbox run stamps sandbox ref_ids.
    {C.GREEN}3.{C.RESET} In the ArchivesSpace you meant to check, search for the Component
       Unique Identifier (JPC_AV_<digits>) and compare its RefID with the
       RefID in the folder name or media file name that the stop names -
       both, when it names both.
    {C.GREEN}4.{C.RESET} "The ArchivesSpace search failed": run the same command again once
       the connection or server is back.
    {C.GREEN}5.{C.RESET} To go on with the ordinary folders meanwhile - only after a -d
       run, and only when every JPC_AV_<digits> the stop names, in a
       folder name or a media file name, has its own folder named
       JPC_AV_<digits>_refid_<32 lowercase hex> in the folder that run
       checked - run -d without --check-stamped: stamped folders are
       skipped, unread, and a folder with a stamped twin is still refused.
       Give it that same folder. A media file in a stamped folder may be
       stamped for another JPC_AV_<digits>: that number needs its own
       stamped folder there too.
    {C.GREEN}6.{C.RESET} Otherwise - after a --single run (its paths can be in different
       parent folders, and -d on one of them does not see a stamped folder
       in another), a "Malformed RefID stamp", a stamped media file in a
       folder whose name has no ref_id, a JPC_AV_<digits> without its own
       stamped folder, or any doubt - do not run without --check-stamped:
       it does not protect that JPC_AV_<digits>. Leave out every
       JPC_AV_<digits> the stop names, wherever its folders are, and go on
       only with the folders of other JPC_AV_<digits>, as in step 7.
    {C.GREEN}7.{C.RESET} To go on with chosen folders, preview them with the last example
       but one (EXAMPLES) and check the preview, then update them with the
       last one - from the tools repository folder, with the --env you
       intend, --mp4 for discs, and all their paths after one --single (a
       second --single is refused). ITEM there is the folder's full path:
       type ITEM= and drag the folder from Finder into Terminal, press
       Return, then run the command; or put the path in single quotes
       after ITEM=.
    {C.GREEN}8.{C.RESET} Try the sandbox only on disposable copies of the folders.
    A run can also stop later, at an item whose identity can no longer be
    confirmed: RESULT says where and why. A preview keeps the results it
    reached. A stop while planning wrote nothing. After yes, what was done
    before the stop stands - nothing is rolled back: check the folders
    RESULT shows as done, partly done or of unknown outcome, with the log,
    in ArchivesSpace and on disk; follow steps 1-4 for the item where it
    stopped. Then run again: with -d, a run without --check-stamped skips
    the folders renamed so far, and one with it checks them again (leave
    it out only as step 5 allows); with --single, give each folder's
    current path - a renamed folder has a new name - or only the folders
    not yet done."""),
        ("EXAMPLES", f"""    {C.GREEN}${C.RESET} cd ~/github/jpc/aspace_jpc_av
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py -d /path/to/videos \\
          --dry-run
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py -d /path/to/videos
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py \\
          --single /path/to/JPC_AV_00001 /path/to/JPC_AV_00002
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py -d /path/to/videos \\
          --rename-media
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py -d /path/to/discs \\
          --mp4
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py -d /path/to/videos \\
          --check-stamped --dry-run
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py -d /path/to/videos \\
          --check-stamped
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py \\
          --single "$ITEM" --env production --check-stamped --dry-run
    {C.GREEN}${C.RESET} python3 refid_appending/aspace-rename-directories.py \\
          --single "$ITEM" --env production --check-stamped"""),
        ("OUTPUT", f"""    Folders:  JPC_AV_00001/  ->  JPC_AV_00001_refid_<ref_id>/
    Log:      {C.CYAN}{OUTPUT_DIR}/{C.RESET}rename_<time>.log
              {C.DIM}every message, timestamped - dry runs too; logs_dir in creds.py moves it{C.RESET}"""),
        ("EXIT", f"""    {C.GREEN}0{C.RESET}  every selected folder done or already up to date (or none found)
    {C.RED}1{C.RESET}  some folders failed, are partly done or have an unknown outcome;
       or a creds.py or login problem; or cancelled at the yes prompt
       (nothing written, nothing renamed); or --check-stamped stopped on a
       ref_id it could not confirm (nothing written, renamed or measured),
       or later, at an item whose identity could no longer be confirmed
       (in a preview or while planning nothing written or renamed; after
       yes, RESULT shows what was done before it); or writing the log
       failed after it opened (the run stopped before its next change;
       "NOT saved log")
    {C.YELLOW}2{C.RESET}  a bad argument or combination, or a creds.py setting refused
       before anything ran - nothing was done
    {C.YELLOW}130{C.RESET} interrupted (Ctrl-C) - while listing or planning, nothing was
       written (nor while --check-stamped checks ref_ids); after writing
       began, RESULT shows what each folder reached"""),
    ])


RUNTIME_READ_LIMIT = 60  # seconds: a hung mediainfo must not hang the whole run


class RuntimeReadError(Exception):
    """A runtime read refused for a reason of its own: str() is the whole
    refusal, for the PLAN, NEEDS ATTENTION and the log."""


def get_video_duration(file_path):
    """
    Extract the duration of a video file using the mediainfo CLI tool.
    Args:
        file_path (str): The path to the video file.
    Returns:
        str: Video duration in hh:mm:ss format, or None if extraction fails.
        Callers must treat None as a hard failure and never write it to a record —
        a bogus 00:00:00 is worse than no value.
    Raises:
        RuntimeReadError: MediaInfo printed anything as an error, a warning
        included, even if it exited 0 with a Duration (T-198); or the read
        passed RUNTIME_READ_LIMIT (T-200).
    """
    media = shown_name(os.path.basename(file_path))
    try:
        # Run the mediainfo command as a subprocess and capture its output.
        # --ParseSpeed=0 makes MediaInfo read far less of the file. Over the VPN
        # a read took about 1.3 s instead of about 80 s, with the same General
        # Duration (T-194).
        result = subprocess.run(
            ["mediainfo", "-f", "--ParseSpeed=0", file_path],  # Command and arguments
            stdout=subprocess.PIPE,  # Capture standard output
            stderr=subprocess.PIPE,  # Capture standard error
            text=True,  # Interpret the output as text (not bytes)
            timeout=RUNTIME_READ_LIMIT
        )
        # MediaInfo can print an error, exit 0 and still give a Duration
        # (seen once, in the T-194 VPN benchmark): never trusted
        words = "; ".join(line.strip() for line in result.stderr.splitlines() if line.strip())
        if words:
            raise RuntimeReadError(
                f"MediaInfo reported a problem while reading {media} ({shown_name(words)}), so "
                f"its runtime was not used - run again, and check the file if it repeats; "
                f"nothing was changed for it")
        # Check if the command executed successfully (return code 0)
        if result.returncode != 0:
            logging.error(f"Error running mediainfo: {result.stderr}")
            return None  # extraction failed

        # Parse the output line by line to find the "Duration" field
        for line in result.stdout.splitlines():
            match = re.match(r"Duration\s+:\s+(\d{2,}:\d{2}:\d{2})", line)  # anchored: Source_Duration must not match; 100+ hour runtimes allowed
            if match:
                return match.group(1)  # Return the captured duration
        logging.error(f"No hh:mm:ss Duration field found in mediainfo output for: "
                      f"{shown_name(os.fspath(file_path))}")
        return None  # no parseable duration
    except RuntimeReadError:
        raise
    except subprocess.TimeoutExpired:
        # never blamed on the file or the VPN: a timeout alone shows neither
        raise RuntimeReadError(
            f"MediaInfo timed out reading {media} ({RUNTIME_READ_LIMIT}-second limit) - run "
            f"again, and if it repeats try on-site or through Screen Sharing; nothing was "
            f"changed for it")
    except Exception as e:
        # Handle unexpected exceptions and log an error
        logging.error(f"Error extracting duration: {e}")
        return None  # extraction failed

def get_refid(client, query):
    """
    Resolve a Component Unique Identifier to EXACTLY ONE verified archival object.

    The shared client does the hardened lookup (every search candidate fetched
    and required to match component_id exactly, inside our resource, at item
    level, across all result pages). This wrapper translates the Lookup into
    the tuple this script reports on.

    Args:
        client (ASpaceClient): Authenticated shared client.
        query (str): The directory name / catalog number (e.g., JPC_AV_00001).
    Returns:
        tuple: (ref_id, archival_object_id, problem). problem is None only on
        a verified single match; otherwise it says WHY resolution failed
        ("search failed...", "no item-level record...", "N item-level
        records...") so callers can report accurately instead of conflating
        a transient search failure with a genuinely missing record. A record
        at another level (a file, a series) never counts, so the wording
        names the item level. Fail closed on any problem.
    """
    found = item_lookup(client, query)
    if found.status == "failed":
        return None, None, f"search failed - {found.problem}"
    if found.status == "none":
        return None, None, ("no item-level record with this Component Unique Identifier "
                            "in the resource")
    if found.status == "multiple":
        return None, None, (f"{found.count} item-level records share this Component Unique "
                            f"Identifier - clean up duplicates in ArchivesSpace first")
    if found.status == "no_refid":
        return None, None, "matched record has no ref_id"
    if found.status == "bad_refid":
        return None, None, "matched record has an invalid ArchivesSpace ref_id (not shown)"
    logging.info(f"Verified archival object with Component Unique Identifier '{query}'")
    logging.info(f"Title: {shown_title(found.title)}")
    return found.ref_id, found.object_id, None


def shown_title(title):
    """A record's title as the screen and log show it (T-193): text as it
    is, quoted with Python's escapes (repr) only when it holds an
    unprintable character - a newline, a terminal escape. Anything that is
    not text (a dict, a list, a number from a malformed reply) is never
    shown: a placeholder stands in, and the record is not refused for it."""
    if title is None or title == "":
        return "(no title)"
    if not isinstance(title, str):
        return "(not shown: the record's title is not text)"
    return title if title.isprintable() else repr(title)


# One item-level lookup, as a status rather than a message (T-193): found
# (with a valid ref_id), none, multiple, failed (the search itself did not
# complete - never "none"), no_refid, bad_refid. The ref_id is set only when
# found: a malformed one is never kept, so never shown.
ItemLookup = collections.namedtuple("ItemLookup",
                                    "status ref_id object_id count problem title")


def item_lookup(client, number):
    """Resolve a JPC_AV_xxxxx to exactly one verified item-level record (the
    shared client's hardened lookup) -> ItemLookup. Logs nothing: get_refid
    and the --check-stamped RefID check each say what they need."""
    lookup = client.find_archival_object(number, level="item")
    if lookup.status in ("failed", "none", "multiple"):
        return ItemLookup(lookup.status, None, None, lookup.count, lookup.problem, None)
    ref_id = lookup.record.get("ref_id")
    if not ref_id:
        return ItemLookup("no_refid", None, None, 1, None, None)
    if not isinstance(ref_id, str) or not REF_ID_RE.fullmatch(ref_id):
        # The ref_id becomes part of a directory (and media) name: it must be
        # a single safe filename component - ArchivesSpace generates 32 hex
        # characters, and anything else is a malformed record, not a name.
        # The value itself is not shown: it came from a reply.
        return ItemLookup("bad_refid", None, None, 1, None, None)
    return ItemLookup("found", ref_id, lookup.uri.rstrip("/").rsplit("/", 1)[-1], 1, None,
                      lookup.record.get("title"))      # raw: shown only through shown_title

# An ArchivesSpace-generated ref_id: 32 lowercase hex characters. Enforced
# before a ref_id is ever used in a filesystem path.
REF_ID_RE = re.compile(r"[0-9a-f]{32}")

# A processable directory is named exactly like a catalog number. Substring
# matching ("JPC_AV" in name) used to catch things like JPC_AV_NOTES and send
# them to ArchivesSpace as lookups.
JPC_AV_DIR_RE = re.compile(r"^JPC_AV_[0-9]+$")  # ASCII digits only

# The name this tool gives a folder: the catalog number, then _refid_ and the
# record's ref_id (REF_ID_RE). A -d run skips such a folder without reading
# it, and counts it (T-193). Full match only: a near miss is not counted.
STAMPED_DIR_RE = re.compile(r"JPC_AV_[0-9]+_refid_[0-9a-f]{32}")


UNCHECKED = "could not be checked: "


def entry_look(path, gone=None):
    """What an entry is, without following a symlink: "folder", "symlink,
    not followed", "not a folder", or UNCHECKED + the reason (its type is
    then unknown: never taken as a folder, nor as not one). With `gone`, an
    entry that is not there - no such entry, or a path through something
    that is not a folder - is `gone` instead of UNCHECKED. -> (kind, the
    folder's (device, inode), or None when it is not a folder)."""
    try:
        st = os.lstat(path)
    except OSError as e:
        if gone is not None and isinstance(e, (FileNotFoundError, NotADirectoryError)):
            return gone, None
        return f"{UNCHECKED}{e.strerror or type(e).__name__}", None
    if stat.S_ISLNK(st.st_mode):
        return "symlink, not followed", None
    if stat.S_ISDIR(st.st_mode):
        return "folder", (st.st_dev, st.st_ino)
    return "not a folder", None


def entry_kind(path, gone=None):
    """entry_look's kind alone."""
    return entry_look(path, gone)[0]


def shown_name(name):
    """A name (or path) read from disk, shown so that two different names
    never look alike, on screen or in the log: as it is when it is plain
    text, else quoted with Python's escapes (repr) - a leading or trailing
    space, a double space, a backslash, a quote or bracket, a newline, a
    terminal escape or any other unprintable character. Display only: the
    real name is what the disk is asked about."""
    plain = (name and name.strip(" ") == name and "  " not in name
             and all(c.isprintable() and c not in "\\'\"()" for c in name))
    return name if plain else repr(name)


def unchecked_note(entry, number, reason):
    """A check for another folder for `number` that did not finish: an entry
    named exactly like a folder already stamped for it, whose type could not
    be checked - so never called a folder, nor a duplicate (T-193).
    -> (what happened, what to make readable)."""
    return (f"could not check {shown_name(entry)} ({reason}), named like another folder for "
            f"{number} already stamped with a RefID", "that entry can be checked")


def unchecked_bare_note(entry, number, reason):
    """--check-stamped: a check for another folder for `number` that did not
    finish - an entry named exactly `number` (not stamped) whose type could
    not be checked: never followed, never called a folder or a duplicate,
    but it protects the folder stamped for that number (T-193).
    -> as unchecked_note."""
    return (f"could not check {shown_name(entry)} ({reason}), named like another folder for "
            f"{number}", "that entry can be checked")


def unlisted_note(parent, number, reason):
    """A check for another folder for `number` that did not finish: the
    folder holding a --single target could not be listed. -> as unchecked_note."""
    return (f"could not check {shown_name(parent)} for another folder for {number} ({reason})",
            "that folder can be listed")


def unchecked_target(path, reason, checked=False, notes=()):
    """The refusal of a JPC_AV_xxxxx target whose own type could not be
    checked (T-193): never followed, so never called a folder, a symlink or
    a duplicate, and nothing read for it. `checked`: a --check-stamped run,
    whose RefID check may have read the record - so the refusal says only
    that nothing was measured or changed. `notes`: the checks for another
    folder for it that did not finish either (unlisted_note) - said too, so
    the refusal is the one place that tells what to make readable."""
    left = ("no runtime was read and no changes were made to this item" if checked else
            "its ArchivesSpace record was not read, and no changes were made to this item")
    number = os.path.basename(path)
    also = (f"The check for another folder for {number} did not finish either: "
            f"{unfinished_text(notes)}. " if notes else "")
    fixes = "".join(f" and {fix}" for _, fix in notes)
    return (f"{number}: could not check {shown_name(path)} ({reason}) - whether it is a folder "
            f"or a symlink is not known, so it was left alone: {left}. {also}Make sure it can "
            f"be checked{fixes}, then run again")


def unchecked_target_note(path, number, reason):
    """A check for another folder for `number` that did not finish: another
    --single target named `number` whose type could not be checked
    (unchecked_target). -> as unchecked_note."""
    return (f"could not check another target named {number}, {shown_name(path)} ({reason})",
            "that entry can be checked")


def unfinished_text(notes):
    """The notes (unchecked_note / unlisted_note), as the refusals say them."""
    return "; ".join(text for text, _ in notes)


def twin_problem(paths, stamped, notes=()):
    """The refusal of a JPC_AV_xxxxx folder (paths[0]) that is not, or may not
    be, the only folder for its JPC_AV_xxxxx (T-193): `paths` lists every
    folder known to claim it, this folder first, each shown safely;
    `stamped` of them carry a RefID. `notes` are the checks for another
    folder that did not finish (unchecked_note, unlisted_note): never
    counted as folders, and with them the count is "at least". With no
    other folder known, the notes alone are the reason. It names no folder
    as the right one and advises nothing destructive: an empty stamped
    folder may be a failed rename's placeholder, which only that run's log
    can confirm. Says that no changes were made to THIS item - other items
    in the run may have been changed."""
    number = os.path.basename(paths[0])
    fix = notes[0][1] if len(notes) == 1 else "each place that could not be checked can be read"
    if len(paths) < 2:
        return (f"{number}: {unfinished_text(notes)}, so this folder was left alone: its "
                f"ArchivesSpace record was not read, and no changes were made to this item. "
                f"Make sure {fix}, then run again")
    which = "the stamped one its RefID" if stamped == 1 else "the stamped ones their RefIDs"
    more = (f"Not every place could be checked: {unfinished_text(notes)}, so there may be "
            f"more. " if notes else "")
    first = f"make sure {fix}, then " if notes else ""
    return (f"{number} is in {'at least ' if notes else ''}{len(paths)} folders: "
            f"{', '.join(shown_name(p) for p in paths)}. {more}The tool cannot tell which one "
            f"is right, so it left this folder alone: its ArchivesSpace record was not read, "
            f"and no changes were made to this item. Before rerunning, {first}compare the "
            f"folders and find out which run gave {which}. A rename that failed part way may "
            f"have left a placeholder: that run's log names it and says how to recover")


# ---------------------------------------------------------------------------
# --check-stamped (T-193): a run that also takes in the folders already
# stamped with a RefID. Every RefID stamp in the selection - folder names and
# media file names - is checked before any runtime is read: a malformed stamp,
# or a media stamp for another JPC_AV_xxxxx than its folder's, fails on its
# name alone, never looked up; each remaining stamp is looked up in
# ArchivesSpace by its JPC_AV_xxxxx. One that fails, does not match or cannot
# be confirmed stops the whole run. (An unstamped media file named for another
# item refuses only its own folder, later.) A stamped folder keeps its names
# and can get its record update; with --dry-run the run is a preview, without
# it the PLAN asks for yes, and each approved folder is checked again just
# before it is changed.
# ---------------------------------------------------------------------------
CHECK_NO_UPDATE = ("--check-stamped cannot be combined with --no-update: checking a stamped "
                   "folder means reading its record and its media file's runtime")
# A second target option: argparse would keep only the last one, quietly
# dropping the folders named first - in a --check-stamped preview, a bad
# stamp among them could then go unseen. Refused there (exit 2).
CHECK_REPEATED = {
    "single": "--single was given more than once - give all folder paths after one --single",
    "directory": "-d/--directory was given more than once - give one batch folder",
}
STAMP_MARK = "_refid_"
MALFORMED_STAMP = "Malformed RefID stamp: not JPC_AV_<digits>_refid_<32 lowercase hex>"
# What the stop says for a JPC_AV_xxxxx whose lookup did not give one record
# with a valid RefID - by status, never from a reply's text.
LOOKUP_LINES = {
    "none": ["No item-level record with this Component Unique Identifier", "in the resource"],
    "failed": ["The ArchivesSpace search failed, so this RefID could not be",
               "confirmed - check the connection and run again"],
    "no_refid": ["The item record has no RefID"],
    "bad_refid": ["The item record has an invalid ArchivesSpace RefID (not shown)"],
}


LOST_RECORD = "its item record could no longer be confirmed after the RefID check"


class IdentityLost(Exception):
    """--check-stamped: an identity the run relies on could no longer be
    confirmed - a stamped folder's item record (its lookup or fetch failed,
    or gave another record), a stamped folder that could no longer be
    checked, or a media file found with a RefID stamp that could not be
    confirmed. All remaining work stops there; what was done stands.
    `problem`: what is said of the folder (after its name), `summary`: the
    stop's own words; both default to the item record's."""

    def __init__(self, detail, problem=None, summary=None):
        super().__init__(detail)
        self.problem = problem or f"{LOST_RECORD} ({detail})"
        self.summary = summary or LOST_RECORD


def stamp_bearing(name):
    """True when a name claims a RefID stamp: it starts JPC_AV_ and holds
    _refid_ in any capitalization. Whether the stamp is well formed is
    stamp_parts' question."""
    return name.startswith("JPC_AV_") and STAMP_MARK in name.lower()


def stamp_parts(name):
    """(JPC_AV_xxxxx, ref_id) of a well-formed stamped name, else None.
    ASCII digits and lowercase hex only; nothing is normalized."""
    if not STAMPED_DIR_RE.fullmatch(name):
        return None
    number, _, ref_id = name.partition(STAMP_MARK)
    return number, ref_id


def stamp_number(name):
    """The JPC_AV_xxxxx a stamp-bearing name claims: what comes before its
    first _refid_, in any capitalization - a malformed name too."""
    return name[:name.lower().find(STAMP_MARK)]


def refid_line(label, value):
    """One aligned RefID line of the stop: 'Folder RefID  <ref_id>'."""
    return f"{label} RefID".ljust(12) + "  " + value


def media_entries(names, fmt):
    """The entries of a raw listing named like this format's media (macOS
    ._ files left out), sorted: (name, stem) - whatever each entry turns
    out to be."""
    exts = tuple(ext.lower() for ext in fmt["extensions"])
    found = []
    for name in sorted(names):
        if name.startswith("._"):
            continue
        ext = next((e for e in exts if name.lower().endswith(e)), None)
        if ext:
            found.append((name, name[:-len(ext)]))
    return found


def media_listing(dir_path, number, fmt):
    """The raw listing --check-stamped reads a folder's media names from,
    never following a link. -> {"where": the media's folder relative to
    dir_path ("" or access_<number>), "names": the listing (None when it
    could not be listed), "problem": why not, "no_subdir": True when an
    optical folder has no access_ folder}."""
    where = fmt["media_subdir"].format(name=number) if fmt["media_subdir"] else ""
    search = os.path.join(dir_path, where) if where else dir_path
    listing = {"where": where, "names": None, "problem": None, "no_subdir": False}
    if where:
        kind = entry_kind(search, gone="missing")
        if kind in ("missing", "not a folder"):
            listing.update(names=[], no_subdir=True)
            return listing
        if kind == "symlink, not followed":
            listing["problem"] = f"{shown_name(search)} is a symlink, not followed"
            return listing
        if kind.startswith(UNCHECKED):
            listing["problem"] = (f"{shown_name(search)} could not be checked "
                                  f"({kind[len(UNCHECKED):]})")
            return listing
    try:
        listing["names"] = os.listdir(search)
    except OSError as e:
        listing["problem"] = (f"{shown_name(search)} could not be listed "
                              f"({e.strerror or type(e).__name__})")
    return listing


def find_checked_media(dir_path, number, fmt, listing):
    """The one media file of a folder stamped with a RefID (--check-stamped),
    from the listing fresh_media_stamps just read: named <number> or
    <number>_refid_<ref_id> - every stamp in it already matched the record -
    exactly one, and a regular file by lstat: never followed, never chosen
    among several, nothing deleted. -> (path relative to dir_path, problem)."""
    where = listing["where"]
    if listing["no_subdir"]:
        return None, f"no {where}/ directory found - not a completed optical-disc transfer?"
    entries = media_entries(listing["names"], fmt)
    title_re = re.compile(re.escape(number) + r"_title[0-9]+")
    titles = [name for name, stem in entries if title_re.fullmatch(stem)]
    if titles:
        return None, (f"multi-title disc ({', '.join(shown_name(f) for f in titles)}) - no "
                      f"single runtime to record; handle manually")
    if not entries:
        return None, f"no {'/'.join(fmt['extensions'])} file found"
    if len(entries) > 1:
        stamped = [name for name, stem in entries if stamp_bearing(stem)]
        why = (" - one carries this item's RefID and one does not, so a rename may have "
               "stopped part way; inspect the folder by hand before rerunning"
               if stamped and len(stamped) < len(entries) else " - expected exactly one")
        return None, (f"{len(entries)} media files found "
                      f"({', '.join(shown_name(n) for n, _ in entries)}){why}")
    name, stem = entries[0]
    if not stamp_bearing(stem) and stem != number:
        hint = (" (names differ only in upper/lower case - fix the file's case)"
                if stem.lower() == number.lower() else " - misfiled content?")
        return None, (f"media file {shown_name(name)} does not match the folder's {number}"
                      f"{hint} (nothing written)")
    try:
        st = os.lstat(os.path.join(dir_path, where, name))
    except OSError as e:
        return None, (f"{shown_name(name)} could not be checked "
                      f"({e.strerror or type(e).__name__}) - it was not read")
    if stat.S_ISLNK(st.st_mode):
        return None, (f"{shown_name(name)} is a symlink - refusing (place the real file in "
                      f"this directory instead)")
    if not stat.S_ISREG(st.st_mode):
        return None, f"{shown_name(name)} is not a regular file - refusing"
    if stamp_bearing(stem) and st.st_size == 0:
        return None, (f"{shown_name(name)} is empty (0 bytes) - not the media, probably a "
                      f"placeholder left by an earlier run. Locate the actual media file and "
                      f"verify it before retrying (nothing was deleted)")
    return (os.path.join(where, name) if where else name), None


# What a --check-stamped run - or a --rename-media / --rename-mkv run, at a
# folder's first look - says of a target folder whose own type changed after
# it was selected (target_type_problem).
# "another folder": a folder again, but not the one first looked at in this
# planning (another device or inode).
TARGET_GONE = {"gone": "the folder is no longer there - nothing was changed for it",
               "symlink, not followed": ("the folder is now a symlink - not followed; nothing "
                                         "was changed for it"),
               "not a folder": "it is no longer a folder - nothing was changed for it",
               "another folder": "the folder is now a different folder - nothing was changed "
                                 "for it"}
# The same, said after the folder's record was saved: the update stands.
TARGET_NOW = {"gone": "the folder is no longer there",
              "symlink, not followed": "the folder is now a symlink - not followed",
              "not a folder": "it is no longer a folder",
              "another folder": "the folder is now a different folder"}
SAVED_KEPT = "nothing was renamed (the record update is kept)"
# The same, said once the checksum files of --rename-media were read: they
# may have been read through a change made meanwhile, the runtime was not.
TARGET_BY_CHECKSUMS = {"gone": "the folder was no longer there",
                       "symlink, not followed": "the folder had become a symlink",
                       "not a folder": "it was no longer a folder",
                       "another folder": "the folder had been replaced by a different folder"}
NOT_MEASURED = "its runtime was not read and nothing was changed for it"
# The same, said once its media files were listed, or just before its runtime
# is read: the read is stopped there. What was read before - the listing -
# may have come through the change, so no claim is made about it.
READ_WHEN = {"listed": "once its media files were listed",
             "runtime": "just before its runtime was to be read"}
READ_STOPPED = "the runtime read was stopped and nothing was changed for it"
MEDIA_STAMP_LOST = "a media file there carries a RefID stamp that could not be confirmed"
# The recheck after yes (plan_folder's `planned_identity`): another folder is
# where the folder the PLAN showed was - nothing of the PLAN applies to it.
NOT_PLANNED = ("the folder is now a different folder from the one the PLAN showed - nothing was "
               "changed for it; rerun to see its current changes")


def target_type_problem(dir_path, directory, stamp, saved=False, after_checksums=False,
                        before_read=None, prep=None):
    """--check-stamped: a folder's own type, by lstat - never followed -
    each time a folder is planned: before its record is looked up, again
    once the lookup is done and before anything in it is read, before and
    after the checksum files of --rename-media are read (`after_checksums`:
    before the runtime is read), and again after the runtime read and the
    record fetch, before the record can be saved; and, once its record was
    saved (`saved`), before anything is renamed. `before_read`: once its
    media files were listed ("listed"), and just before its runtime is read
    ("runtime") - a refusal then says the read was stopped, nothing about
    what was read before it. `prep`: the folder's plan - the first check
    keeps the folder's (device, inode) there ("identity"), and each later
    one, through the save and the renames (folder_now), compares with it:
    another folder in its place is refused like a symlink. Without
    --check-stamped, the first look of a --rename-media / --rename-mkv
    planning is this check too (stamp None). -> a refusal of
    the folder (gone, now a symlink, not a folder, or another folder) or
    None. A stamped folder whose type cannot be checked raises IdentityLost:
    its stamp can no longer be confirmed. An ordinary one is refused. Each
    check is one lstat: it narrows the time for a change, it cannot rule
    one out between two filesystem calls."""
    kind, identity = entry_look(dir_path, gone="gone")
    if kind == "folder" and prep is not None:
        if prep.get("identity") is None:
            prep["identity"] = identity
        elif identity != prep["identity"]:
            kind = "another folder"
    if kind == "folder":
        return None
    if kind.startswith(UNCHECKED):
        why = kind[len(UNCHECKED):]
        if stamp:
            raise IdentityLost(why, problem=(f"the folder could not be checked again ({why}), so "
                                             f"its RefID stamp can no longer be confirmed"),
                               summary="the stamped folder could no longer be checked")
        if saved:
            return (f"{shown_name(directory)}: after its record was updated, the folder could not "
                    f"be checked ({why}); {SAVED_KEPT}")
        if after_checksums:
            return (f"{shown_name(directory)}: the folder could not be checked after its checksum "
                    f"files were read ({why}) - {NOT_MEASURED}")
        if before_read:
            return (f"{shown_name(directory)}: the folder could not be checked "
                    f"{READ_WHEN[before_read]} ({why}) - {READ_STOPPED}")
        return f"{shown_name(directory)}: the folder could not be checked ({why}) - nothing was " \
               f"changed for it"
    if saved:
        return f"{shown_name(directory)}: after its record was updated, {TARGET_NOW[kind]}; " \
               f"{SAVED_KEPT}"
    if after_checksums:
        return (f"{shown_name(directory)}: {TARGET_BY_CHECKSUMS[kind]} by the time its checksum "
                f"files were checked - {NOT_MEASURED}")
    if before_read == "listed":
        return (f"{shown_name(directory)}: {TARGET_BY_CHECKSUMS[kind]} {READ_WHEN['listed']} "
                f"(the listing may have been read through that change) - {READ_STOPPED}")
    if before_read:
        return f"{shown_name(directory)}: {TARGET_BY_CHECKSUMS[kind]} {READ_WHEN[before_read]} " \
               f"- {READ_STOPPED}"
    return f"{shown_name(directory)}: {TARGET_GONE[kind]}"


def fresh_media_stamps(dir_path, directory, number, fmt, expected, stamped):
    """--check-stamped, each time a folder is planned: its media listed
    afresh - never the listing an earlier check read - and every RefID stamp
    in it checked before a media file is chosen (or several refused). A
    stamp that is malformed, names another JPC_AV_xxxxx, or does not carry
    `expected` - the folder stamp the RefID check confirmed (`stamped`), or
    an ordinary folder's record's RefID (None when that record could not be
    looked up) - cannot be confirmed: IdentityLost, which stops the run.
    -> (the listing, a refusal of this folder or None): a listing that
    failed, or in an ordinary folder a media file already stamped with its
    record's RefID, refuses the folder alone."""
    listing = media_listing(dir_path, number, fmt)
    held = confirm_media_stamps(listing["names"] or [], listing["where"], number, fmt,
                                expected, stamped)
    if listing["problem"]:
        return listing, (f"{shown_name(directory)}: its media could not be checked - "
                         f"{listing['problem']} - so this folder was left alone: nothing was "
                         f"changed for this item. Make sure the media can be checked, then run "
                         f"again")
    return listing, held_refusal(directory, held) if held else None


def confirm_media_stamps(names, where, number, fmt, expected, stamped):
    """--check-stamped: every RefID stamp among the media names of a raw
    listing (`where`: the folder it lists, relative to the item folder),
    checked before the listing is used for anything. A stamp that cannot be
    confirmed raises IdentityLost (see fresh_media_stamps). -> in an
    ordinary folder (not `stamped`), the first media name already stamped
    with `expected`, else None."""
    held = None
    for name, stem in media_entries(names, fmt):
        if not stamp_bearing(stem):
            continue
        parts = stamp_parts(stem)
        if parts is None:
            why = "its stamp is malformed (not JPC_AV_<digits>_refid_<32 lowercase hex>)"
        elif parts[0] != number:
            why = f"it is named for {parts[0]}, not {number}"
        elif expected is None:
            why = "its item record could not be looked up, so the RefID cannot be checked"
        elif parts[1] != expected:
            why = f"its RefID {parts[1]} is not the item record's {expected}"
        else:
            if not stamped:
                held = held or name
            continue
        shown = shown_name(os.path.join(where, name) if where else name)
        raise IdentityLost(why, problem=f"media file {shown} carries a RefID stamp that could not "
                                        f"be confirmed - {why}", summary=MEDIA_STAMP_LOST)
    return held


def held_refusal(directory, held):
    """The refusal of an ordinary folder holding `held`, a media file already
    stamped with its record's RefID."""
    return (f"{shown_name(directory)}: holds {shown_name(held)}, which already carries this "
            f"item's RefID, but the folder's name has none - a rename may have stopped part "
            f"way, so this folder was left alone: nothing was changed for this item. Inspect "
            f"the folder by hand, with the log of the run that renamed the media file, before "
            f"rerunning")


def checked_twin_problem(number, paths, stamps, notes=()):
    """twin_problem for a --check-stamped run: `paths` (this folder first)
    all claim `number`, and the `stamps` RefID stamps among them were checked
    and match its item record. Says only that nothing was measured or
    changed for this item: the check read its record."""
    fix = notes[0][1] if len(notes) == 1 else "each place that could not be checked can be read"
    if len(paths) < 2:
        return (f"{number}: {unfinished_text(notes)}, so this folder was left alone: no runtime "
                f"was read and no changes were made to this item. Make sure {fix}, then run "
                f"again")
    checked = ("the RefID stamp was checked against ArchivesSpace and matches its item record"
               if stamps == 1 else
               "the RefID stamps were checked against ArchivesSpace and match its item record")
    which = "the stamped one its RefID" if stamps == 1 else "the stamped ones their RefIDs"
    more = (f"Not every place could be checked: {unfinished_text(notes)}, so there may be "
            f"more. " if notes else "")
    first = f"make sure {fix}, then " if notes else ""
    return (f"{number} is in {'at least ' if notes else ''}{len(paths)} folders: "
            f"{', '.join(shown_name(p) for p in paths)}. {more}The tool cannot tell which one "
            f"is right, so it left this folder alone: {checked}, but no runtime was read and "
            f"no changes were made to this item. Before rerunning, {first}compare the folders "
            f"and find out which run gave {which}. A rename that failed part way may have left "
            f"a placeholder: that run's log names it and says how to recover")


def found_conflict(number, named, found, notes=()):
    """--check-stamped with --single: the refusal of a named ordinary folder
    for `number` when another ordinary folder for it was found, not named -
    beside another path given for that number (T-193). `named`: the named
    folders for it, this one first; `found`: those only found. Says which
    is which, so only the named ones read as selected, and names none as
    right. `notes`: checks for another folder that did not finish."""
    listed = ", ".join([f"{shown_name(p)} (named with --single)" for p in named]
                       + [f"{shown_name(p)} (not named: found beside another path given for "
                          f"{number})" for p in found])
    more = (f"Not every place could be checked: {unfinished_text(notes)}, so there may be "
            f"more. " if notes else "")
    count = len(named) + len(found)
    return (f"{'At least ' if notes else ''}{count} folders claim {number}: {listed}. {more}"
            f"They would all update the same ArchivesSpace record, and the tool cannot tell "
            f"which one is right, so it left this folder alone: no runtime was read and no "
            f"changes were made to this item. Compare them, then process only the right one")


def check_stamps(client, folders, fmt):
    """The RefID check of a --check-stamped run, before any runtime is read.
    `folders`: every folder in the selection (and, with --single, every
    folder beside a target that claims its JPC_AV_xxxxx), each a dict with
    path, number, ref (its folder stamp, or None) and shown (how the stop
    names it). Each folder's media names are listed - never followed - and
    every stamp is checked: a malformed one, or a media stamp for another
    JPC_AV_xxxxx than its folder's, is a problem on its name alone, never
    looked up; each remaining stamp's JPC_AV_xxxxx is looked up once, never
    its stamped name. -> (problems for the stop, each folder's listing, the
    ordinary folders holding a media file already stamped with their
    record's RefID, the number of stamps checked, and for each JPC_AV_xxxxx
    whose stamps matched, the archival object ID the check confirmed - a
    later lookup must give that same object)."""
    problems, listings, claims, held, identities = [], {}, [], {}, {}
    for f in folders:
        if f["ref"]:
            claims.append({"folder": f, "kind": "folder", "number": f["number"],
                           "ref": f["ref"], "shown": shown_name(f["shown"])})
        listing = listings[f["path"]] = media_listing(f["path"], f["number"], fmt)
        for name, stem in media_entries(listing["names"] or [], fmt):
            if not stamp_bearing(stem):
                continue
            shown = shown_name(os.path.join(f["shown"], listing["where"], name))
            on_folder = [refid_line("Folder", f["ref"])] if f["ref"] else []
            parts = stamp_parts(stem)
            if parts is None:
                problems.append({"shown": shown, "kind": "media",
                                 "lines": [MALFORMED_STAMP + name[len(stem):]]})
            elif parts[0] != f["number"]:
                problems.append({"shown": shown, "kind": "media",
                                 "lines": [f"The media file is named for {parts[0]}, not "
                                           f"{f['number']}", refid_line("Media", parts[1])]
                                 + on_folder})
            else:
                claims.append({"folder": f, "kind": "media", "number": parts[0],
                               "ref": parts[1], "shown": shown, "name": name})
    if not claims:
        return problems, listings, held, 0, identities
    env = (aspace_client.ACTIVE_ENV or "").upper()
    logging.info(f"Checking {len(claims)} RefID stamp{'' if len(claims) == 1 else 's'} against "
                 f"ArchivesSpace ({env}) before any runtime is read")
    with quiet_screen():
        found = {}
        for number in sorted({c["number"] for c in claims}):
            found[number] = item_lookup(client, number)
        for c in claims:
            result, folder = found[c["number"]], c["folder"]
            if c["kind"] == "folder":
                refs = [refid_line("Folder", c["ref"])]
                head = "RefID mismatch: the folder's RefID is not its item record's"
            else:
                refs = [refid_line("Media", c["ref"])] + (
                    [refid_line("Folder", folder["ref"])] if folder["ref"] else [])
                head = "RefID mismatch: the media file's RefID is not its item record's"
            if result.status == "found" and result.ref_id == c["ref"]:
                # a folder stamp confirms the folder's name, never its media
                unlisted = c["kind"] == "folder" and listings[folder["path"]]["problem"]
                FILE_LOG.info(f"RefID stamp confirmed: {c['shown']} - the item record for "
                              f"{c['number']}"
                              + (" (its media could not be checked)" if unlisted else ""))
                identities[c["number"]] = result.object_id
                if c["kind"] == "media" and not folder["ref"]:
                    held[folder["path"]] = c["name"]
                continue
            if result.status == "found":
                lines = [head] + refs + [refid_line("Item", result.ref_id)]
            elif result.status == "multiple":
                lines = [f"{result.count} item-level records share this Component Unique "
                         f"Identifier:", "clean up the duplicates in ArchivesSpace first"] + refs
            else:
                lines = LOOKUP_LINES[result.status] + refs
            problems.append({"shown": c["shown"], "kind": c["kind"], "lines": lines})
    return problems, listings, held, len(claims), identities


def print_stamp_stop(problems, target, media_unchecked=()):
    """The stop of a --check-stamped run: every RefID stamp that could not be
    confirmed, then - apart, never counted with them - each folder whose
    media could not be checked ((shown, why)), then that nothing was
    written, renamed or measured. No PLAN and no RESULT follow it."""
    kinds = {p["kind"] for p in problems}
    noun = ("stamped folder" if kinds == {"folder"} else
            "stamped media file" if kinds == {"media"} else "RefID stamp")
    count = len(problems)
    print_section(f"STOPPED BEFORE WRITING - {count} {noun}{'' if count == 1 else 's'} "
                  f"could not be confirmed")
    if "PRODUCTION" in target:
        target = f"{Colors.RED}{Colors.BOLD}{target}{Colors.RESET}"
    print(f"  Target  {target}")
    for problem in sorted(problems, key=lambda p: p["shown"]):
        print(f"\n  {Colors.BOLD}{problem['shown']}{Colors.RESET}")
        for line in problem["lines"]:
            print(f"      {line}")
    if media_unchecked:
        print(f"\n  Also, the media of {len(media_unchecked)} folder"
              f"{'' if len(media_unchecked) == 1 else 's'} could not be checked "
              f"(not counted above):")
        for shown, why in sorted(media_unchecked):
            print(f"\n  {Colors.BOLD}{shown}{Colors.RESET}")
            print(f"      Its media could not be checked: {why}")
    print(f"\n  {Colors.BOLD}Nothing written to ArchivesSpace. Nothing renamed. No runtime "
          f"was read.{Colors.RESET}")
    print("  Leave these names as they are; --help says how to check them.")


def shell_word(arg):
    """One argument of the logged command, quoted as a shell takes it, on one
    line: shlex.quote, or - when it holds a character that cannot be shown
    (a newline, a tab, a terminal escape, a no-break space) - ANSI-C
    quoting $'...' with that character escaped as its bytes on disk (\\xHH
    each), so a copied command names the same folder: \\xa0 alone would be
    one byte, where a path holds a no-break space as two. Display only: the
    tool itself is handed the real argument."""
    if all(c.isprintable() for c in arg):
        return shlex.quote(arg)
    escapes = {"\\": "\\\\", "'": "\\'", "\n": "\\n", "\t": "\\t", "\r": "\\r"}
    out = []
    for c in arg:
        if c in escapes:
            out.append(escapes[c])
        elif c.isprintable():
            out.append(c)
        else:
            out.append("".join(f"\\x{b:02x}" for b in os.fsencode(c)))
    return "$'" + "".join(out) + "'"


PHYSICAL_DETAILS_DEFAULT = "SD video, color, sound"

# Media formats this script processes - ONE format per run, selected by CLI
# flag (default .mkv). Each entry drives discovery, the exactly-one check,
# renaming, and whether the video physical_details default applies.
#
#   media_subdir: where the media lives relative to the catalog directory
#     (None = top level, as the vrecord .mkv layout; "access_{name}" = the
#     optical-disc layout from makeiso-video.py, where the top level holds
#     the preservation .iso plus manifests/logs)
#   allow_media_rename: mp4 mode renames the TOP DIRECTORY ONLY - the access
#     manifest records the mp4's filename/path, so stamping files inside the
#     disc structure would break manifest references
#
# Future formats slot in here: audio (.wav/.mp3) with fill_physical_details
# False ("SD video, color, sound" is wrong for audio - staff curate those),
# and .iso is deferred until that workflow is decided.
MEDIA_FORMATS = {
    "mkv": {"extensions": (".mkv",), "fill_physical_details": True,
            "media_subdir": None, "allow_media_rename": True},
    "mp4": {"extensions": (".mp4",), "fill_physical_details": True,
            "media_subdir": "access_{name}", "allow_media_rename": False},
}
DEFAULT_MEDIA_EXTENSIONS = MEDIA_FORMATS["mkv"]["extensions"]


def find_media_file(dir_path, extensions=DEFAULT_MEDIA_EXTENSIONS, media_subdir=None,
                    checked=False, listing=None):
    """Locate exactly ONE media file in the directory, and require its
    basename to MATCH the directory name.

    Returns (filename, problem). filename is RELATIVE to dir_path (plain
    basename when the media sits at the top level, as in vrecord transfers -
    which also carry many sidecars and subdirectories, all invisible here;
    "access_<name>/<name>.mp4" for the optical layout). problem is None
    only when precisely one candidate
    exists AND it is named after the directory - zero, several, or a
    mismatched name is a fail-closed condition. Count alone is not enough:
    a misfiled JPC_AV_00001.mkv sitting alone inside JPC_AV_00002/ would
    otherwise write file 00001's runtime into record 00002 and stamp the
    file with 00002's ref_id - a silent cross-labeling that survives forever.

    media_subdir ("access_{name}") points discovery at the optical-disc
    layout, where the media lives one level down and the top level holds
    the preservation .iso, manifests and logs.

    checked (--check-stamped, an ordinary folder): a media name holding
    _refid_ here is not a stamp the RefID check could confirm (a stamp
    starts with the folder's JPC_AV_xxxxx, and those were all checked
    before this). The folder is refused with neutral advice - leave the
    names alone, inspect by hand - never told to rename or strip one.

    listing (--check-stamped): the media listing fresh_media_stamps just
    read and checked (media_listing). The media file is chosen from those
    very names - the folder is not listed a second time - so a name no
    stamp check saw can never be chosen or refused here.
    """
    expected = os.path.basename(os.path.normpath(dir_path))
    search_dir = dir_path
    rel_prefix = ""
    if media_subdir:
        subdir_name = media_subdir.format(name=expected)
        search_dir = os.path.join(dir_path, subdir_name)
        rel_prefix = subdir_name
        if listing is None:     # (with a listing, media_listing checked it by lstat)
            # By lstat, never followed: islink() reads False when its own
            # check fails, and isdir() would then follow a link (T-195).
            kind = entry_kind(search_dir, gone="missing")
            if kind == "symlink, not followed":
                return None, f"{subdir_name} is a symlink - refusing"
            if kind.startswith(UNCHECKED):
                return None, (f"{subdir_name} could not be checked ({kind[len(UNCHECKED):]}) - "
                              f"refusing (make sure it can be checked, then run again)")
            if kind != "folder":
                return None, (f"no {subdir_name}/ directory found - not a completed "
                              f"optical-disc transfer?")
    if listing is not None:
        if listing["problem"]:
            return None, listing["problem"]
        if listing["no_subdir"]:
            return None, (f"no {listing['where']}/ directory found - not a completed "
                          f"optical-disc transfer?")

    ext_tuple = tuple(ext.lower() for ext in extensions)
    # macOS AppleDouble sidecars (._foo.mkv, created by Finder on SMB/exFAT
    # transfers) are metadata, not media - without this filter every
    # directory in a freshly transferred batch would fail "2 media files".
    names = os.listdir(search_dir) if listing is None else listing["names"]
    entries = sorted(f for f in names if not f.startswith("._") and f.lower().endswith(ext_tuple))
    # Each media-named entry by lstat, never followed (T-195): islink() reads
    # False when its own check fails, and isfile() would then follow a link -
    # or, failing too, drop the entry, so that another file looked unique.
    # A symlinked media file must be refused loudly: mediainfo would measure
    # content OUTSIDE this directory and the rename would stamp the link -
    # the same cross-labeling/stranding hazard as symlinked directories. A
    # directory/FIFO/socket named *.mkv is not media - selecting one could
    # rename a non-file as though it were (--no-update --rename-mkv never
    # runs mediainfo, so nothing else would catch it). An entry no longer
    # there is left out, as before; one that cannot be checked refuses.
    linked, media_names, uncheckable = [], [], []
    for f in entries:
        try:
            mode = os.lstat(os.path.join(search_dir, f)).st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            uncheckable.append(f"{shown_name(f)} could not be checked "
                               f"({e.strerror or type(e).__name__})")
            continue
        if stat.S_ISLNK(mode):
            linked.append(f)
        elif stat.S_ISREG(mode):
            media_names.append(f)
    if linked:
        return None, (f"symlinked media present ({', '.join(shown_name(f) for f in linked)}) - "
                      f"refusing (place the real file in this directory instead)")
    if uncheckable:
        return None, (f"{', '.join(uncheckable)} - refusing (make sure "
                      f"{'it' if len(uncheckable) == 1 else 'they'} can be checked, then run "
                      f"again)")
    stamped = [f for f in media_names if "_refid_" in f]
    candidates = [f for f in media_names if "_refid_" not in f]

    # Multi-titleset discs: makeiso-video.py emits <name>_titleNN.mp4 per
    # titleset instead of one <name>.mp4. There is no single runtime to
    # write, so these are handled manually (decided 2026-08).
    title_re = re.compile(re.escape(expected) + r"_title[0-9]+$")
    titles = [f for f in candidates if title_re.fullmatch(os.path.splitext(f)[0])]
    if titles:
        return None, (f"multi-title disc ({', '.join(shown_name(f) for f in titles)}) - no single "
                      f"runtime to record; handle manually")

    if checked and stamped:
        one = len(stamped) == 1
        return None, (f"{', '.join(shown_name(f) for f in stamped)} "
                      f"{'has' if one else 'have'} _refid_ in the name but "
                      f"{'is' if one else 'are'} not named like this folder's media, so the "
                      f"RefID check could not confirm {'it' if one else 'them'} - this folder "
                      f"was left alone (no runtime was read). Leave the names as they are, and "
                      f"inspect the folder by hand with the log of the earlier run before "
                      f"rerunning")
    if stamped and candidates:
        # A leftover stamped file next to an unstamped one would end this run
        # with two media files claiming DIFFERENT refids in one directory -
        # the exact cross-labeling this guard exists to prevent.
        return None, (f"refid-stamped media already present "
                      f"({', '.join(shown_name(f) for f in stamped)}) alongside "
                      f"{', '.join(shown_name(f) for f in candidates)} - clean up the leftover "
                      f"from an earlier run first")
    if stamped and not candidates:
        # An EMPTY stamped file is no media: an earlier version left its
        # 0-byte placeholder under the new name when the media vanished
        # mid-run. Restoring that name would put the placeholder where the
        # media belongs - so say so, and delete nothing (empty alone does
        # not prove it is that placeholder).
        empty, unchecked = [], []
        for f in stamped:
            try:
                if os.stat(os.path.join(search_dir, f)).st_size == 0:
                    empty.append(f)
            except OSError as e:
                unchecked.append(f"{shown_name(f)}: {e.strerror or e}")
        if empty:
            return None, (f"only refid-stamped media present "
                          f"({', '.join(shown_name(f) for f in stamped)}), and "
                          f"{', '.join(shown_name(f) for f in empty)} "
                          f"{'is' if len(empty) == 1 else 'are'} empty "
                          f"(0 bytes) - not the media, probably a placeholder left by an "
                          f"earlier run. Do not restore its name: locate the actual media "
                          f"file and verify it before retrying (nothing was deleted)")
        if unchecked:
            return None, (f"only refid-stamped media present "
                          f"({', '.join(shown_name(f) for f in stamped)}), and "
                          f"its size could not be checked ({'; '.join(unchecked)}) - make "
                          f"sure it is the actual media, not an empty placeholder from an "
                          f"earlier run, before restoring its name")
        return None, (f"only refid-stamped media present "
                      f"({', '.join(shown_name(f) for f in stamped)}) - "
                      f"likely an interrupted earlier run; restore the original "
                      f"filename (remove the _refid_ suffix) and rerun")
    if not candidates:
        return None, f"no {'/'.join(extensions)} file found"
    if len(candidates) > 1:
        return None, (f"{len(candidates)} media files found "
                      f"({', '.join(shown_name(f) for f in candidates)}) "
                      f"- expected exactly one")
    base = os.path.splitext(candidates[0])[0]
    if base != expected:
        hint = (" (names differ only in upper/lower case - fix the file's case)"
                if base.lower() == expected.lower() else " - misfiled content?")
        return None, (f"media file {shown_name(candidates[0])} does not match directory name "
                      f"{expected}{hint} (nothing written)")
    return (os.path.join(rel_prefix, candidates[0]) if rel_prefix
            else candidates[0]), None


def _iter_duration_items(data):
    """Yield every Duration defined-list item across ALL phystech notes.

    Change detection and mutation must walk the exact same set of items - a
    record can carry several phystech notes (the CSV importer deliberately
    preserves extra same-type notes), and reading one note while writing
    another used to leave stale, conflicting Duration values behind.
    """
    for note in data.get("notes", []):
        if note.get("type") == "phystech" and note.get("jsonmodel_type") == "note_multipart":
            for subnote in note.get("subnotes", []):
                if subnote.get("jsonmodel_type") == "note_definedlist":
                    for item in subnote.get("items", []):
                        if item.get("label") == "Duration":
                            yield item


def duration_needs_update(data, runtime):
    """True when the record has no Duration yet, or any Duration item (in any
    phystech note) disagrees with the extracted runtime."""
    values = [item.get("value") for item in _iter_duration_items(data)]
    return (not values) or any(v != runtime for v in values)


def modify_phystech_note(data, runtime):
    """
    Set the Duration in the Physical Characteristics and Technical
    Requirements (phystech) note(s).

    Existing Duration items are updated IN PLACE, wherever they live: every
    Duration item in every phystech note gets the new value, so a record with
    several phystech notes can never keep a stale, conflicting Duration.
    Updating in place also preserves the surrounding structure - a defined
    list holding Duration alongside other items (e.g. Codec) keeps those
    items untouched. (Replacing whole defined lists used to delete them.)

    When no Duration exists anywhere, a new defined list is appended to the
    first phystech note (or a new phystech note is created), producing:
    phystech note > subnotes > Defined List > Item (Label: "Duration", Value: runtime)

    Works on the record it is given - the planning copy - and writes
    nothing: its log lines say "Would ...", because ArchivesSpace is only
    changed later, if the run goes ahead and the update is accepted.

    Forward-facing only: this targets phystech notes. It deliberately does NOT
    remediate any Duration entry left in a scopecontent note by older runs — that
    cleanup is handled separately.

    Args:
        data (dict): The original archival object JSON data.
        runtime (str): The video runtime in hh:mm:ss format.
    Returns:
        dict: The updated archival object JSON data.
    """
    # Update every existing Duration item in place (all phystech notes).
    updated = 0
    for item in _iter_duration_items(data):
        item["value"] = runtime
        updated += 1
    if updated:
        logging.info(f"Would update {updated} Duration item(s) in place: {runtime}")
        return data

    # No Duration anywhere yet - append a new defined list.
    # publish is stated explicitly: ArchivesSpace treats note-level publish
    # as optional and applies its own default when the key is absent, which
    # would leave the runtime's public visibility to configuration rather
    # than to this tool. Matches what the CSV importer writes.
    duration_defined_list = {
        "jsonmodel_type": "note_definedlist",
        "publish": True,
        "items": [{
            "jsonmodel_type": "note_definedlist_item",
            "label": "Duration",
            "value": runtime
        }]
    }

    if "notes" not in data:
        data["notes"] = []

    for note in data["notes"]:
        if note.get("type") == "phystech" and note.get("jsonmodel_type") == "note_multipart":
            # Existing phystech note - add the Duration defined list,
            # preserving any existing text (or other) subnotes.
            logging.info("Found existing Physical Characteristics and Technical Requirements note - would add a Duration defined list")
            note.setdefault("subnotes", []).append(duration_defined_list)
            logging.info(f"Would add Duration defined list to Physical Characteristics and Technical Requirements note: {runtime}")
            break
    else:
        # No phystech note exists - create a new one with just the duration
        logging.info("No existing Physical Characteristics and Technical Requirements note found - would create a new one")
        data["notes"].append({
            "jsonmodel_type": "note_multipart",
            "type": "phystech",
            "label": "",
            "publish": True,
            "subnotes": [duration_defined_list]
        })
        logging.info(f"Would create new Physical Characteristics and Technical Requirements note with Duration: {runtime}")

    return data

def set_extent_physical_details(data):
    """
    Fill BLANK physical_details fields with the collection default.

    Works on the planning copy and writes nothing (its log line says
    "Would set"). Never overwrites a non-blank value: deviations curated
    by staff in ArchivesSpace (e.g. 'BW, silent', 'HD video, color,
    sound') must survive reruns of this script. Overwriting
    unconditionally used to revert exactly the manual corrections the
    README tells staff to make.

    Args:
        data (dict): The original archival object JSON data.
    Returns:
        tuple: (updated data, number of extents filled)
    """
    if "extents" not in data or not data["extents"]:
        logging.warning("No extents found on archival object - skipping physical_details")
        return data, 0

    if len(data["extents"]) > 1:
        # The default describes the video carrier. On a multi-extent record we
        # can't tell which blank extents are video (one might be linear_feet),
        # so stamping them all would mislabel non-video extents. Leave every
        # blank alone for staff to curate (fail closed).
        logging.info("Multiple extents on record - leaving blank physical_details "
                     "for staff (default only applied to single-extent records)")
        return data, 0

    extent = data["extents"][0]
    current = (extent.get("physical_details") or "").strip()
    if not current:
        extent["physical_details"] = PHYSICAL_DETAILS_DEFAULT
        logging.info(f"Would set physical_details to '{PHYSICAL_DETAILS_DEFAULT}' on blank extent")
        return data, 1
    if current != PHYSICAL_DETAILS_DEFAULT:
        logging.info(f"Keeping existing physical_details: '{current}' (not overwritten)")
    return data, 0

def new_outcome(name):
    """What happened to one target, recorded as it happens (never read back
    from log text): the requested steps confirmed done and kept ("update",
    "media", "rename"; on a dry run, the steps it would take), the problem
    that stopped it, whether any step's result is uncertain, and any manual
    fix needed first. "assessed" is set only when the folder's whole
    assessment finished (apply_folder ran to its end): an outcome without
    it, and without a problem, was never assessed - never "already up to
    date"."""
    return {"name": name, "done": [], "problem": None, "uncertain": False,
            "manual": None, "unchanged": False, "assessed": False}


def outcome_category(outcome, dry_run):
    """Each target lands in exactly one category, in this order:
    unknown  - some step's result is uncertain
    partly   - some requested changes were made and kept, others were not
    failed   - no requested change was confirmed and kept; preparation or
               cleanup leftovers may remain - check NEEDS ATTENTION before
               rerunning
    current  - every requested step needed no change
    done     - every requested step succeeded"""
    if outcome["uncertain"]:
        return "unknown"
    if outcome["problem"]:
        return "partly" if outcome["done"] and not dry_run else "failed"
    return "done" if outcome["done"] else "current"


def plan_folder(client, parent_path, directory, fmt, no_update=False, no_rename=False,
                rename_mkv=False, verbose=False, stamp=None, checked=False,
                planned_identity=None):
    """Every read and check one folder needs before anything is written:
    (prep, None), or (None, problem). Read-only either way. The PLAN and
    the recheck just before writing both come from here, so what was shown
    and what gets written are worked out the same way.

    prep holds the verified record (ref_id, object id), the media file and
    its runtime, the Duration values the record holds now (every Duration
    item, in every phystech note), the physical_details before the fill,
    what would change, the record to write (built from the record fetched
    HERE, never from an earlier fetch), and the new folder (and media
    file) names. --no-update skips the runtime and the record fetch;
    --no-rename skips the rename-target checks.

    `stamp` (--check-stamped, a folder already stamped with a RefID): its
    JPC_AV_xxxxx and the RefID and archival object ID the check confirmed.
    The record is looked up by the JPC_AV_xxxxx and must still be that
    object, with that RefID, and the fetch that record - else IdentityLost,
    which stops the run. Nothing is renamed: the name is kept ("kept").

    `checked`: any folder of a --check-stamped run. Each time a folder is
    planned - for the PLAN, and again just before its changes - it is
    looked at afresh, never from an earlier read: first its own type, by
    lstat (gone, a symlink or not a folder: refused, never followed; a type
    that cannot be checked refuses an ordinary folder and stops the run at
    a stamped one), then a new listing of its media, every RefID stamp in it
    checked before a media file is chosen (fresh_media_stamps); its type is
    checked again once that listing is read and just before its runtime is
    read. Each check compares with the folder first looked at in this
    planning (its device and inode, prep["identity"]): another folder in
    its place is refused. With --rename-media (any run), the save and the
    renames are checked against that same identity; without
    --check-stamped, a folder whose identity cannot be established then
    (gone, a symlink, not a folder, or its type unknown) is refused before
    its record is looked up.

    `planned_identity`: the recheck after yes - the identity of the folder
    the PLAN showed. The folder planned now must be that same folder, or
    it is refused (NOT_PLANNED): another folder put in its place, even
    with the same names and runtime, never inherits the PLAN's approval.
    It is compared before anything in the folder is read for its runtime
    or written; with --check-stamped, after the stamps its media listing
    holds were checked, so a stamp there that cannot be confirmed still
    stops the run."""
    dir_path = os.path.join(parent_path, directory)
    prep = {"directory": directory, "parent": parent_path, "dir_path": dir_path,
            "refid": None, "object_id": None, "media": None, "runtime": None,
            "durations": (), "details": (), "needs_duration": False, "fills": 0,
            "write": False, "updated": None, "rename_to": None, "media_rename_to": None,
            "kept": False, "checked": checked, "identity": None}
    number = stamp["number"] if stamp else directory
    if checked:
        # the folder's identity is kept from here on: every later check, the
        # save and the renames are of this same folder
        refused = target_type_problem(dir_path, directory, stamp, prep=prep)
        if refused:
            return None, refused
    elif rename_mkv and not no_rename:
        # its media file may be renamed: that rename, the folder's and any
        # rollback act only on this same folder (folder_now) - so it must be
        # known now: never taken later from whatever is at its path then
        refused = target_type_problem(dir_path, directory, None, prep=prep)
        if refused:
            return None, refused
        if planned_identity is not None and prep["identity"] != planned_identity:
            return None, f"{shown_name(directory)}: {NOT_PLANNED}"

    # Step 1: Resolve the ArchivesSpace record (needed for both rename and update)
    refid, archival_object_id, problem = get_refid(client, number)
    if stamp and (problem or refid != stamp["ref"]):
        raise IdentityLost(problem or f"the item record now has RefID {refid}, not the "
                                      f"folder's {stamp['ref']}")
    if stamp and archival_object_id != stamp["object_id"]:
        # the same JPC_AV_xxxxx and RefID on another archival object: not the
        # record the check confirmed (the new object is not named - it came
        # from a reply)
        raise IdentityLost(f"the lookup now gives a different archival object, not "
                           f"/repositories/{aspace_client.REPO_ID}/archival_objects/"
                           f"{stamp['object_id']}, which the RefID check confirmed")
    listing, runtime_checked = None, False
    if checked:
        # the lookup can be slow: the folder is checked again before
        # anything in it is listed or read
        refused = target_type_problem(dir_path, directory, stamp, prep=prep)
        if refused:
            return None, refused
        # the media as it is now: a stamp in it that cannot be confirmed
        # stops the run (raised), even when this folder's own lookup failed
        listing, media_refused = fresh_media_stamps(dir_path, directory, number, fmt,
                                                    stamp["ref"] if stamp else refid,
                                                    stamped=bool(stamp))
        # the listing went through whatever the folder was by then: it is
        # checked again before the listing is used for anything
        refused = target_type_problem(dir_path, directory, stamp, before_read="listed",
                                      prep=prep)
        if refused:
            return None, refused
        if planned_identity is not None and prep["identity"] != planned_identity:
            return None, f"{shown_name(directory)}: {NOT_PLANNED}"
        if media_refused and not problem:
            return None, media_refused
    if problem:
        return None, f"Could not resolve {directory}: {problem}. Skipping."
    logging.info(f"RefID: {refid}, Archival Object ID: {archival_object_id}")
    prep.update(refid=refid, object_id=archival_object_id)

    # Step 2: Locate THE media file if we'll need it (duration and/or mkv rename).
    # Rename-only mode (--no-update) does NOT require a media file or mediainfo.
    # Exactly one candidate is required - guessing among several could write
    # the wrong file's runtime to the record.
    if (not no_update) or (rename_mkv and not no_rename):
        if stamp:
            mkv_filename, media_problem = find_checked_media(dir_path, number, fmt, listing)
        else:
            mkv_filename, media_problem = find_media_file(
                dir_path, extensions=fmt["extensions"], media_subdir=fmt["media_subdir"],
                checked=checked, listing=listing)
        if media_problem:
            return None, f"{directory}: {media_problem}. Skipping."
        prep["media"] = mkv_filename

    # Step 3: Precompute rename targets and collision-check BEFORE any write,
    # so a rename can never half-complete after the record was already updated.
    # A stamped folder keeps its name, and its media file keeps its own.
    if stamp:
        prep["kept"] = True
    elif not no_rename:
        dir_target = os.path.join(parent_path, f"{directory}_refid_{refid}")
        # lexists, not exists: a DANGLING symlink at the target would
        # pass exists() and then be silently replaced by os.rename.
        if os.path.lexists(dir_target):
            return None, (f"Target directory already exists, refusing to overwrite: "
                          f"{os.path.basename(dir_target)}. Skipping.")
        prep["rename_to"] = dir_target
        if rename_mkv and prep["media"]:
            mkv_filename = prep["media"]
            base, ext = os.path.splitext(mkv_filename)
            mkv_target_name = f"{base}_refid_{refid}{ext}"
            if os.path.lexists(os.path.join(dir_path, mkv_target_name)):
                return None, (f"Target .mkv already exists, refusing to overwrite: "
                              f"{mkv_target_name}. Skipping.")
            names = None
            if checked:
                # the checksum files are read next, and can be slow: the
                # folder is checked again before them
                refused = target_type_problem(dir_path, directory, stamp, prep=prep)
                if refused:
                    return None, refused
            try:
                if checked:
                    # the checksum inspection lists the folder afresh (so a
                    # checksum file that appeared since is still caught):
                    # every media stamp that listing returns is checked
                    # first, before it is filtered or anything refused
                    names = os.listdir(dir_path)
                    held = confirm_media_stamps(names, "", number, fmt, refid, stamped=False)
                    if held:
                        return None, held_refusal(directory, held)
                manifests = checksum_manifests_naming(dir_path, mkv_filename, names)
            except OSError as e:
                return None, (f"Refusing --rename-media for {directory}: could not "
                              f"inspect checksum manifests ({e}). Skipping.")
            if checked:
                # ... and again after them, before its runtime is read
                refused = target_type_problem(dir_path, directory, stamp,
                                              after_checksums=True, prep=prep)
                if refused:
                    return None, refused
                runtime_checked = True
            if manifests:
                # A checksum manifest lists the media by NAME; renaming
                # the file would orphan that entry and break any
                # filename-based verification downstream. Rewriting
                # manifests is not implemented (no workflow uses
                # --rename-media with manifests yet) - refuse, and
                # say what would have to happen.
                return None, (f"Refusing --rename-media for {directory}: "
                              f"{', '.join(manifests)} reference {mkv_filename} by name "
                              f"and would be orphaned by the rename. Drop --rename-media "
                              f"for this folder, or regenerate the manifest after renaming "
                              f"by hand. Skipping.")
            prep["media_rename_to"] = mkv_target_name

    if no_update:
        return prep, None

    # Step 4: Extract runtime. A failed/unparseable read returns None, or
    # raises with its own reason - never write a bogus 00:00:00. Skip the
    # whole directory so it keeps its original name and is retried later.
    mkv_path = os.path.join(dir_path, prep["media"])
    if checked and not runtime_checked:
        # finding the media file came after the last check: the folder is
        # checked once more, just before its runtime is read through it
        refused = target_type_problem(dir_path, directory, stamp, before_read="runtime",
                                      prep=prep)
        if refused:
            return None, refused
    if verbose:
        logging.debug(f"Full MKV path: {shown_name(mkv_path)}")
    try:
        video_duration = get_video_duration(mkv_path)
    except RuntimeReadError as e:
        return None, str(e)
    if video_duration is None:
        return None, (f"Could not extract a valid runtime from {prep['media']}. "
                      f"Skipping directory (no update, no rename).")
    logging.info(f"Extracted runtime: {video_duration} for file: {prep['media']}")
    prep["runtime"] = video_duration

    # Step 5: Fetch the record and work out the change. A dry run does the
    # same fetch and change detection as a real run - GETs are safe, and a
    # dry run that just claims "would update" without looking at the record
    # hides both no-op rows and problems that only surface at comparison time.
    archival_object_data = fetch_archival_object(client, archival_object_id)
    if not archival_object_data:
        if stamp:
            raise IdentityLost("the record could not be fetched")
        return None, f"Failed to fetch archival object for ID: {archival_object_id}. Skipping."
    # The lookup verified ONE record; this second fetch must be that
    # same record - same uri, resource, catalog number, item level
    # and ref_id - before anything is modified or renamed after it.
    # A malformed or stale response is enough to fail this; no
    # concurrent writer is required.
    problem = record_identity_problem(archival_object_data, archival_object_id,
                                      number, refid)
    if problem:
        if stamp:
            raise IdentityLost(f"the re-fetched record {problem}")
        return None, f"Refusing to update {directory}: re-fetched record {problem}"
    prep["durations"] = tuple(item.get("value") for item in _iter_duration_items(archival_object_data))
    prep["details"] = tuple(e.get("physical_details") if isinstance(e, dict) else e
                            for e in archival_object_data.get("extents") or [])
    # Change detection: only write when something actually changes.
    # Rewriting an already-correct record churns lock_versions and hides
    # what a run really did. The changes go onto a COPY: planning only
    # reads, and the record as fetched stays exactly as it was.
    needs_duration = duration_needs_update(archival_object_data, video_duration)
    updated_data = copy.deepcopy(archival_object_data)
    if fmt["fill_physical_details"]:
        updated_data, filled_details = set_extent_physical_details(updated_data)
    else:
        # Audio formats: the video default would mislabel the
        # record - staff curate physical_details for those.
        filled_details = 0
    if needs_duration:
        updated_data = modify_phystech_note(updated_data, video_duration)
    if checked:
        # the runtime read and the fetch can be slow: the folder is checked
        # again before its record can be saved
        refused = target_type_problem(dir_path, directory, stamp, prep=prep)
        if refused:
            return None, refused
    prep.update(needs_duration=needs_duration, fills=filled_details,
                write=bool(needs_duration or filled_details), updated=updated_data)
    return prep, None


def folder_now(dir_path, identity=None):
    """--rename-media / --rename-mkv: the selected folder by lstat - never
    followed - just before its media file is renamed, and again before the
    folder is renamed or that media rename rolled back (`identity`: the
    (device, inode) it had before the media rename). -> ((device, inode),
    None) while it is that same folder; else (None, what it is now)."""
    try:
        st = os.lstat(dir_path)
    except (FileNotFoundError, NotADirectoryError):
        return None, "is no longer there"
    except OSError as e:
        return None, f"could not be checked ({e.strerror or type(e).__name__})"
    if stat.S_ISLNK(st.st_mode):
        return None, "is now a symlink (not followed)"
    if not stat.S_ISDIR(st.st_mode):
        return None, "is no longer a folder"
    if identity is not None and (st.st_dev, st.st_ino) != identity:
        return None, "is now a different folder"
    return (st.st_dev, st.st_ino), None


def media_left_renamed(dir_path, changed, old_name, new_name, rename_failed=False):
    """What to check once the folder at dir_path is no longer the one whose
    media file this run renamed: nothing more is done through that path.
    A folder that is gone is said as when the rollback itself finds it gone:
    moved, it took the media file with it, under its new name."""
    if changed == "is no longer there":
        return (f"MANUAL FIX NEEDED: the media file was not renamed back, because "
                f"{shown_name(os.path.join(dir_path, new_name))} is no longer there (moved or "
                f"removed during the run). If it was moved, it still has its new name: once "
                f"it is found, rename it back to {old_name} before rerunning.")
    shown = shown_name(dir_path)
    return (f"MANUAL CHECK NEEDED: this run renamed the media file {old_name} to {new_name} "
            f"in {shown}; " + ("the folder rename then failed, and " if rename_failed else "then ")
            + f"{shown} {changed}, so nothing more was done there: the folder was not renamed, "
            f"and the media file was not renamed back. Find the folder that holds {new_name}, "
            f"and check what is at {shown} now, before rerunning or renaming anything.")


# What the PLAN showed for one folder; the recheck before writing must match
# it exactly, or the folder is refused. "identity": the folder itself (its
# device and inode, when kept - plan_folder), already required to match.
PLAN_KEYS = ("object_id", "refid", "media", "runtime", "durations", "details",
             "needs_duration", "fills", "rename_to", "media_rename_to", "identity")


def plan_signature(prep):
    return tuple(prep[key] for key in PLAN_KEYS)


WRITE_WORDS = {"update": "ArchivesSpace update", "media": "media file rename",
               "rename": "folder rename"}
WRITE_PLACES = {"update": "in ArchivesSpace", "media": "on disk", "rename": "on disk"}
# A confirmed step, as a stop message names what was kept.
STEP_WORDS = {"update": "the record update", "media": "the media rename",
              "rename": "the folder rename"}
# `writing` names the step in flight. It is cleared only AFTER the step is
# recorded as done, so a Ctrl-C anywhere in between reads as UNKNOWN (the
# safe side), never as "not done".


def apply_folder(client, prep, outcome, fail, dry_run=False, no_update=False, no_rename=False):
    """Carry out one prepared folder: update the record, then rename the
    media file (with --rename-media), then the folder. The outcome records
    what was done. A Ctrl-C is recorded on the outcome before it stops the
    run: during a write the result is unknown; between writes the folder is
    partly done (or untouched); during the rollback of a media rename the
    file's name is unknown."""
    directory, dir_path = prep["directory"], prep["dir_path"]
    archival_object_id = prep["object_id"]
    writing = None
    old_mkv_path = new_mkv_path = None
    # the folder planned (its device and inode, kept from its first look -
    # plan_folder): the post-save check and the renames act only on it
    identity = prep.get("identity")
    try:
        # Step 5: Update ASpace record (unless --no-update).
        if not no_update:
            changes = []
            if prep["needs_duration"]:
                changes.append(f"Duration -> {prep['runtime']}")
            if prep["fills"]:
                changes.append(f"physical_details -> '{PHYSICAL_DETAILS_DEFAULT}' "
                               f"on {prep['fills']} blank extent(s)")
            if not prep["write"]:
                logging.info(f"Record already up to date for {directory} "
                             f"(Duration and physical_details unchanged) - nothing written")
                outcome["unchanged"] = True
            elif dry_run:
                logging.info(f"Would update ArchivesSpace record: {'; '.join(changes)}")
                outcome["done"].append("update")
            else:
                # the intent goes to the log first: a log that cannot take it
                # (a full disk) stops the change before it starts
                FILE_LOG.info(f"Writing the record update for {directory}")
                if log_problem():
                    fail(outcome, f"Stopped before updating the record for {directory}: "
                                  f"the log file could not be written - nothing changed")
                    return
                # None is the failure signal; a 200 with an empty body is
                # still a success (the shared client already treats it so).
                writing = "update"
                try:
                    result = update_archival_object(client, archival_object_id, prep["updated"])
                except LogStopped:
                    # not sent: the log failed before this attempt (the
                    # resend after a 412 re-login included) - a definite stop
                    writing = None
                    fail(outcome, f"Stopped before updating the record for {directory}: "
                                  f"the log file could not be written - nothing changed")
                    return
                if result is None:
                    if client.last_failure_definitive:
                        fail(outcome, f"ArchivesSpace rejected the update for "
                                      f"{archival_object_id}. Skipping (nothing renamed).")
                    else:
                        fail(outcome, f"Update outcome UNKNOWN for {archival_object_id} "
                                      f"(timeout/lost response) - the write may have "
                                      f"committed; verify in ArchivesSpace. Nothing renamed.",
                             uncertain=True)
                    return
                outcome["done"].append("update")
                writing = None
                logging.info(f"ArchivesSpace record updated: {'; '.join(changes)}", extra=OK)

        # --check-stamped: the save can be slow - before anything is renamed
        # the folder is checked again (an ordinary folder: a stamped one
        # renames nothing). The update stands either way.
        if (prep.get("checked") and not dry_run and "update" in outcome["done"]
                and not no_rename and (prep["rename_to"] or prep["media_rename_to"])):
            moved = target_type_problem(dir_path, directory, None, saved=True, prep=prep)
            if moved:
                fail(outcome, moved)
                return

        # Step 6: Rename the media file FIRST (if --rename-mkv), then the
        # directory. This order fails loudly if interrupted: a refid-
        # stamped file inside a not-yet-renamed directory makes the next
        # run report "no media file found" (a counted failure), whereas
        # renaming the directory first meant a media rename failure left a
        # refid directory that later runs silently skipped as done.
        mkv_filename, mkv_target_name = prep["media"], prep["media_rename_to"]
        mkv_renamed_now = False
        if mkv_target_name and not no_rename:
            old_mkv_path = os.path.join(dir_path, mkv_filename)
            new_mkv_path = os.path.join(dir_path, mkv_target_name)
            if dry_run:
                logging.info(f"Would rename media file: {mkv_filename} → {mkv_target_name}")
                outcome["done"].append("media")
            else:
                FILE_LOG.info(f"Renaming media file: {mkv_filename} -> {mkv_target_name}")
                if log_problem():
                    fail(outcome, f"Stopped before renaming the media file of {directory}: "
                                  f"the log file could not be written"
                                  f"{' (the record update is kept)' if outcome['done'] else ''}"
                                  f" - nothing renamed")
                    return
                # checked after that log write: the folder planned, still -
                # the media rename, the folder rename and any rollback act
                # only on this same folder
                identity, changed = folder_now(dir_path, identity)
                if changed:
                    fail(outcome, f"Media rename refused for {directory}: the folder {changed} - "
                                  f"nothing was renamed"
                                  f"{' (the record update is kept)' if outcome['done'] else ''}")
                    return
                writing = "media"
                try:
                    rename_no_overwrite(old_mkv_path, new_mkv_path, keep=(dir_path, identity))
                except SourceChanged as e:
                    # replaced as the new name was reserved: nothing moved
                    fail(outcome, f"Media rename refused for {directory}: the folder {e.changed} "
                                  f"- nothing was renamed"
                                  f"{' (the record update is kept)' if outcome['done'] else ''}",
                         manual=e.left)
                    return
                except FileExistsError as e:
                    # a file appeared at the target since the pre-check:
                    # refused before anything moved
                    fail(outcome, f"Media rename failed for {directory}: {e} - "
                                  f"the media file was not renamed")
                    return
                except RenameUncertain as e:
                    fail(outcome, f"Media rename failed for {directory}: {e}", uncertain=True)
                    return
                except PlaceholderLeft as e:
                    fail(outcome, f"Media rename failed for {directory}: {e}", manual=str(e))
                    return
                except OSError as e:
                    # the rename itself failed and the folder is known
                    # unchanged (the uncertain cases raise the types above)
                    fail(outcome, f"Media rename failed for {directory}: {e}")
                    return
                outcome["done"].append("media")
                mkv_renamed_now = True
                writing = None
                logging.info(f".mkv file renamed to: {mkv_target_name}", extra=OK)

        # Step 7: Rename the directory (unless --no-rename). Target collision
        # was already checked above. If this fails after the media file was
        # renamed, roll the file back so the directory is left untouched -
        # unless the folder may have moved (RenameUncertain): its location is
        # then unknown, so nothing is rolled back and nothing restored. After a
        # media rename, the path is checked to be that same folder before the
        # folder rename and again before any rollback (folder_now): if it is
        # not, nothing more is done through it.
        if prep.get("kept"):
            # --check-stamped: the name already carries this record's RefID
            # (said with --no-rename too: the name is kept either way)
            logging.info(f"Folder name kept: {directory} already carries this record's RefID")
            outcome["kept"] = True
        elif not no_rename:
            dir_target = prep["rename_to"]
            if dry_run:
                logging.info(f"Would rename directory: {directory} → {os.path.basename(dir_target)}")
                outcome["done"].append("rename")
            else:
                def not_this_folder(changed, left=None):
                    """The folder is no longer the one planned (or whose
                    media file was just renamed): neither renamed nor rolled
                    back through this path."""
                    if mkv_renamed_now:
                        message = (f"{directory}: after its media file was renamed, the folder "
                                   f"{changed} - the folder was not renamed, and the media file "
                                   f"was not renamed back")
                        manual = media_left_renamed(dir_path, changed, mkv_filename,
                                                    mkv_target_name)
                    else:
                        message = (f"Folder rename refused for {directory}: the folder {changed} "
                                   f"- nothing was renamed"
                                   f"{' (the record update is kept)' if outcome['done'] else ''}")
                        manual = None
                    if left:
                        manual = f"{manual} Also: {left}." if manual else left
                    logging.error(message)
                    if manual:
                        logging.error(manual)
                    fail(outcome, message, manual=manual, log=False)

                FILE_LOG.info(f"Renaming directory: {directory} -> {os.path.basename(dir_target)}")
                # checked after that log write, just before the rename
                changed = folder_now(dir_path, identity)[1] if identity is not None else None
                if changed:
                    not_this_folder(changed)
                    return
                if log_problem():
                    kept = [STEP_WORDS[step] for step in outcome["done"]]
                    manual = None
                    if mkv_renamed_now:
                        manual = (f"MANUAL FIX NEEDED: the media file inside {directory} was "
                                  f"renamed to {mkv_target_name}, but the folder was not - "
                                  f"rename the folder to {os.path.basename(dir_target)}, or the "
                                  f"file back to {mkv_filename}, before rerunning.")
                    fail(outcome, f"Stopped before renaming the folder {directory}: the log "
                                  f"file could not be written"
                                  f"{' (' + ' and '.join(kept) + ' kept)' if kept else ''}"
                                  f" - the folder was not renamed", manual=manual)
                    return
                writing = "rename"
                try:
                    rename_no_overwrite(dir_path, dir_target,
                                        keep=None if identity is None else (dir_path, identity))
                except SourceChanged as e:
                    writing = None
                    not_this_folder(e.changed, e.left)
                    return
                except RenameUncertain as e:
                    # The folder may be at either name. A media rollback would
                    # act on a path that may no longer exist, and "rename it
                    # back" could be wrong: say where to look, change nothing.
                    # (writing stays set: a Ctrl-C here is still unknown.)
                    message = f"Directory rename of {directory} has an unknown outcome: {e}"
                    logging.error(message)
                    manual = (f"MANUAL CHECK NEEDED: the folder may be at {shown_name(dir_path)} "
                              f"(original name) or {shown_name(dir_target)} (new name)")
                    if mkv_renamed_now:
                        manual += (f". This run renamed the media file inside it from "
                                   f"{mkv_filename} to {mkv_target_name} - check the folder's "
                                   f"name and that media name before rerunning or renaming "
                                   f"anything.")
                    else:
                        manual += " - find it before rerunning."
                    logging.error(manual)
                    fail(outcome, message, uncertain=True, manual=manual, log=False)
                    return
                except OSError as e:
                    # a definite failure: the folder did not move
                    writing = None
                    message = f"Directory rename failed for {directory}: {e}"
                    logging.error(message)
                    uncertain = False
                    manual = str(e) if isinstance(e, PlaceholderLeft) else None
                    changed = None
                    if mkv_renamed_now:
                        FILE_LOG.info(f"Rolling back the media file rename: {mkv_target_name} "
                                      f"-> {mkv_filename}")
                        # checked after that log write, just before the
                        # rollback: a rollback through a path that is no
                        # longer this folder would rename another file
                        changed = folder_now(dir_path, identity)[1]
                    if changed:
                        manual = media_left_renamed(dir_path, changed, mkv_filename,
                                                    mkv_target_name, rename_failed=True)
                        logging.error(manual)
                    elif mkv_renamed_now and log_problem():
                        # no new change once the log has failed - not even
                        # this rollback: the media rename stays, for a person
                        manual = (f"MANUAL FIX NEEDED: the folder rename failed and the media "
                                  f"file was not renamed back, because the log file could not "
                                  f"be written ({shown_name(new_mkv_path)}). Rename it back to "
                                  f"{mkv_filename} before rerunning.")
                        logging.error(manual)
                    elif mkv_renamed_now:
                        writing = "rollback"
                        try:
                            rename_no_overwrite(new_mkv_path, old_mkv_path,
                                                keep=(dir_path, identity))
                            outcome["done"].remove("media")
                            writing = None
                            logging.info(f"Rolled back media file rename: {mkv_target_name} → {mkv_filename}")
                        except SourceChanged as e2:
                            # replaced as the old name was reserved: nothing
                            # moved - the media rename stands, unrolled
                            writing = None
                            manual = media_left_renamed(dir_path, e2.changed, mkv_filename,
                                                        mkv_target_name, rename_failed=True)
                            if e2.left:
                                manual += f" Also: {e2.left}."
                            logging.error(manual)
                        except RenameUncertain as e2:
                            # the rollback may have landed: the media rename
                            # is no longer a confirmed change, and "rename it
                            # back" could be wrong - both names must be checked
                            outcome["done"].remove("media")
                            manual = (f"MANUAL CHECK NEEDED: the rollback of the media file "
                                      f"rename may or may not have completed ({e2}). Check "
                                      f"which of {shown_name(new_mkv_path)} / "
                                      f"{shown_name(old_mkv_path)} exists before rerunning.")
                            logging.error(manual)
                            uncertain = True
                        except SourceGone:
                            # the folder went, with the renamed media file in
                            # it: the rollback did nothing, and SourceGone's
                            # own message speaks only of the rollback, not of
                            # the media rename that did happen
                            manual = (f"MANUAL FIX NEEDED: the media file was not renamed "
                                      f"back, because {shown_name(new_mkv_path)} is no longer "
                                      f"there (moved or removed during the run). If it was moved, "
                                      f"it still has its new name: once it is found, "
                                      f"rename it back to {mkv_filename} before rerunning.")
                            logging.error(manual)
                        except OSError as e2:
                            manual = (f"MANUAL FIX NEEDED: could not roll back media file "
                                      f"rename ({shown_name(new_mkv_path)}): {e2}. Rename it "
                                      f"back to {mkv_filename} before rerunning.")
                            logging.error(manual)
                    fail(outcome, message, uncertain=uncertain, manual=manual, log=False)
                    return
                outcome["done"].append("rename")
                writing = None
                logging.info(f"Directory renamed to: {os.path.basename(dir_target)}", extra=OK)
        outcome["assessed"] = True       # every step above finished
    except KeyboardInterrupt:
        if writing == "rollback":
            # the media rename is no longer a confirmed change: the rollback
            # may or may not have landed
            if "media" in outcome["done"]:
                outcome["done"].remove("media")
            fail(outcome, f"Interrupted (Ctrl-C) while rolling back the media file rename "
                          f"of {directory} - the outcome is UNKNOWN", uncertain=True,
                 manual=(f"MANUAL CHECK NEEDED: check which of {shown_name(new_mkv_path)} / "
                         f"{shown_name(old_mkv_path)} exists before rerunning."))
        elif writing:
            fail(outcome, f"Interrupted (Ctrl-C) during the {WRITE_WORDS[writing]} of "
                          f"{directory} - the outcome is UNKNOWN; check it "
                          f"{WRITE_PLACES[writing]} before rerunning", uncertain=True)
        else:
            fail(outcome, f"Interrupted (Ctrl-C) before {directory} was finished")
        raise


@contextlib.contextmanager
def quiet_screen():
    """While planning, the per-folder detail goes to the log only; the
    screen gets the PLAN. (Raises the screen handlers' level; the log
    file's handler is untouched.)"""
    root = logging.getLogger()
    screens = [h for h in root.handlers if isinstance(h, logging.StreamHandler)
               and not isinstance(h, logging.FileHandler)]
    levels = [h.level for h in screens]
    for h in screens:
        h.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        for h, level in zip(screens, levels):
            h.setLevel(level)


def _durations_text(values):
    """The Duration values a record holds now, as the PLAN shows them -
    every one, so conflicting old values are never reduced to one."""
    if not values:
        return "(none)"
    shown = " / ".join(str(v) for v in values) if len(set(values)) > 1 else str(values[0])
    return shown + (f" ({len(values)} entries)" if len(values) > 1 else "")


def plan_counts(planned, early=()):
    """The PLAN's counts; `early` are the targets refused before planning."""
    ready = [prep for _, _, prep, problem in planned if not problem]
    return {"update": sum(1 for p in ready if p["write"]),
            "current": sum(1 for p in ready if p["runtime"] is not None and not p["write"]),
            "rename": sum(1 for p in ready if p["rename_to"]),
            "media": sum(1 for p in ready if p["media_rename_to"]),
            "kept": sum(1 for p in ready if p["kept"]),
            "refused": sum(1 for _, _, _, problem in planned if problem) + len(early)}


def needs_action(prep, no_update):
    """True when a planned folder has something to change: a record
    update, a media rename or a folder rename."""
    return bool((prep["write"] and not no_update) or prep["rename_to"] or prep["media_rename_to"])


def plan_summary(counts, no_update, no_rename, rename_mkv):
    """The PLAN's closing counts, just above the yes prompt - only the
    operations this run was asked for, values aligned."""
    rows = []
    if not no_update:
        records = [f"{counts['update']} to update"] if counts["update"] else []
        if counts["current"]:
            records.append(f"{counts['current']} already up to date (not rewritten)")
        rows.append(("Records:", ", ".join(records) or "nothing to update"))
    kept = counts.get("kept", 0)
    kept_text = f"{kept} stamped name{'' if kept == 1 else 's'} kept"
    if not no_rename:
        rows.append(("Folders:", f"{counts['rename']} to rename"
                     + (f", {kept_text}" if kept else "")))
        if rename_mkv:
            rows.append(("Media files:", f"{counts['media']} to rename"))
    elif kept:
        rows.append(("Folders:", kept_text))
    if counts["refused"]:
        rows.append(("Refused:", f"{counts['refused']} (left as they are - see the PLAN)"))
    width = max((len(label) for label, _ in rows), default=0) + 2
    return [f"{label:<{width}}{value}" for label, value in rows]


def plan_heading(counts):
    """'About to ...' naming only what will actually happen."""
    parts = []
    if counts["update"]:
        parts.append(f"write to ArchivesSpace ({(aspace_client.ACTIVE_ENV or '').upper()})")
    if counts["rename"] or counts["media"]:
        parts.append("rename folders" + (" and media files" if counts["media"] else ""))
    return "About to " + " and ".join(parts)


def _plan_line(label, color, text):
    print(f"    {color}{label:<8}{Colors.RESET} {text}")


def _plan_reason(directory, problem):
    """A refusal as the PLAN shows it, under the folder's own heading: no
    repeated folder name, no "Skipping." (RESULT keeps the full message)."""
    if problem.startswith(f"{directory}: "):
        problem = problem[len(directory) + 2:]
    if problem.endswith(". Skipping."):
        problem = problem[:-len(". Skipping.")]
    for ending in (" - nothing was changed for it", "; nothing was changed for it"):
        if problem.endswith(ending):
            problem = problem[:-len(ending)]
    return problem


def print_rename_plan(planned, no_update, no_rename, rename_mkv, media_format, early=()):
    """PLAN: what this run will change, folder by folder - nothing written
    yet. Every change is shown: each current Duration value, the
    physical_details fill, the media file and folder renames; refused
    folders say why and are left as they are. `early` (name, problem) are
    the targets refused before planning, listed in name order with the
    rest."""
    print_section("PLAN - what this run will change (nothing written yet)")
    entries = [(os.path.basename(name.rstrip("/")) or name, None, problem)
               for name, problem in early]
    entries += [(directory, prep, problem) for _, directory, prep, problem in planned]
    entries.sort(key=lambda entry: entry[0])
    for directory, prep, problem in entries:
        print(f"\n  {Colors.BOLD}{shown_name(directory)}{Colors.RESET}")
        if problem:
            _plan_line("refused", Colors.RED,
                       f"{_plan_reason(directory, problem)} - left as it is")
            continue
        if not no_update:
            if prep["write"]:
                changes = []
                if prep["needs_duration"]:
                    changes.append(f"Duration {_durations_text(prep['durations'])} -> "
                                   f"{prep['runtime']}")
                if prep["fills"]:
                    changes.append(f"Physical details (blank) -> '{PHYSICAL_DETAILS_DEFAULT}'")
                _plan_line("update", Colors.BLUE, changes[0])
                for change in changes[1:]:
                    _plan_line("", "", change)
            else:
                _plan_line("record", Colors.DIM,
                           f"already up to date (Duration {prep['runtime']}) - not rewritten")
        if prep["media_rename_to"]:
            _plan_line("rename", Colors.BLUE, f"media file {os.path.basename(prep['media'])} "
                                              f"-> {prep['media_rename_to']}")
        if prep["kept"]:
            # --check-stamped: the folder (and its media file) keep their names
            _plan_line("name", Colors.DIM,
                       "Folder name kept (it already carries this record's RefID)")
        elif not no_rename:
            only = "  (top folder only)" if media_format == "mp4" else ""
            _plan_line("rename", Colors.BLUE,
                       f"folder -> {os.path.basename(prep['rename_to'])}{only}")
    print()
    for line in plan_summary(plan_counts(planned, early), no_update, no_rename, rename_mkv):
        print(f"  {line}")


def rename_and_update_directories(client, target_dir, dry_run=False, no_rename=False,
                                   no_update=False, verbose=False, rename_mkv=False,
                                   single=False, media_format="mkv", report=None,
                                   confirm=None, check_stamped=False):
    """
    Process directories to:
    - Extract video metadata.
    - Update ASpace records with the video runtime.
    - Rename directories to include the ASpace RefID.

    Args:
        client (ASpaceClient): Authenticated shared client.
        target_dir (str): Target directory to process (required).
        dry_run (bool): If True, show what would happen without making changes.
        no_rename (bool): If True, update ASpace only, don't rename directories.
        no_update (bool): If True, rename directories only, don't update ASpace.
        verbose (bool): If True, show additional debug information.
        rename_mkv (bool): If True, also rename the media file to include
            ref_id (refused at the CLI for formats whose layout forbids it).
        media_format (str): Key into MEDIA_FORMATS - selects the extension,
            where the media lives, and whether physical_details is filled.
        report (dict): Filled as the run goes, for the RESULT screen:
            "selected" (targets named or found), "requested" (the steps
            asked for) and "outcomes" (one per target, see new_outcome);
            "phase" ("listing" while a -d run lists the batch folder,
            "selecting" while a --single run checks its targets, "listed"
            once the targets are sorted and counted; "planning" /
            "writing" on a run with a confirm step) and "cancelled" on a
            run with a confirm step; with -d,
            "stamped" and "unrecognized" (names, never targets); "twins"
            (each target refused because another folder claims its
            JPC_AV_xxxxx -> every such folder's path, that target first).
        confirm (callable): on a real run, (heading) -> True to write.
            Every folder is planned first (read-only) and the PLAN shown; after yes, only the planned folders are processed, each
            checked again and refused if it no longer matches its PLAN
            line. None (and every dry run) keeps the single pass.
        check_stamped (bool): --check-stamped (never with --no-update:
            ValueError, before anything is read). Folders already stamped
            with a RefID are selected too; every RefID stamp in the
            selection is checked before any runtime is read ("phase"
            "checking") - by its name, then, if well formed and for its
            folder's JPC_AV_xxxxx, against ArchivesSpace - and one that
            cannot be confirmed
            stops the run: "stamp_stop" holds what the stop shows, and
            nothing else is done. A stamped folder keeps its names and can
            get its record update. With a confirm step, a folder with
            nothing to change is assessed once, while planning, and not
            processed again; if nothing needs changing, nothing is asked.
            An identity lost later - a stamped folder's record that can no
            longer be confirmed, a stamped folder that can no longer be
            checked, a media stamp that cannot be confirmed - stops all
            remaining work there ("identity_lost": the folder's name;
            "lost": where it stopped - "preview", "planning" or "writing" -
            and why). What was done before it stands.
    Returns:
        int: the number of targets that did not finish (failed, partly done
        or of unknown outcome) - nonzero means the run must exit nonzero.
    """
    global _IN_FOLDER
    # refused before anything is read: checking a stamped folder means
    # reading its record and its media file's runtime
    if check_stamped and no_update:
        raise ValueError(CHECK_NO_UPDATE)
    report = report if report is not None else {}
    outcomes = report.setdefault("outcomes", [])
    report["selected"] = 0
    report["stamped"], report["unrecognized"] = [], []   # -d only; never targets
    report["twins"] = {}
    report["requested"] = ([] if no_update else ["update"]) + \
        ([] if no_rename else (["media"] if rename_mkv else []) + ["rename"])
    fmt = MEDIA_FORMATS[media_format]
    # Handle --single mode (target_dir may be None)
    if single:
        FILE_LOG.info(f"Processing {len(single)} specified director{'y' if len(single) == 1 else 'ies'}")
        working_dir = None  # Not used in --single mode
    else:
        # Validate target directory
        if not target_dir or not os.path.isdir(target_dir):
            logging.error(f"Target directory does not exist: {shown_name(target_dir)}")
            return 1  # pre-loop setup failure
        working_dir = os.path.abspath(target_dir)
        FILE_LOG.info(f"Working directory: {shown_name(working_dir)}")

    # Log active options
    if no_rename:
        FILE_LOG.info("--no-rename: Directories will NOT be renamed")
    if no_update:
        FILE_LOG.info("--no-update: ASpace records will NOT be updated")
    if rename_mkv:
        # what is asked for, not a promise: a media file is renamed only with
        # its folder, when the checks allow it (T-193)
        FILE_LOG.info("--rename-media: each folder renamed has its .mkv file renamed too, "
                      "where the checks allow it"
                      + (" (a stamped folder keeps its media file's name)"
                         if check_stamped else ""))

    # Every target that stops is counted once, here, with its outcome.
    counters = {"failed": 0}
    # A real run with a confirm step shows refusals in the PLAN (the screen)
    # and logs them to the file only.
    planned_run = confirm is not None and not dry_run

    def fail(outcome, message, uncertain=False, manual=None, log=True):
        if log:
            logging.error(message)
        outcome["problem"] = message
        outcome["uncertain"] = outcome["uncertain"] or uncertain
        outcome["manual"] = manual or outcome["manual"]
        counters["failed"] += 1

    def log_stopped():
        """True once this run's log could not be written: no new change is
        started after that. Said once on the screen (printed - never through
        the failed log)."""
        if not log_problem():
            return False
        if not report.get("log_stopped"):
            report["log_stopped"] = True
            print()
            print_status("error", f"The log file could not be written ({log_problem()}) - "
                                  f"stopping before the next change")
        return True

    # Find directories to process. In --single mode the operator named each
    # target explicitly, so a rejected target is a FAILURE (counted, non-zero
    # exit) - not a silent skip that can leave an all-invalid run exiting 0.
    def refuse(name, message, outcome=None):
        # `outcome`: one reserved earlier (reserve), so a refusal made later
        # keeps its place among the others
        if outcome is None:
            outcome = reserve(name)
        with quiet_screen() if planned_run else contextlib.nullcontext():
            fail(outcome, message)

    def reserve(name):
        outcome = new_outcome(name)
        outcomes.append(outcome)
        return outcome

    def select_checked():
        """--check-stamped's selection: the ordinary JPC_AV_xxxxx folders and
        the folders already stamped with a RefID; with --single, also every
        folder beside a target that claims its JPC_AV_xxxxx. Then the RefID
        check (check_stamps) - a stamp that cannot be confirmed stops the
        run (None) - and only then the refusals of one folder at a time.
        -> the targets, as (parent, name)."""
        folders, stop, notes_of = [], [], {}

        def note(number, text_and_fix):
            if text_and_fix not in notes_of.setdefault(number, []):
                notes_of[number].append(text_and_fix)

        def stop_entry(shown, line):
            stop.append({"shown": shown_name(shown), "kind": "folder", "lines": [line]})

        def unchecked_stamp(shown, reason):
            stop_entry(shown, f"Named with a RefID stamp, but it could not be checked ({reason})")

        def add(path, name, base, target, numbered=None):
            parts = stamp_parts(name) if numbered is None else (numbered, None)
            if parts is None:
                stop_entry(base, MALFORMED_STAMP)
                return
            folders.append({"path": path, "parent": os.path.dirname(path), "name": name,
                            "number": parts[0], "ref": parts[1], "shown": base,
                            "target": target})

        if single:
            report["phase"] = "selecting"
            seen_paths, unchecked_named = set(), []
            # a stamped path not there at the first look: looked at again if
            # its folder's listing (below) holds it, its place kept meanwhile
            late = {}
            # parent -> the JPC_AV_xxxxx named there: kept whatever the
            # target's own check gave (a folder, an error, a bad stamp), so
            # a stamp beside it is still checked
            requested = {}
            for path in single:
                stripped = path.rstrip('/')
                if not stripped:
                    refuse(path, f"Invalid --single target: {path!r}")
                    continue
                path = os.path.abspath(stripped)
                name = os.path.basename(path)
                if path in seen_paths:
                    logging.warning(f"Duplicate --single target ignored: {shown_name(path)}")
                    continue
                seen_paths.add(path)
                stamped = stamp_bearing(name)
                if not stamped and not JPC_AV_DIR_RE.fullmatch(name):
                    refuse(path, f"Directory name must be JPC_AV_<digits> (e.g. JPC_AV_00001): "
                                 f"{shown_name(name)}")
                    continue
                number = stamp_number(name) if stamped else name
                if JPC_AV_DIR_RE.fullmatch(number):
                    requested.setdefault(os.path.dirname(path), set()).add(number)
                kind = entry_kind(path, gone="missing")
                if kind == "symlink, not followed":
                    refuse(path, f"Target is a symlink, refusing (process the real "
                                 f"directory instead): {shown_name(path)}")
                elif kind.startswith(UNCHECKED) and stamped:
                    unchecked_stamp(path, kind[len(UNCHECKED):])
                elif kind.startswith(UNCHECKED):
                    # refused once its folder has been searched (below), so
                    # the refusal can also say if that search failed; its
                    # place among the refusals is kept
                    unchecked_named.append((path, name, kind[len(UNCHECKED):], reserve(path)))
                elif kind == "missing" and stamped:
                    late[path] = reserve(path)
                elif kind != "folder":
                    refuse(path, f"Directory not found: {shown_name(path)}")
                else:
                    add(path, name, path, True, None if stamped else name)
            # Beside each target, the other folders that claim its JPC_AV_xxxxx
            # - ordinary or stamped, looked at by lstat, never followed. A
            # stamped one is checked like a target; one that cannot be looked
            # at protects the targets of its JPC_AV_xxxxx. Every target's
            # parent is searched, even when the target itself could not be
            # checked; a path named as a target was looked at once, above,
            # and is not looked at again (so a problem is reported once) -
            # except a named stamped path not there at that first look: if
            # its folder's listing holds it, it is looked at once more.
            for path, number, reason, _ in unchecked_named:
                note(number, unchecked_target_note(path, number, reason))
            unlisted = {}       # each target folder that could not be listed: why
            for parent in sorted(requested):
                here = requested[parent]
                try:
                    entries = os.listdir(parent)
                except OSError as e:
                    unlisted[parent] = e.strerror or type(e).__name__
                    for number in sorted(here):
                        note(number, unlisted_note(parent, number, unlisted[parent]))
                    continue
                for entry in sorted(entries):
                    full = os.path.join(parent, entry)
                    stamped = stamp_bearing(entry)
                    number = stamp_number(entry) if stamped else entry
                    if full in late:
                        # the listing holds a named stamped path that was not
                        # there at the first look: looked at once more, and
                        # checked like any target - counted once, in its place.
                        # Listed, it is there: a look that fails now - even
                        # "no such entry" or "not a directory" - leaves its
                        # stamp unverified and stops the run (unchecked_stamp),
                        # as in a -d run
                        held = late.pop(full)
                        kind = entry_kind(full)
                        if kind == "folder" or kind.startswith(UNCHECKED):
                            outcomes[:] = [o for o in outcomes if o is not held]
                            if kind == "folder":
                                add(full, entry, full, True)
                            else:
                                unchecked_stamp(full, kind[len(UNCHECKED):])
                        elif kind == "symlink, not followed":
                            refuse(full, f"Target is a symlink, refusing (process the real "
                                         f"directory instead): {shown_name(full)}", held)
                        else:
                            refuse(full, f"Directory not found: {shown_name(full)}", held)
                        continue
                    if full in seen_paths or number not in here or not (
                            stamped or JPC_AV_DIR_RE.fullmatch(entry)):
                        continue
                    kind = entry_kind(full)
                    if kind.startswith(UNCHECKED) and stamped:
                        unchecked_stamp(full, kind[len(UNCHECKED):])
                    elif kind.startswith(UNCHECKED):
                        note(number, unchecked_bare_note(full, number, kind[len(UNCHECKED):]))
                    elif kind == "folder":
                        add(full, entry, full, False, None if stamped else entry)
            for path, held in late.items():         # not in its folder's listing either
                refuse(path, f"Directory not found: {shown_name(path)}", held)
            for path, number, reason, outcome in unchecked_named:
                parent = os.path.dirname(path)
                notes = ([unlisted_note(parent, number, unlisted[parent])]
                         if parent in unlisted else [])
                refuse(path, unchecked_target(path, reason, checked=True, notes=notes), outcome)
        else:
            report["phase"] = "listing"
            unrecognized = report["unrecognized"]
            for entry in sorted(os.listdir(working_dir)):
                if not entry.startswith("JPC_AV_"):
                    continue
                full = os.path.join(working_dir, entry)
                bare, stamped = JPC_AV_DIR_RE.fullmatch(entry), stamp_bearing(entry)
                # a stamped entry this listing returned is never taken as gone:
                # a type that cannot be established leaves its stamp unverified
                kind = entry_kind(full, gone="no longer there") if bare else entry_kind(full)
                if not bare and not stamped:
                    unrecognized.append(shown_name(entry)
                                        + ("" if kind == "folder" else f" ({kind})"))
                elif kind == "symlink, not followed" and bare:
                    refuse(full, f"Entry is a symlink, refusing (process the real "
                                 f"directory instead): {shown_name(full)}")
                elif kind.startswith(UNCHECKED) and bare:
                    # refused itself, and - never followed, never called a
                    # folder - it protects a folder stamped for its number
                    refuse(full, unchecked_target(full, kind[len(UNCHECKED):], checked=True))
                    note(entry, unchecked_bare_note(full, entry, kind[len(UNCHECKED):]))
                elif kind.startswith(UNCHECKED):
                    unchecked_stamp(entry, kind[len(UNCHECKED):])
                elif kind != "folder":
                    unrecognized.append(f"{shown_name(entry)} ({kind})")
                else:
                    add(full, entry, entry, True, entry if bare else None)
            if unrecognized:
                FILE_LOG.info(f"Not recognized - JPC_AV_ entries left alone: {len(unrecognized)}")
                for name in unrecognized:
                    FILE_LOG.info(f"  - {name}")

        # The RefID check, before any refusal of one folder: a stamp that
        # cannot be confirmed stops everything, even beside a duplicate.
        report["phase"] = "checking"
        problems, listings, held, checked, identities = check_stamps(client, folders, fmt)
        problems = stop + problems
        # each folder whose media could not be listed, by path and reason:
        # reported whatever else happens - never hidden by the stop or a
        # duplicate, never counted as a stamp that could not be confirmed
        gaps = [(shown_name(f["shown"]), listings[f["path"]]["problem"]) for f in folders
                if listings[f["path"]]["problem"]]
        if problems:
            report["stamp_stop"], report["media_unchecked"] = problems, gaps
            FILE_LOG.info(f"Stopped before writing: {len(problems)} RefID stamp"
                          f"{'' if len(problems) == 1 else 's'} could not be confirmed")
            return None
        if checked:
            logging.info(f"{checked} RefID stamp{'s' if checked > 1 else ''} checked: "
                         + ("all match their item records" if checked > 1
                            else "it matches its item record")
                         + (f"; the media of {len(gaps)} folder{'' if len(gaps) == 1 else 's'} "
                            f"could not be checked" if gaps else ""))
        for shown, why in gaps:
            logging.warning(f"The media of {shown} could not be checked: {why}")

        def media_gaps(text, group):
            """A refusal of a target in `group`, with the media of the group
            that could not be checked (path and reason)."""
            whys = [listings[g["path"]]["problem"] for g in group if listings[g["path"]]["problem"]]
            return (f"{text.rstrip('.')}. The media could not be checked: {'; '.join(whys)}"
                    if whys else text)

        # Then each target on its own: a duplicate, a check that did not
        # finish, media that could not be listed, or an ordinary folder
        # holding a media file already stamped for it - refused, the others go on.
        by_number, name_counts = {}, {}
        for f in folders:
            by_number.setdefault(f["number"], []).append(f)
            if f["target"]:
                name_counts[f["name"]] = name_counts.get(f["name"], 0) + 1
        kept = []
        for f in folders:
            if not f["target"]:
                continue
            path, number = f["path"], f["number"]
            group, notes = by_number[number], notes_of.get(number, [])
            others = sorted(g["path"] for g in group if g is not f)
            stamps = sum(1 for g in group if g["ref"])
            if others and stamps:
                report["twins"][path] = [path] + others
                refuse(path, media_gaps(checked_twin_problem(number, [path] + others, stamps,
                                                             notes), group))
            elif others and not all(g["target"] for g in group):
                named = [path] + sorted(g["path"] for g in group if g is not f and g["target"])
                found = sorted(g["path"] for g in group if not g["target"])
                refuse(path, media_gaps(found_conflict(number, named, found, notes), group))
            elif others:
                more = (f"Not every place could be checked: {unfinished_text(notes)}, so there "
                        f"may be more. " if notes else "")
                refuse(path, media_gaps(
                    f"Conflicting --single targets: {name_counts[f['name']]} directories named "
                    f"{f['name']} were selected, but they all resolve to the same ArchivesSpace "
                    f"record ({shown_name(path)}). {more}Process only one of them.", group))
            elif notes:
                refuse(path, media_gaps(checked_twin_problem(number, [path], 0, notes), group))
            elif listings[path]["problem"]:
                refuse(path, f"{shown_name(f['name'])}: its media could not be checked - "
                             f"{listings[path]['problem']} - so this folder was left alone: no "
                             f"runtime was read and no changes were made to this item. Make "
                             f"sure the media can be checked, then run again")
            elif path in held:
                refuse(path, f"{shown_name(f['name'])}: holds {shown_name(held[path])}, which "
                             f"already carries this item's RefID, but the folder's name has "
                             f"none - a rename may have stopped part way, so this folder was "
                             f"left alone: no runtime was read and no changes were made to this "
                             f"item. Inspect the folder by hand, with the log of the run that "
                             f"renamed the media file, before rerunning")
            else:
                if f["ref"]:
                    stamps_of[path] = {"number": number, "ref": f["ref"],
                                       "object_id": identities[number]}
                kept.append((f["parent"], f["name"]))
        return kept

    stamps_of = {}      # --check-stamped: each stamped target's confirmed stamp
    if check_stamped:
        targets = select_checked()
        if targets is None:
            return 1
    elif single:
        # --single mode: process only the specified directories (not their
        # subdirs). Targets are (parent_path, name) TUPLES, never keyed by
        # basename alone (keying by name used to silently drop one same-named
        # target and process the other twice). Exact duplicate paths are
        # deduplicated; distinct same-named targets are rejected by the
        # collision preflight below, since they'd write the same record.
        # "selecting" until the targets are sorted and counted (below): a run
        # stopped before then has no complete counts.
        report["phase"] = "selecting"
        targets = []
        seen_paths = set()
        named_stamped = []      # stamped folders named here: refused, and maybe a twin (below)
        unchecked_named = []    # (path, JPC_AV_xxxxx, why): refused, type unknown (below)

        for path in single:
            stripped = path.rstrip('/')
            if not stripped:
                refuse(path, f"Invalid --single target: {path!r}")
                continue
            path = os.path.abspath(stripped)
            directory_name = os.path.basename(path)
            parent_dir = os.path.dirname(path)

            if path in seen_paths:
                logging.warning(f"Duplicate --single target ignored: {shown_name(path)}")
                continue
            seen_paths.add(path)

            if "_refid_" in directory_name:
                if STAMPED_DIR_RE.fullmatch(directory_name):
                    named_stamped.append(path)
                refuse(path, f"Directory already has refid: {shown_name(directory_name)}")
                continue
            if not JPC_AV_DIR_RE.fullmatch(directory_name):
                refuse(path, f"Directory name must be JPC_AV_<digits> (e.g. JPC_AV_00001): "
                             f"{shown_name(directory_name)}")
                continue
            # Its own type, by lstat only: islink() is False when lstat fails,
            # and isdir() then follows a link - to media outside the batch
            # (T-193). A target whose type cannot be checked is left alone.
            kind = entry_kind(path, gone="missing")
            if kind == "symlink, not followed":
                # Renaming a symlink stamps the LINK while the real directory
                # keeps its old name around a refid-stamped file - the exact
                # half-renamed state later runs can't recover. Refuse; run on
                # the real directory instead.
                refuse(path, f"Target is a symlink, refusing (process the real "
                             f"directory instead): {shown_name(path)}")
                continue
            if kind.startswith(UNCHECKED):
                refuse(path, unchecked_target(path, kind[len(UNCHECKED):]))
                unchecked_named.append((path, directory_name, kind[len(UNCHECKED):]))
                continue
            if kind != "folder":
                refuse(path, f"Directory not found: {shown_name(path)}")
                continue

            targets.append((parent_dir, directory_name))

        # Two folders for one JPC_AV_xxxxx fail before any work. A folder
        # already stamped for a target's number (T-193 Round 2): looked for
        # in each target's own folder - listed once per folder; only entries
        # named exactly that way are lstat'ed, never followed - or named here
        # in another folder. Same-named targets in different parents resolve
        # to the SAME ArchivesSpace record too (the name is the catalog
        # number), so processing both would write it twice with the last
        # runtime winning. A check that cannot finish - a folder that cannot
        # be listed, or an entry named that way whose type cannot be checked
        # - protects the targets of that number too, and is reported with
        # any folder that was found.
        numbers = {name for _, name in targets}
        kinds = {}              # each entry looked at once: one answer per path
        stamped_of = {}         # JPC_AV_xxxxx -> stamped folders for it
        notes_of = {}           # JPC_AV_xxxxx -> the checks for it that did not finish

        def note(number, text_and_fix):
            if text_and_fix not in notes_of.setdefault(number, []):
                notes_of[number].append(text_and_fix)

        def look_at(number, path):
            if path not in kinds:
                kinds[path] = entry_kind(path)
            if kinds[path] == "folder":
                stamped_of.setdefault(number, set()).add(path)
            elif kinds[path].startswith(UNCHECKED):
                note(number, unchecked_note(path, number, kinds[path][len(UNCHECKED):]))

        for path in named_stamped:
            number = os.path.basename(path).partition("_refid_")[0]
            if number in numbers:
                look_at(number, path)
        # a target refused above because its type could not be checked may
        # be the same item: the others of its name are not processed either
        for path, number, reason in unchecked_named:
            if number in numbers:
                note(number, unchecked_target_note(path, number, reason))
        for parent_dir in sorted({parent for parent, _ in targets}):
            here = {name for parent, name in targets if parent == parent_dir}
            try:
                entries = os.listdir(parent_dir)
            except OSError as e:
                for number in sorted(here):
                    note(number, unlisted_note(parent_dir, number, e.strerror or type(e).__name__))
                continue
            for entry in sorted(entries):
                number = entry.partition("_refid_")[0]
                if number in here and STAMPED_DIR_RE.fullmatch(entry):
                    look_at(number, os.path.join(parent_dir, entry))
        name_counts = {}
        for _, name in targets:
            name_counts[name] = name_counts.get(name, 0) + 1
        kept = []
        for parent_dir, name in targets:
            path = os.path.join(parent_dir, name)
            notes = notes_of.get(name, [])
            if name in stamped_of:
                twins = ([path] + sorted(os.path.join(p, n) for p, n in targets
                                         if n == name and p != parent_dir)
                         + sorted(stamped_of[name]))
                report["twins"][path] = twins
                refuse(path, twin_problem(twins, len(stamped_of[name]), notes))
            elif name_counts[name] > 1:
                more = (f"Not every place could be checked: {unfinished_text(notes)}, so there "
                        f"may be more. " if notes else "")
                refuse(path,
                       f"Conflicting --single targets: {name_counts[name]} directories "
                       f"named {name} were selected, but they all resolve to the same "
                       f"ArchivesSpace record ({shown_name(path)}). {more}"
                       f"Process only one of them.")
            elif notes:
                refuse(path, twin_problem([path], 0, notes))
            else:
                kept.append((parent_dir, name))
        targets = kept
    else:
        # Normal mode: find all JPC_AV_<digits> subdirectories (already-renamed
        # dirs contain _refid_ and therefore don't match the pattern). Symlinked
        # entries are refused like --single symlinks: renaming one stamps the
        # link, stranding the real directory half-renamed.
        # Every other entry named JPC_AV_... is left alone but not silently
        # (T-193): a real folder already stamped (STAMPED_DIR_RE) is counted
        # as skipped - unread, so its record and media go unchecked - and
        # anything else (a near-miss name, a file, a symlink, never followed)
        # is listed as not recognized. Neither is a target or a failure.
        # "listing" until the names are logged and the targets are sorted and
        # counted (below): a run stopped before then has no complete counts.
        report["phase"] = "listing"
        targets = []
        stamped, unrecognized = report["stamped"], report["unrecognized"]
        unchecked = []          # (name, why): named like a stamped folder, type unknown
        for entry in sorted(os.listdir(working_dir)):
            full = os.path.join(working_dir, entry)
            if not JPC_AV_DIR_RE.fullmatch(entry):
                if entry.startswith("JPC_AV_"):
                    kind = entry_kind(full)
                    if kind == "folder" and STAMPED_DIR_RE.fullmatch(entry):
                        stamped.append(entry)
                    else:
                        if STAMPED_DIR_RE.fullmatch(entry) and kind.startswith(UNCHECKED):
                            unchecked.append((entry, kind[len(UNCHECKED):]))
                        unrecognized.append(shown_name(entry)
                                            + ("" if kind == "folder" else f" ({kind})"))
                continue
            # Its type by lstat only, never isdir(): that follows a link -
            # even one whose own lstat just failed, to media outside the
            # batch (T-193). A dangling symlink is refused too; an entry
            # whose type cannot be checked is left alone, and one gone since
            # the listing is listed as before.
            kind = entry_kind(full, gone="no longer there")
            if kind == "symlink, not followed":
                refuse(full, f"Entry is a symlink, refusing (process the real "
                             f"directory instead): {shown_name(full)}")
                continue
            if kind.startswith(UNCHECKED):
                refuse(full, unchecked_target(full, kind[len(UNCHECKED):]))
                continue
            if kind != "folder":
                unrecognized.append(f"{shown_name(entry)} ({kind})")
                continue
            targets.append((working_dir, entry))
        if stamped:
            FILE_LOG.info(f"Already stamped with a RefID - skipped, records and media "
                          f"not checked: {len(stamped)}")
            for name in stamped:
                FILE_LOG.info(f"  - {name}")
        if unrecognized:
            # neutral: an entry that could not be inspected is listed here too
            FILE_LOG.info(f"Not recognized - JPC_AV_ entries left alone: {len(unrecognized)}")
            for name in unrecognized:
                FILE_LOG.info(f"  - {name}")
        # Two folders for one JPC_AV_xxxxx (T-193 Round 2): a target with a
        # stamped folder for the same number beside it is refused here,
        # before its record or media is read. The stamped folders stay
        # skipped and counted; whether their RefIDs match is not looked up.
        # An entry named that way whose type could not be checked protects
        # the target too: it stays listed as not recognized, never counted
        # as stamped, and the refusal says it could not be checked.
        stamped_of, notes_of = {}, {}
        for entry in stamped:
            stamped_of.setdefault(entry.partition("_refid_")[0], []).append(entry)
        for entry, why in unchecked:
            number = entry.partition("_refid_")[0]
            notes_of.setdefault(number, []).append(
                unchecked_note(os.path.join(working_dir, entry), number, why))
        kept = []
        for parent_dir, name in targets:
            path = os.path.join(parent_dir, name)
            if name in stamped_of:
                twins = [path] + [os.path.join(parent_dir, s) for s in sorted(stamped_of[name])]
                report["twins"][path] = twins
                refuse(path, twin_problem(twins, len(stamped_of[name]), notes_of.get(name, [])))
            elif name in notes_of:
                refuse(path, twin_problem([path], 0, notes_of[name]))
            else:
                kept.append((parent_dir, name))
        targets = kept

    # Sort by directory name (then parent, for same-name targets)
    targets.sort(key=lambda t: (t[1], t[0]))
    report["selected"] = len(targets) + len(outcomes)
    report["phase"] = "listed"   # the selection's counts are now complete

    if not targets:
        if outcomes:
            logging.error("All selected targets were refused. Nothing written to ArchivesSpace "
                          "or renamed.")
            return counters["failed"]
        if report["stamped"]:
            # a rerun of a finished batch: said plainly, not as a warning
            n = len(report["stamped"])
            logging.info(f"No folders to process: {n} already stamped with a RefID (skipped)")
        else:
            logging.warning("No matching directories found to process.")
        return 0  # nothing to do is not a failure

    logging.info(f"Found {len(targets)} director{'y' if len(targets) == 1 else 'ies'} to process")
    for parent_path, directory in targets:
        shown = shown_name(os.path.join(parent_path, directory)) if single else directory
        FILE_LOG.info(f"  - {shown}")

    options = dict(fmt=fmt, no_update=no_update, no_rename=no_rename,
                   rename_mkv=rename_mkv, verbose=verbose, checked=check_stamped)

    def run_one(parent_path, directory, outcome, planned_prep=None, stamp=None):
        """Plan the folder now, compare it with its PLAN line (if any), and
        carry it out - each failure recorded on the outcome. With a PLAN
        line, the folder must be the one the PLAN showed (its identity,
        kept across the yes prompt). An identity lost (--check-stamped,
        IdentityLost) fails the folder, which is named in
        report["identity_lost"]: the run stops there."""
        applying = False
        try:
            planned_identity = planned_prep["identity"] if planned_prep is not None else None
            prep, problem = plan_folder(client, parent_path, directory, stamp=stamp,
                                        planned_identity=planned_identity, **options)
            if problem:
                fail(outcome, problem)
                return
            if planned_prep is not None and plan_signature(prep) != plan_signature(planned_prep):
                fail(outcome, f"{directory} changed after the PLAN - not written; rerun "
                              f"to see its current changes")
                return
            if not dry_run and log_stopped():
                outcome["not_reached"] = True    # nothing changed: not reached
                return
            applying = True
            apply_folder(client, prep, outcome, fail, dry_run, no_update, no_rename)
        except KeyboardInterrupt:
            # apply_folder records its own interruptions; one during the
            # reads before it leaves this folder untouched - recorded, so
            # an empty outcome is never read as "already up to date"
            if not applying:
                fail(outcome, f"Interrupted (Ctrl-C) before anything was changed for "
                              f"{directory}")
            raise
        except IdentityLost as e:
            fail(outcome, f"{shown_name(directory)}: {e.problem}")
            report["identity_lost"] = directory
            report["lost"] = {"stage": "preview" if dry_run else "writing", "why": e.summary}
        except Exception as e:
            logging.error(f"An error occurred while processing directory {directory}: {e}",
                          exc_info=True)
            fail(outcome, f"An error occurred while processing directory {directory}: {e}",
                 log=False)

    if not planned_run:
        # One pass: dry runs, and callers that ask for no confirmation.
        for parent_path, directory in targets:
            if not dry_run and log_stopped():
                break                            # the rest: not reached
            outcome = new_outcome(directory)
            # Registered, headed and assessed under one handler: a Ctrl-C
            # before the outcome is registered leaves the folder not
            # reached; after it, one that no step recorded (the heading,
            # between steps) fails it - never left empty, which would read
            # as "already up to date". An assessment that finished stands.
            try:
                outcomes.append(outcome)
                folder_heading(directory)
                run_one(parent_path, directory, outcome,
                        stamp=stamps_of.get(os.path.join(parent_path, directory)))
            except KeyboardInterrupt:
                if (any(o is outcome for o in outcomes) and not outcome["problem"]
                        and not outcome["assessed"]):
                    fail(outcome, f"Interrupted (Ctrl-C) before anything was changed for "
                                  f"{directory}")
                raise
            finally:
                _IN_FOLDER = False
            if outcome.get("not_reached"):
                outcomes.remove(outcome)
            if report.get("identity_lost"):
                break                            # the rest: not reached
        return counters["failed"]

    # A real run: PLAN every folder first - read-only, detail to the log -
    # then ask, then process ONLY the planned folders, each planned again
    # from fresh reads and refused if it no longer matches what was shown.
    report["phase"] = "planning"
    # refused before planning (symlinks, invalid --single targets): already
    # counted in outcomes - shown in the PLAN, never added twice
    early = [(o["name"], o["problem"]) for o in outcomes]
    planned = []
    lost = None
    with quiet_screen():
        for parent_path, directory in targets:
            FILE_LOG.info(f"Planning directory: {directory}")
            try:
                prep, problem = plan_folder(
                    client, parent_path, directory,
                    stamp=stamps_of.get(os.path.join(parent_path, directory)), **options)
            except IdentityLost as e:
                # --check-stamped: planning stops here - no PLAN, no question
                lost = (directory, e)
                break
            except Exception as e:
                logging.error(f"An error occurred while planning directory {directory}: {e}",
                              exc_info=True)
                prep, problem = None, (f"An error occurred while planning directory "
                                       f"{directory}: {e} (details in the log)")
            else:
                if problem:
                    logging.error(problem)   # the log only: the PLAN shows it on screen
            planned.append((parent_path, directory, prep, problem))

    def assessed(directory, prep):
        """--check-stamped: a folder with nothing to change, fully assessed
        while planning - recorded as it stands, never processed again."""
        outcome = new_outcome(directory)
        outcome.update(unchanged=not no_update, assessed=True, kept=prep["kept"])
        FILE_LOG.info(f"{directory}: nothing to change (assessed while planning) - not "
                      f"processed again")
        return outcome

    def no_action(prep, problem):
        return check_stamped and not problem and not needs_action(prep, no_update)

    if lost:
        # what planning found stands: refusals fail, folders with nothing to
        # change are up to date; the folders planned with changes, and those
        # not yet planned, are not reached - nothing was written or renamed
        directory, e = lost
        for _, name, prep, problem in planned:
            if problem:
                fail(reserve(name), problem, log=False)
            elif no_action(prep, problem):
                outcomes.append(assessed(name, prep))
        fail(reserve(directory), f"{shown_name(directory)}: {e.problem}")
        report["identity_lost"] = directory
        report["lost"] = {"stage": "planning", "why": e.summary,
                          "planned": sum(1 for _, _, prep, problem in planned
                                         if not problem and needs_action(prep, no_update)),
                          "unplanned": len(targets) - len(planned) - 1}
        FILE_LOG.info("Planning stopped - nothing written to ArchivesSpace or renamed")
        return counters["failed"]

    show(print_rename_plan, planned, no_update, no_rename, rename_mkv, media_format, early)
    counts = plan_counts(planned, early)
    if log_stopped():
        # the PLAN is on the screen, but the log already failed: nothing is
        # asked and nothing written
        report["log_stopped"] = "before writing"
        return 0
    actionable = counts["update"] or counts["rename"] or counts["media"]
    if actionable:
        if not confirm(plan_heading(counts)):
            FILE_LOG.info("Cancelled at the confirmation prompt - nothing written or renamed")
            report["cancelled"] = True
            return 0
        FILE_LOG.info("Confirmed with yes - writing")

    # Refused in the PLAN: left as they are (the PLAN said why), and
    # recorded now, before anything is written, so a run that stops part
    # way still counts each one as Failed with its reason - never as "not
    # reached". With --check-stamped, so is each folder with nothing to
    # change: assessed while planning, it stands as up to date. Folders
    # written below take their places among them, so RESULT keeps the
    # folder order.
    recorded_ahead = []
    for parent_path, directory, planned_prep, problem in planned:
        if problem:
            outcome = reserve(directory)
            fail(outcome, problem, log=False)
            recorded_ahead.append(outcome)
        elif no_action(planned_prep, problem):
            outcome = assessed(directory, planned_prep)
            outcomes.append(outcome)
            recorded_ahead.append(outcome)
    if check_stamped and not actionable:
        return counters["failed"]            # nothing to change: nothing asked, nothing done

    report["phase"] = "writing"
    show(print_section, "WRITING")
    for parent_path, directory, planned_prep, problem in planned:
        if problem or no_action(planned_prep, problem):
            recorded_ahead.pop(0)                # recorded above
            continue
        if log_stopped():
            continue                             # not reached: nothing done to it
        outcome = new_outcome(directory)
        # Registered, headed and processed under one handler, as in the
        # one-pass loop above: a Ctrl-C before the outcome is registered
        # leaves the folder not reached; after it, one that no step recorded
        # (the heading, the arguments for run_one) fails it - never left
        # empty, which would read as "already up to date". An assessment that
        # finished, and what a step recorded, stand. The same with or without
        # --check-stamped.
        try:
            ahead = len(outcomes)
            if recorded_ahead:   # by identity, not ==: two outcomes can hold the same values
                ahead = next(i for i, o in enumerate(outcomes) if o is recorded_ahead[0])
            outcomes.insert(ahead, outcome)
            folder_heading(directory)
            run_one(parent_path, directory, outcome, planned_prep,
                    stamp=stamps_of.get(os.path.join(parent_path, directory)))
        except KeyboardInterrupt:
            if (any(o is outcome for o in outcomes)
                    and not outcome["problem"] and not outcome["assessed"]):
                fail(outcome, f"Interrupted (Ctrl-C) before {directory} was finished"
                     if outcome["done"] else
                     f"Interrupted (Ctrl-C) before anything was changed for {directory}")
            raise
        finally:
            _IN_FOLDER = False
        if outcome.get("not_reached"):
            outcomes.remove(outcome)
        if report.get("identity_lost"):
            break                                # the rest: not reached

    return counters["failed"]


def where_details():
    """Where the closing line of RESULT sends staff for more: the log - or,
    once the log could not be written, the screen itself."""
    return "the log is incomplete: keep this screen" if log_problem() else "details in the log"


def lost_text(report, outcomes, not_reached):
    """What RESULT says when --check-stamped stopped on a lost identity: where
    it stopped (a preview, planning, or after yes), why, and what stands.
    Nothing is ever said to be rolled back, or unchanged after a change; a
    change whose outcome is unknown is said to be unknown, never kept."""
    name = shown_name(report["identity_lost"])
    info = report.get("lost") or {}
    why, stage = info.get("why", LOST_RECORD), info.get("stage", "preview")
    where = where_details()
    if stage == "preview":
        return (f"The preview stopped at {name}: {why}. The previews not yet done count as not "
                f"reached; the results above stand ({where})")
    if stage == "planning":
        parts = [f"{n} {label}" for n, label in ((info.get("planned", 0), "planned but not applied"),
                                                 (info.get("unplanned", 0), "not yet planned"))
                 if n]
        return (f"Planning stopped at {name}: {why}. No PLAN was shown, and nothing was written "
                f"to ArchivesSpace or renamed"
                + (f". Not reached: {', '.join(parts)}" if parts else "") + f" ({where})")
    confirmed = any(o["done"] for o in outcomes)
    unsure = sum(1 for o in outcomes if o["uncertain"])
    unknown = (f"{unsure} folder{'' if unsure == 1 else 's'} before it "
               f"{'has' if unsure == 1 else 'have'} an unknown outcome - check "
               f"{'it' if unsure == 1 else 'them'} as NEEDS ATTENTION says")
    if confirmed and unsure:
        before = f"The changes confirmed before it are kept (not rolled back); {unknown}"
    elif confirmed:
        before = "The changes made before it are kept (not rolled back)"
    elif unsure:
        before = f"No change was confirmed before it; {unknown} (nothing is rolled back)"
    else:
        before = "Nothing was written to ArchivesSpace or renamed before it"
    rest = (f". {not_reached} approved folder{'' if not_reached == 1 else 's'} not yet processed "
            f"count{'s' if not_reached == 1 else ''} as not reached" if not_reached else "")
    return (f"The run stopped at {name}: {why}. {before}, and folders already up to date or "
            f"refused stand as shown{rest} ({where})")


def print_rename_result(report, dry_run, elapsed=None, stopped=False, interrupted=False,
                        logout_interrupted=False):
    """FOLDERS (each target once, in one category), CHANGES MADE (confirmed,
    kept changes), the targets that need a person, then the log's path."""
    outcomes = report.get("outcomes", [])
    lost = report.get("identity_lost")       # --check-stamped: the run stopped there
    stopped = stopped or bool(lost)
    groups = {}
    for outcome in outcomes:
        groups.setdefault(outcome_category(outcome, dry_run), []).append(outcome)
    count = lambda key: len(groups.get(key, []))
    not_reached = max(report.get("selected", 0) - len(outcomes), 0) if stopped else 0
    # -d only, and never targets: shown apart from them (T-193). A scan (or a
    # --single run's checks) cut short has only partial lists and counts,
    # never shown as the batch's.
    scan_cut = report.get("phase") in ("listing", "selecting")
    stamped, unrecognized = (([], []) if scan_cut else
                             (report.get("stamped", []), report.get("unrecognized", [])))
    print_result([
        ("Targets selected", report.get("selected", 0), "neutral", True),
        ("Would be done" if dry_run else "Done", count("done"), "ok"),
        ("Already up to date", count("current"), "neutral"),
        ("Partly done", count("partly"), "attention"),
        ("Failed", count("failed"), "bad"),
        ("Outcome unknown", count("unknown"), "unknown"),
        ("Not reached (the run stopped)", not_reached, "attention"),
        ("Already stamped (skipped)", len(stamped), "neutral"),
        ("Not recognized", len(unrecognized), "attention"),
    ], title="FOLDERS - dry run" if dry_run else "FOLDERS")
    if scan_cut and report.get("phase") == "selecting":
        print("\n  The selection did not finish: the run stopped while checking the selected\n"
              "  folders, so these counts are incomplete.")
    elif scan_cut:
        print("\n  The folder scan did not finish: the run stopped while listing the batch\n"
              "  folder, so these counts are incomplete.")
    if stamped:
        # the names went to the log when the scan finished - unless the log
        # has failed, which RESULT is then followed by "NOT saved log"
        named = "" if log_problem() else " The log names them."
        print(f"\n  {Colors.DIM}Already stamped: their names already carry a RefID, so they were "
              f"skipped{Colors.RESET}\n  {Colors.DIM}without checking their ArchivesSpace records "
              f"or media.{named}{Colors.RESET}")
    if unrecognized:
        print("\n  Not recognized - JPC_AV_ entries left alone:")
        for name in unrecognized:
            print(f"    {name}")

    requested = report.get("requested", [])
    made = lambda step: sum(1 for o in outcomes if step in o["done"])
    labels = {"update": ("ArchivesSpace records updated", "Would update ArchivesSpace records"),
              "media": ("Media files renamed", "Would rename media files"),
              "rename": ("Folders renamed", "Would rename folders")}
    rows = [(labels[step][dry_run], made(step), "ok", True) for step in requested]
    if "update" in requested:
        rows.append(("Records already correct (not rewritten)",
                     sum(1 for o in outcomes if o["unchanged"]), "neutral"))
    # a stamped folder whose preview finished: never one that failed
    rows.append(("Stamped folder names kept",
                 sum(1 for o in outcomes if o.get("kept") and not o["problem"]), "neutral"))
    print_result(rows, title="WOULD CHANGE" if dry_run else "CHANGES MADE")

    attention = [o for key in ("partly", "unknown", "failed") for o in groups.get(key, [])]
    if attention:
        words = {"partly": "partly done", "unknown": "outcome unknown", "failed": "failed"}
        steps = {"update": "ArchivesSpace updated", "media": "media file renamed",
                 "rename": "folder renamed"}
        # a dry run only proposes: what it found, never said as done
        proposed = {"update": "update ArchivesSpace", "media": "rename the media file",
                    "rename": "rename the folder"}
        print_section("NEEDS ATTENTION")
        for outcome in attention:
            key = outcome_category(outcome, dry_run)
            color = {"partly": Colors.YELLOW, "unknown": Colors.YELLOW}.get(key, Colors.RED)
            print(f"  {Colors.BOLD}{shown_name(outcome['name'])}{Colors.RESET}  "
                  f"{color}{words[key]}{Colors.RESET}")
            if outcome["done"] and dry_run:
                print(f"      proposed (dry run, not done): "
                      f"{', '.join(proposed[s] for s in outcome['done'])}")
            elif outcome["done"]:
                print(f"      done: {', '.join(steps[s] for s in outcome['done'])}")
            print(f"      {outcome['problem']}")
            if outcome["manual"] and outcome["manual"] != outcome["problem"]:
                print(f"      {Colors.RED}{Colors.BOLD}{outcome['manual']}{Colors.RESET}")
        if any(outcome_category(o, dry_run) in ("partly", "unknown") for o in attention):
            print(f"\n  {Colors.BOLD}Inspect the named paths and resolve the reported problem "
                  f"before rerunning.{Colors.RESET}")
    if lost and not interrupted:
        # a late stop: the RefID check had passed, and runtimes may have been
        # read - say where it stopped and what stands, never more
        print(f"\n  {Colors.RED}{Colors.BOLD}{lost_text(report, outcomes, not_reached)}"
              f"{Colors.RESET}")
    elif stopped:
        # said from what was recorded: why it stopped, and how many targets
        # it never reached (none: not mentioned) - never a claim about the
        # order the folders were shown in
        if interrupted:
            why = "was interrupted (Ctrl-C)"
        elif report.get("log_stopped"):
            why = ("stopped because the log file could not be written - no change was started "
                   "after that")
        else:
            why = "stopped on an unexpected error"
        rest = (f"; {not_reached} target{'' if not_reached == 1 else 's'} not yet processed "
                f"count{'s' if not_reached == 1 else ''} as not reached" if not_reached else "")
        print(f"\n  {Colors.RED}{Colors.BOLD}The run {why}. The results above show what each "
              f"folder reached{rest} ({where_details()}){Colors.RESET}")
    elif logout_interrupted:
        print(f"\n  {Colors.YELLOW}{Colors.BOLD}Interrupted (Ctrl-C) while logging out, after "
              f"every folder was processed - the results above stand{Colors.RESET}")
    if dry_run:
        print(f"\n  {Colors.YELLOW}{Colors.BOLD}DRY RUN - nothing written to ArchivesSpace, "
              f"nothing renamed{Colors.RESET}")
    if elapsed:
        print(f"\n  {Colors.DIM}Time: {elapsed}{Colors.RESET}")


# Name endings, compared without regard to case. A *_fixity.txt is matched by
# its contents only: its stem never equals the media's name (T-183).
CHECKSUM_MANIFEST_EXTENSIONS = (".md5", ".sha1", ".sha256", ".sha512", "_fixity.txt")


def checksum_manifests_naming(dir_path, media_filename, names=None):
    """Checksum manifest files directly in dir_path (never in subfolders)
    whose contents reference the media file by name (the standard
    `<hash>  <filename>` form, or a sidecar named after the media). Returns
    their basenames, sorted.

    `names` (--check-stamped): dir_path's listing, just taken by the caller,
    whose media stamps were checked before it was used here - not listed a
    second time.

    Raises OSError if the folder cannot be listed or a manifest cannot be
    read: an inspection that could not complete is not "no manifests", and
    the caller refuses the rename rather than guess."""
    found = set()
    for name in (os.listdir(dir_path) if names is None else names):
        if not name.lower().endswith(CHECKSUM_MANIFEST_EXTENSIONS):
            continue
        path = os.path.join(dir_path, name)
        # os.stat, not os.path.isfile: isfile() turns an I/O error into
        # False, which would silently skip a real manifest. Errors propagate.
        if not stat.S_ISREG(os.stat(path).st_mode):
            continue
        stem = name[:name.rfind(".")]
        if stem == media_filename or stem == os.path.splitext(media_filename)[0]:
            found.add(name)  # sidecar named after the media (JPC_AV_00001.mkv.md5)
            continue
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:  # whole file, streamed: no size cap to slip past
                if media_filename in line:
                    found.add(name)
                    break
    return sorted(found)


class RenameUncertain(OSError):
    """The rename reported an error, but it may have landed anyway, or the
    target changed under it - the paths must be inspected."""


class PlaceholderLeft(OSError):
    """Not renamed, but the empty placeholder this run created is, or may
    be, left at the new name: it could not be removed, or could not be
    checked once made - it must be dealt with by hand before a rerun."""


class SourceGone(FileNotFoundError):
    """Not renamed: the source is no longer at its path (moved or removed
    by something else during the run), and nothing is left at the new
    name."""


class SourceChanged(OSError):
    """Not renamed: once the new name was reserved, the folder kept for the
    rename (rename_no_overwrite's `keep`) was no longer that folder -
    `changed` says what it is now (folder_now). Nothing was moved; the
    placeholder this call made was removed, unless `left` says what was
    left and what to check (_placeholder_cleanup)."""

    def __init__(self, changed, left=None):
        super().__init__(f"the folder {changed}")
        self.changed, self.left = changed, left


def _placeholder_state(path, placeholder, is_dir):
    """What is at path now, against the placeholder this call created
    (`placeholder`: its stat, taken when it was made): "own" - that same
    entry (device and inode, the same type), still empty: no size and
    nothing inside; "filled" - that same entry, no longer empty; "other" -
    another entry. An empty file or folder alone is not proof - someone
    else's could sit at the name. Timestamps are not compared: a share may
    report a new entry's times differently on a second look, and only an
    empty entry is ever removed. Raises OSError when path cannot be
    checked (FileNotFoundError, NotADirectoryError: nothing is there)."""
    now = os.lstat(path)
    if ((now.st_dev, now.st_ino) != (placeholder.st_dev, placeholder.st_ino)
            or stat.S_IFMT(now.st_mode) != stat.S_IFMT(placeholder.st_mode)):
        return "other"
    empty = os.listdir(path) == [] if is_dir else now.st_size == 0
    return "own" if empty else "filled"


def _own_placeholder(path, placeholder, is_dir):
    """True only when path is still the placeholder this call created and
    still empty (_placeholder_state). Raises OSError when path cannot be
    checked: that is not "gone" either."""
    return _placeholder_state(path, placeholder, is_dir) == "own"


def _placeholder_cleanup(dst, placeholder, is_dir, folder):
    """rename_no_overwrite, once the folder kept for the rename (`folder`,
    its path) is found changed after the new name dst was reserved: the
    placeholder this call created is removed only when dst is provably
    still it - the same entry, still empty. Anything else at dst is left as
    it is, and is never named for deletion: what cannot be shown to be this
    call's own is not this call's to remove. When dst lies in that folder,
    the folder now there may not be the one the placeholder was made in -
    the placeholder may have gone with the folder that was moved. -> None
    when removed (or nothing is left to check), else what was left and
    what to check."""
    shown, what = shown_name(os.fspath(dst)), "folder" if is_dir else "file"
    inside = os.fspath(dst).startswith(os.path.join(os.fspath(folder), ""))
    went = (f"this run's own placeholder (an empty {what}) may have gone with the folder that "
            f"was at {shown_name(os.fspath(folder))} - find that folder and check it before "
            f"rerunning")
    try:
        state = _placeholder_state(dst, placeholder, is_dir)
    except (FileNotFoundError, NotADirectoryError):
        return f"nothing is at {shown} now; {went}" if inside else None
    except OSError as e:
        return (f"{shown} could not be checked ({e.strerror or e}), so whether it is the empty "
                f"placeholder this run created is unknown - it was left as it is; inspect it "
                f"before rerunning" + (f". If it is not that placeholder, {went}" if inside
                                       else ""))
    if state == "other":
        return (f"{shown} is not the placeholder this run created, so it was left as it is"
                + (f"; {went}" if inside else " - check it before rerunning"))
    if state == "filled":
        return (f"the placeholder this run created at {shown} is no longer empty, so it was "
                f"left as it is - check it before rerunning")
    try:
        (os.rmdir if is_dir else os.unlink)(dst)
    except OSError as e:
        return (f"the empty placeholder this run created at {shown} could not be removed "
                f"({e.strerror or e}) - delete it by hand before rerunning")
    return None


def rename_no_overwrite(src, dst, keep=None):
    """Rename src to dst, refusing atomically if dst exists.

    `keep`: (folder path, its (device, inode)) - the folder src is, or is
    in. Once the new name is reserved, just before the rename, that folder
    is checked again (folder_now): if it is no longer that folder, nothing
    is moved, this call's own placeholder is removed when dst is provably
    still it - else whatever is at dst is left as it is - and
    SourceChanged is raised (_placeholder_cleanup).

    os.rename silently REPLACES an existing destination (a file, or an empty
    directory), so an existence check taken earlier does not protect the
    moment of the rename. Instead the target NAME is claimed first with an
    exclusive create - O_EXCL for a file, mkdir for a directory - which is
    a single check-and-create operation on every filesystem (no hard links,
    so exFAT and network shares work). The rename then replaces only the
    placeholder this call just created; a collision raises FileExistsError
    before anything moves. A file placeholder is known by the descriptor
    its exclusive create returned (fstat), never by looking the name up
    again, which could reach another entry put there meanwhile; mkdir
    gives no descriptor, so a folder placeholder is looked up at once
    (lstat).

    A source that is not there is refused before anything is created
    (SourceGone): it is not a file to make a placeholder for. A placeholder
    that cannot be checked once made is left in place, unproven, and named
    (PlaceholderLeft); no rename is tried.

    If the rename reports failure, the placeholder is removed ONLY when the
    destination is provably still that placeholder (_own_placeholder) -
    then the rename cannot have landed, since a landed rename puts the
    source's own entry at dst. With the source still in place, the
    original error is raised; with the source gone (moved away by
    something else), SourceGone says so. On a network filesystem a rename
    can complete and still report an error (rename(2), BUGS); then the
    source is gone and dst holds the media, so dst is preserved and the
    error says the outcome is uncertain rather than "nothing changed". A
    path that cannot be checked is never taken as gone: whenever the
    source's whereabouts or the placeholder's identity is unknown, dst is
    left in place and the error (RenameUncertain) says what to check.
    """
    shown_src, shown_dst = shown_name(os.fspath(src)), shown_name(os.fspath(dst))  # display only
    try:
        is_dir = stat.S_ISDIR(os.stat(src).st_mode)   # follows a link, as isdir() did
    except FileNotFoundError as e:
        raise SourceGone(f"{shown_src} is no longer there (moved or removed during the run) "
                         f"- it was not renamed, and nothing was created at {shown_dst}; "
                         f"find where it went before rerunning") from e
    except OSError as e:
        raise OSError(f"{shown_src} could not be checked before the rename "
                      f"({e.strerror or e}) - it was not renamed, and nothing was "
                      f"created at {shown_dst}; check it before rerunning") from e
    if is_dir:
        os.mkdir(dst)                       # FileExistsError if dst is taken
    else:
        fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        placeholder = os.lstat(dst) if is_dir else os.fstat(fd)
    except OSError as e:
        # No rename was tried, so src is where it was; but the new entry
        # cannot be shown to be this call's own, so it is not removed.
        what = "folder" if is_dir else "file"
        raise PlaceholderLeft(f"{shown_src} was not renamed: an empty placeholder {what} was "
                              f"created at {shown_dst} to reserve the new name, but could not be "
                              f"checked afterwards ({e.strerror or e}), so it was not "
                              f"removed and may still be there - inspect {shown_dst} before "
                              f"rerunning (a rerun is refused while anything is at that "
                              f"name)") from e
    finally:
        if not is_dir:
            os.close(fd)
    if keep is not None:
        changed = folder_now(*keep)[1]
        if changed:
            raise SourceChanged(changed, _placeholder_cleanup(dst, placeholder, is_dir, keep[0]))
    try:
        os.rename(src, dst)                 # replaces our own placeholder only
    except OSError as e:
        try:
            os.lstat(src)
            src_state = "here"
        except FileNotFoundError:
            src_state = "gone"
        except OSError as e_src:
            src_state = f"could not be checked ({e_src.strerror or e_src})"
        try:
            own, dst_state = _own_placeholder(dst, placeholder, is_dir), None
        except OSError as e_dst:
            own, dst_state = False, f"could not be checked ({e_dst.strerror or e_dst})"
        if src_state not in ("here", "gone"):
            raise RenameUncertain(f"{e}; and {shown_src} {src_state}, so where it is now is "
                          f"unknown - {shown_dst} was left in place; check both before "
                          f"rerunning") from e
        if not own and src_state == "gone":
            why = dst_state or "is not the empty placeholder this run created"
            raise RenameUncertain(f"{e}; but {shown_src} is gone and {shown_dst} {why}, so the "
                          f"rename may have completed anyway - {shown_dst} was left in "
                          f"place; check it before rerunning") from e
        if not own:
            raise RenameUncertain(f"{e}; {shown_dst} no longer looks like the empty placeholder "
                          f"this run created, so it was left in place - check it "
                          f"before rerunning") from e
        reason = (e if src_state == "here" else
                  f"{shown_src} is no longer there (moved or removed during the run) - "
                  f"it was not renamed")
        try:
            (os.rmdir if is_dir else os.unlink)(dst)
        except OSError as e2:
            also = "" if src_state == "here" else f", and find where {shown_src} went,"
            raise PlaceholderLeft(f"{reason}; and the empty placeholder left at {shown_dst} could "
                          f"not be removed ({e2}) - delete it by hand{also} before "
                          f"rerunning") from e
        if src_state == "gone":
            raise SourceGone(f"{reason}, and the empty placeholder this run created at "
                             f"{shown_dst} was removed; find where it went before "
                             f"rerunning") from e
        raise


def record_identity_problem(record, object_id, catalog_number, ref_id):
    """Why `record` is not the archival object the lookup verified, or None.
    Checked on the re-fetch that precedes every write: uri, resource, item
    level, component_id and ref_id must all match what was verified.
    Only the verified values are named; the server's mismatched values
    are never echoed."""
    if not isinstance(record, dict):
        return "is not a record"
    expected_uri = f"/repositories/{aspace_client.REPO_ID}/archival_objects/{object_id}"
    if record.get("uri") != expected_uri:
        return f"identifies as a different record, not {expected_uri}"
    resource = record.get("resource")
    if not isinstance(resource, dict) or resource.get("ref") != aspace_client.RESOURCE_URI:
        return "is outside the configured resource"
    if record.get("level") != "item":
        return "has a different level, not item"
    if record.get("component_id") != catalog_number:
        return f"has a different component_id, not {catalog_number}"
    if record.get("ref_id") != ref_id:
        return f"has a different ref_id, not the verified {ref_id}"
    return None


def fetch_archival_object(client, object_id):
    """
    Fetch the full JSON representation of an archival object from ArchivesSpace.
    Args:
        client (ASpaceClient): Authenticated shared client.
        object_id (str): The archival object ID.
    Returns:
        dict: The JSON data of the archival object, or None if the fetch fails.
    """
    return client.get(f"/repositories/{aspace_client.REPO_ID}/archival_objects/{object_id}")

def update_archival_object(client, object_id, updated_data):
    """
    Update an archival object in ArchivesSpace with modified data.

    The shared client's update_record enforces the scope lock: it refuses a
    payload whose own uri doesn't match the endpoint, or whose record lives
    outside the configured resource.

    Args:
        client (ASpaceClient): Authenticated shared client.
        object_id (str): The archival object ID.
        updated_data (dict): The updated JSON data.
    Returns:
        dict: The API response JSON on success, or None if the update fails
        (including a scope-lock refusal - nothing is sent in that case).
    """
    uri = f"/repositories/{aspace_client.REPO_ID}/archival_objects/{object_id}"
    return client.update_record(uri, updated_data)

class _CountedTarget(argparse.Action):
    """-d/--directory and --single: stored as argparse would store them, and
    each occurrence counted (in `<dest>_given`), whatever spelling was used
    (-d PATH, -dPATH, --directory=PATH, an abbreviation), so main() can
    refuse a second one in a --check-stamped preview. Only options are
    counted - a value that looks like one is still a value."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        given = f"{self.dest}_given"
        setattr(namespace, given, getattr(namespace, given, 0) + 1)


def build_parser():
    """The command-line parser (module-level so tests can check it against -h)."""
    parser = styled_parser(["-d PATH [options]", "--single PATH [PATH ...] [options]"],
                           get_colored_help, [TARGET_OPTIONS, OPTIONS],
                           hide_values=True)   # an argument error never repeats what was typed
    # -d and --single are genuinely mutually exclusive targets - allowing both
    # used to silently ignore the -d directory in favor of --single.
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument('-d', '--directory', type=str, required=False, metavar='PATH',
                              action=_CountedTarget, help=argparse.SUPPRESS)
    target_group.add_argument('--single', nargs='+', metavar='PATH', action=_CountedTarget,
                              help=argparse.SUPPRESS)
    parser.add_argument('-n', '--dry-run', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('-v', '--verbose', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--no-rename', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--no-update', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--check-stamped', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--rename-media', '--rename-mkv',  # --rename-mkv kept as an alias
                        dest='rename_mkv', action='store_true', help=argparse.SUPPRESS)
    # Format flags: ONE format per run (mutually exclusive group so future
    # formats - --wav, --mp3 - can't be combined either).
    format_group = parser.add_mutually_exclusive_group()
    format_group.add_argument('--mp4', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--env', metavar='NAME', help=argparse.SUPPRESS)
    parser.add_argument('--no-color', action='store_true', help=argparse.SUPPRESS)

    # The easy mistake: a folder path typed without -d. argparse only says
    # "unrecognized arguments"; say what to type instead - without the
    # path itself (hide_values: what was typed is never repeated). The
    # leftovers are kept as a list, so one path with a space in it and two
    # paths stay apart.
    plain_parse = parser.parse_known_args
    leftovers = []

    def parse_known_args(args=None, namespace=None):
        leftovers[:] = []
        namespace, extras = plain_parse(args, namespace)
        leftovers[:] = extras
        return namespace, extras

    def folder_hint(message):
        paths = [a for a in leftovers if not a.startswith("-")]
        if not message.startswith("unrecognized arguments") or not paths:
            return ""
        if len(paths) == 1:
            return ("\n       a folder path needs -d in front of it: -d PATH"
                    "\n       (or --single PATH ... for JPC_AV_ folders named one by one)")
        return ("\n       folder paths need -d in front (one folder holding JPC_AV_ "
                "subfolders) or --single (the JPC_AV_ folders themselves)")
    parser.parse_known_args, parser.error_hint = parse_known_args, folder_hint
    return parser


def run_title_and_mode(args):
    """The run's heading and Mode line, built from the steps it will take."""
    steps = []
    if not args.no_update:
        steps.append("update ArchivesSpace records")
    if not args.no_rename:
        steps.append("rename folders")
        if args.rename_mkv:
            steps.append("rename media files")
    if args.no_update:
        title = "Rename AV folders" + (" and media files" if args.rename_mkv else "")
    elif args.no_rename:
        title = "Update ArchivesSpace records"
    else:
        title = HELP_TITLE
    return title, " + ".join(steps)


MEDIA_LABELS = {
    "mkv": ".mkv  (JPC_AV_00001/JPC_AV_00001.mkv)",
    "mp4": ".mp4 optical disc  (JPC_AV_14180/access_JPC_AV_14180/JPC_AV_14180.mp4) - top folder renamed only",
}


def print_rename_header(title, target, args, mode, media_format):
    """The opening lines: Target, Input (the -d folder, or each --single
    path), Mode (the steps), Media, and Dry run."""
    if args.single:
        paths = [shown_name(os.path.abspath(p.rstrip('/') or p)) for p in args.single]
        source = f"{len(paths)} folder{'' if len(paths) == 1 else 's'} (--single)"
    else:
        paths, source = [], shown_name(os.path.abspath(args.directory))
    print_run_header(title, target=target, input=source, mode=mode,
                     extra=[("Media", MEDIA_LABELS[media_format]),
                            ("Dry run", args.dry_run and
                             f"{Colors.YELLOW}{Colors.BOLD}nothing is written to ArchivesSpace, "
                             f"nothing is renamed (the log is still saved){Colors.RESET}"),
                            ("Stamped", args.check_stamped and
                             ("previewed too" if args.dry_run else
                              "updated too where needed, names kept")
                             + " - each RefID is checked first (--check-stamped)")])
    for path in paths:
        print(f"             {path}")


def confirm_run(heading):
    """The yes prompt after the PLAN (its counts are just above). Anything
    but yes - no, blank, closed input, Ctrl-C - writes nothing and renames
    nothing."""
    print(f"\n  {Colors.BOLD}{heading}{Colors.RESET}")
    try:
        answer = input("\n  Type yes to go ahead, anything else to cancel: ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() == "yes"


def main():
    """
    Main function to:
    1. Authenticate with ArchivesSpace.
    2. Process directories to extract video metadata, update ASpace records, and rename directories.
    3. Log out from ArchivesSpace.
    """
    parser = build_parser()
    args = parser.parse_args()
    if args.no_color:
        Colors.disable()
    media_format = 'mp4' if args.mp4 else 'mkv'

    # --check-stamped (T-193): with or without --dry-run, never with
    # --no-update - refused here, before creds.py, the log or ArchivesSpace.
    if args.check_stamped and args.no_update:
        parser.error(CHECK_NO_UPDATE)
    for dest in ("single", "directory"):
        if args.check_stamped and getattr(args, f"{dest}_given", 0) > 1:
            parser.error(CHECK_REPEATED[dest])

    # creds.py: say what is actually wrong - a broken environments
    # declaration gets its precise message, a missing file the format hint.
    if not aspace_client.ENVIRONMENTS:
        print_status("error", aspace_client.CONFIG_ERROR
                     or "creds.py not found or missing required fields")
        if not aspace_client.CONFIG_ERROR:
            print("    See creds_template.py in the repo root for the format (an `environments` dict).")
        sys.exit(1)

    # Environment selection. Auto-selected at import when creds.py declares
    # exactly one environment; with several configured there is NO default -
    # an explicit --env is required every run, so the target is always a
    # deliberate choice (a forgotten flag can never mean "production").
    if args.env:
        try:
            aspace_client.select_environment(args.env)
        except ValueError as e:
            parser.error(str(e))
    elif aspace_client.ACTIVE_ENV is None:
        if len(aspace_client.ENVIRONMENTS) > 1:
            parser.error(f"multiple environments configured "
                         f"({', '.join(sorted(aspace_client.ENVIRONMENTS))}) - "
                         f"pass --env NAME to choose the target")
        parser.error(aspace_client.CONFIG_ERROR
                     or "no environments configured in creds.py (see creds_template.py)")

    # Validate: require either -d or --single (argparse enforces not-both)
    if not args.directory and not args.single:
        parser.error("either -d/--directory or --single is required")

    # --rename-media renames the media file DURING the rename step, which
    # --no-rename disables entirely - the combination would announce renames
    # and then do nothing. Reject it instead of exiting successfully.
    if args.rename_mkv and args.no_rename:
        parser.error("--rename-media cannot be combined with --no-rename "
                     "(--no-rename skips all renaming)")

    # mp4 mode renames the TOP DIRECTORY ONLY: the access manifest records
    # the mp4's filename/path, so stamping files inside the disc structure
    # would break manifest references.
    if args.rename_mkv and not MEDIA_FORMATS[media_format]["allow_media_rename"]:
        parser.error(f"--rename-media is not available with --{media_format} "
                     f"(renaming files inside the disc structure would break "
                     f"manifest references; only the top directory is renamed)")

    # --no-update --no-rename disables everything the script can do; it would
    # still authenticate and resolve records, then exit 0 having changed
    # nothing. Reject the no-op rather than report a clean success.
    if args.no_update and args.no_rename:
        parser.error("--no-update and --no-rename together leave nothing to do "
                     "(records untouched, nothing renamed)")

    # The arguments are sound: only now is anything created on disk.
    setup_logging(args.verbose)
    if args.verbose:
        logging.debug("Verbose mode enabled")

    # Start timing
    start_time = time.time()

    # The command and the Target line are the audit trail of which catalog
    # this run touched (production is shown loud on the screen; the log
    # file gets it plain).
    run_command = " ".join([os.path.basename(sys.executable)]
                           + [shell_word(a) for a in sys.argv])
    FILE_LOG.info("ArchivesSpace Directory Processing Script Started")
    FILE_LOG.info(f"Command: {run_command}")
    target = (f"{aspace_client.ACTIVE_ENV.upper()} ({aspace_client.ASPACE_URL}, "
              f"repo {aspace_client.REPO_ID}, resource {aspace_client.RESOURCE_ID})")
    title, mode = run_title_and_mode(args)
    show(print_rename_header, title, target, args, mode, media_format)
    print()

    # A -d folder that does not exist ends the run here, before logging in:
    # nothing was selected, so there is no result to show - the error and
    # the log's path.
    if args.directory and not os.path.isdir(args.directory):
        logging.error(f"Target directory does not exist: {shown_name(args.directory)}")
        finish_log()
        print()
        sys.exit(1)

    # Step 1: Authenticate with ArchivesSpace
    # (Always needed - even --no-update requires ASpace lookup for ref_id)
    client = RenameClient()
    if not client.login():
        logging.error(f"Could not log in: {client.login_problem}. Exiting the script.")
        finish_log()
        print()
        sys.exit(1)  # pre-loop failure - nothing was processed

    # Default to a failure if processing raises before returning a count, so an
    # unexpected crash can never look like a clean run.
    failed_count = 1
    stopped = interrupted = logout_interrupted = False
    report = {}
    try:
        # Step 2: Process directories and perform updates
        failed_count = rename_and_update_directories(
            client=client,
            target_dir=args.directory,
            dry_run=args.dry_run,
            no_rename=args.no_rename,
            no_update=args.no_update,
            verbose=args.verbose,
            rename_mkv=args.rename_mkv,
            single=args.single,
            media_format=media_format,
            report=report,
            confirm=confirm_run,
            check_stamped=args.check_stamped,
        )
    except KeyboardInterrupt:
        # The folder in progress has already recorded where it stopped
        # (partly done, or unknown when a write was cut off).
        logging.error("Interrupted by operator (Ctrl-C)")
        stopped = interrupted = True
    except Exception as e:
        # Catch unexpected errors during processing: the traceback goes to
        # the log file, the screen gets one line.
        logging.error(f"An error occurred during directory processing: {e}", exc_info=True)
        stopped = True
    finally:
        # Step 3: Ensure logout is always attempted, even if an error occurs.
        # A Ctrl-C during it comes after processing: the outcomes recorded
        # above stand, and RESULT still shows them (exit 130).
        try:
            client.logout()
        except KeyboardInterrupt:
            logging.error("Interrupted by operator (Ctrl-C) while logging out")
            logout_interrupted = True

    if report.get("stamp_stop") and not interrupted:
        # --check-stamped: a RefID stamp that could not be confirmed stops
        # the run before any runtime is read - the stop, and no RESULT
        print()
        show(print_stamp_stop, report["stamp_stop"], target, report.get("media_unchecked", ()))
        finish_log()
        print()
        sys.exit(130 if logout_interrupted else 1)

    unfinished = {"listing": "Interrupted while listing the batch folder: the folder scan "
                             "did not finish",
                  "checking": "Interrupted while checking RefID stamps against ArchivesSpace: "
                              "no runtime was read",
                  "selecting": "Interrupted while checking the selected folders: the "
                               "selection did not finish",
                  "planning": "Interrupted while planning"}
    if (report.get("cancelled") or report.get("log_stopped") == "before writing"
            or (interrupted and report.get("phase") in unfinished)):
        # Nothing was written and nothing renamed - no RESULT, which would
        # read as work done (or, mid-selection, give partial counts as totals).
        print()
        print_status("warning", unfinished.get(report.get("phase"), "Interrupted while planning")
                     if interrupted
                     else "Cancelled" if report.get("cancelled")
                     else "Stopped before writing: the log file could not be written")
        print(f"  {Colors.BOLD}Nothing written to ArchivesSpace, nothing renamed.{Colors.RESET}")
        finish_log()
        print()
        sys.exit(130 if interrupted or logout_interrupted else 1)

    elapsed_seconds = time.time() - start_time
    hours, remainder = divmod(int(elapsed_seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    elapsed_str = f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    show(print_rename_result, report, args.dry_run, elapsed_str,
         stopped=stopped or bool(report.get("log_stopped")),
         interrupted=interrupted, logout_interrupted=logout_interrupted)
    # Closed and checked before it is announced: "Saved log" only for a
    # log that holds the whole run.
    log_failed = finish_log()
    print()

    # Non-zero exit when any directory did not finish (failed, partly done or
    # of unknown outcome) or the log is incomplete, so automation/monitoring
    # can detect it. Ctrl-C keeps its 130 first.
    if interrupted or logout_interrupted:
        sys.exit(130)
    sys.exit(1 if failed_count or log_failed else 0)

if __name__ == "__main__":
    main()  # Run the main function

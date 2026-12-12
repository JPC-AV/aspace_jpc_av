"""The sheet contract: everything that makes a CSV valid for this collection.

Started as the single source of truth for column names (the source
spreadsheet occasionally renames its headers - edit the constants HERE and
nothing else; every tool imports them instead of carrying string literals,
including the required-column lists and -h help text). It now also holds
the shared rules every reader applies, so no two tools can disagree about a
sheet:

  - the catalog-number contract (JPC_AV_ + ASCII digits)
  - the AV date range (1940-2020) and two-digit-year resolution
  - reading an episode from the EJS Episode cell or a title (jpc-fill and
    the importer's EJS rule)
  - header rules (duplicates), overflow-cell and strict-quoting expectations
  - file safety: reading a sheet once (CsvSnapshot), skipping provenance
    lines (open_csv), never overwriting an input (clobber_problem),
    creating exactly the directory an output lands in (resolve_output_path)
    and saving through a temporary file only this run owns (save_via_temp)

Deliberately pure: standard library only, no network, no knowledge of
ArchivesSpace - so the Airtable pull and the public-only MADS checker can
use the rules without loading the importer. Talking to ArchivesSpace safely
is aspace_client.py's job.
"""

# ── Column headers (edit these when the export renames a column) ────────────
CATALOG = "CATALOG_NUMBER"                    # Component unique ID / container indicator
PARENT_REFID = "ASpace Parent RefID"          # Parent archival object link
TITLE = "ASpace Title"                        # Item title (falls back to CATALOG)
CREATION_DATE = "Creation or Recording Date"  # dates[] label: creation
EDIT_DATE = "Edit Date"                       # dates[] label: Edited
BROADCAST_DATE = "Broadcast Date"             # dates[] label: broadcast
ORIGINAL_FORMAT = "Original Format"           # extent_type (must match ASpace dropdown)
DESCRIPTION = "ASpace Scope and Contents Note"  # scopecontent note
PHYSTECH = "ASpace PhysTech Note"             # phystech note

# All columns that map to ArchivesSpace fields — must be present in the header.
REQUIRED_COLUMNS = [
    CATALOG,
    PARENT_REFID,
    TITLE,
    CREATION_DATE,
    EDIT_DATE,
    BROADCAST_DATE,
    ORIGINAL_FORMAT,
    DESCRIPTION,
    PHYSTECH,
]

# Date columns and the ArchivesSpace date label each one maps to.
DATE_COLUMNS = [
    (CREATION_DATE, "creation"),
    (EDIT_DATE, "Edited"),
    (BROADCAST_DATE, "broadcast"),
]

# Columns whose values update mode can change on an existing record. CATALOG
# is the matching key (never changed); PARENT_REFID is only used when creating.
MUTABLE_COLUMNS = [
    TITLE,
    CREATION_DATE,
    EDIT_DATE,
    BROADCAST_DATE,
    ORIGINAL_FORMAT,
    DESCRIPTION,
    PHYSTECH,
]

# Columns aspace_csv_export.py adds beyond the import-shaped ones (the
# importer ignores them). The exporter asserts this list and its own column
# list stay in sync.
EXPORT_AUDIT_COLUMNS = [
    "ASpace Ref ID", "Warnings", "MADS live", "Level", "Depth", "Path",
    "ASpace URI", "ASpace Staff Link", "MADS URL",
    "Created By", "Create Time", "Last Modified By", "Last Modified Time",
]

# Columns the exporter's --fill-parents mode reads (the episode and which
# file record under it: Edited, Promo, ...) and the note column it writes.
EJS_EPISODE = "EJS Episode"
FILE_TYPE = "ASpace File Type"
PARENT_NOTE = "Parent Note"

# The series a row belongs to: <<< ASpace_import >>>'s lookup of SOURCE's
# [[[ Sub-Series ]]], renamed there for the import CSV. EJS marks both
# Ebony/Jet Showcase and Celebrity Showcase. Required on create sheets only
# (the importer checks it; never written to ArchivesSpace), so it is not in
# REQUIRED_COLUMNS: exports and --update-only sheets do without it. The old
# name is never read as this column.
SUB_SERIES = "Sub-Series"
OLD_SUB_SERIES = "[[[ Sub-Series ]]]"

# Two Airtable fields in <<< ASpace_import >>>, carried by every pull:
#   ASpace Hold  - a checkbox; it ALONE decides whether an item is kept out
#                  of processing (held with no issue text still blocks)
#   ASpace Issue - text: what needs attention, held or not. Shown by the
#                  tools; never a reason to refuse a row by itself.
HOLD = "ASpace Hold"
ISSUE = "ASpace Issue"
HOLD_TICKED = "checked"  # how Airtable's text form writes a ticked checkbox

# The lookup copy of ((( ASpace_tracking )))'s "ASpace Item Record Created"
# as it appears in <<< ASpace_import >>> (and so in a pull): Yes once the
# item's record exists in ArchivesSpace. Only --check reads it.
CREATED_LOOKUP = "((( ASpace Item Record Created )))"


def near_miss_name(names, known):
    """The first name that differs from `known` only by case or surrounding
    whitespace ("ASpace Hold ", "aspace issue"), else None. Such a name
    looks right to a person but is a different column to every tool."""
    return next((n for n in names
                 if n != known and (n or "").strip().casefold() == known.casefold()), None)


def hold_name_problem(names):
    """A refusal message when a column or Airtable field is a near-miss of
    the hold or issue column ("ASpace Hold " with a trailing space, "aspace
    issue"), else None. A near-miss would be read as "no such column" and
    silently switch the hold off or drop the issue text; a genuinely absent
    column is fine."""
    for known in (HOLD, ISSUE):
        variant = near_miss_name(names, known)
        if variant is not None:
            return (f"{variant!r} is not spelled exactly {known!r} - rename it in "
                    f"Airtable (a misspelled hold or issue column would be ignored)")
    return None


def hold_problem(row):
    """Why a row may not be processed because of its hold, or None.

    The ASpace Hold cell is either "checked" (held) or blank (not held) -
    exactly what an Airtable pull writes. Any other value is refused as
    unreadable rather than guessed at. A held row with no ASpace Issue text
    still blocks. A sheet without the column is not guarded (returns None)."""
    value = row.get(HOLD)
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if value.lower() == HOLD_TICKED:
        reason = (row.get(ISSUE) or "").strip()
        return f"on hold: {reason}" if reason else "on hold (no reason given)"
    return (f"{HOLD} value {value!r} not understood - it must be '{HOLD_TICKED}' "
            f"or blank; fix it in Airtable and pull again")


def open_issue(row):
    """The ASpace Issue text of a row that is NOT held, else None - shown to
    the operator as something to look at, never a reason to refuse the row
    (a held row's issue is already its hold reason)."""
    if hold_problem(row):
        return None
    text = (row.get(ISSUE) or "").strip()
    return text or None


# The catalog-number contract, shared by every tool: JPC_AV_ followed by
# ASCII digits (the same rule check_mads.py and the rename tool apply).
# A near-miss like JPC_AV_12O01 (letter O) must never become a record.
import re as _re
CATALOG_NUMBER_RE = _re.compile(r"JPC_AV_[0-9]+")


# ArchivesSpace's standard date types. A stored date's date_type comes from
# the server's reply, so it is only ever named from this list - anything
# else is described, never quoted.
DATE_TYPES = ("single", "inclusive", "bulk")


def date_type_text(value):
    """A stored date's date_type as fixed text: "single", "inclusive" or
    "bulk" as written; "missing" when absent or empty; "unrecognized" for
    anything else - never the value itself."""
    if value is None or value == "":
        return "missing"
    if isinstance(value, str) and value in DATE_TYPES:
        return value
    return "unrecognized"


# The JPC AV material spans 1940-2020: no item, edit, or broadcast date can
# fall outside that range. Every parsed date (full, partial, or two-digit
# year) is checked against it, so an impossible year is rejected as a typo
# instead of being written into the catalog.
AV_DATE_YEAR_RANGE = (1940, 2020)


def resolve_two_digit_year(year):
    """Map the year strptime('%y') produced (its own 1969-2068 window) onto
    the collection's range: 40-99 -> 1940-1999, 00-20 -> 2000-2020. Anything
    else (21-39) is impossible in either century and is returned out of
    range so the caller rejects it."""
    yy = year % 100
    return 1900 + yy if yy >= 40 else 2000 + yy


def begin_in_range(begin):
    """True if a stored/parsed begin value (YYYY, YYYY-MM or YYYY-MM-DD)
    starts with a year inside AV_DATE_YEAR_RANGE; False for anything else."""
    # ASCII digits only: str.isdigit() also accepts superscripts and other
    # Unicode digits that int() then rejects.
    return (isinstance(begin, str) and _re.fullmatch(r"[0-9]{4}", begin[:4]) is not None
            and year_in_range(int(begin[:4])))


def year_in_range(year):
    """True if a four-digit year falls inside AV_DATE_YEAR_RANGE."""
    return AV_DATE_YEAR_RANGE[0] <= year <= AV_DATE_YEAR_RANGE[1]


def valid_catalog_number(value):
    """True for a well-formed catalog number (JPC_AV_ + ASCII digits)."""
    return isinstance(value, str) and CATALOG_NUMBER_RE.fullmatch(value) is not None


# ── Episodes: the EJS Episode cell and the episode a title names ─────────────
# Moved unchanged from aspace_csv_export.py (T-162): jpc-fill and the
# importer read episodes with the same code. episode_identity, below them,
# is the importer's stricter reading of one episode for the EJS rule.
_EPISODE_TITLE_RE = _re.compile(r"Episode\s+(.+)", _re.IGNORECASE)
# The title pattern is "<Series>, Episode <n>[, <Qualifier>]": the episode
# is one whole comma-separated part of the title.
_EPISODE_WORD_RE = _re.compile(r"\bepisode\b", _re.IGNORECASE)
_EPISODE_PART_RE = _re.compile(r"episode\s+([0-9]+|[a-z]+)", _re.IGNORECASE)
# Any later comma part holding an episode-shaped number - a standalone two-
# or four-digit number (Celebrity Showcase / EJS) - means the title may name
# more than one episode ("4007", "and 4007", "or 4007", "plus 4007",
# "4007/4008", "thru 4008"), whatever word sits in front of it. Qualifiers
# with single digits ("Tape 1 of 3") read normally; one with such a number
# ("30-second promo") is refused - failing toward review, never a guess.
_EPISODE_SHAPED_NUMBER_RE = _re.compile(r"(?<![0-9])(?:[0-9]{2}|[0-9]{4})(?![0-9])")
UNCLEAR = object()  # the title mentions an episode, but not one it is safe to read


def episode_from_title(title):
    """(key, text) for the episode a title names.

    key is the episode key (4006; "pilot"), None when the title names no
    episode, or UNCLEAR when it mentions one that cannot be read safely:
    two mentions ("... recut from Episode 4007"), or an episode part that is
    not a single number or word ("Episode 4006/4007", "Episode 4006-4007",
    "Episode 4006.5"). Those need a person, never a best guess. text is the
    episode part as written, for notes. EJS episodes are four digits and
    Celebrity Showcase two, so a number alone decides the program (the
    index refuses to run if two episodes share a key)."""
    title = title or ""
    mentions = len(_EPISODE_WORD_RE.findall(title))
    if mentions == 0:
        return None, ""
    parts = [p.strip() for p in title.split(",")]
    episode_parts = [p for p in parts if _EPISODE_WORD_RE.match(p)]
    if mentions == 1 and len(episode_parts) == 1:
        match = _EPISODE_PART_RE.fullmatch(episode_parts[0])
        # a later part naming another episode-shaped number means the
        # title may name more than one episode
        continued = any(_EPISODE_SHAPED_NUMBER_RE.search(p)
                        for p in parts[parts.index(episode_parts[0]) + 1:])
        if match and not continued:
            return episode_key(match.group(1)), episode_parts[0]
    shown = episode_parts[0] if episode_parts else title
    return UNCLEAR, shown


def episode_cell_rule(cell):
    """(value, note) for an EJS Episode cell, before any lookup.

    Airtable's EJS Episode is a single select whose options include TBD and
    several-episode lists ("14, 15"). Neither names one episode, so the row
    is left for a person with a note - a deliberate rule, not the result of
    a failed lookup, and never overridden by the title. One pair of wrapping
    quotes is dropped first: Airtable's Download CSV writes a comma-holding
    option as '"14, 15"'. note is None for an ordinary value."""
    value = (cell or "").strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1].strip()
    if value.casefold() == "tbd":
        return value, f"{EJS_EPISODE} is TBD - fill it once the episode is known"
    if "," in value:
        return value, (f"{EJS_EPISODE} {value!r} names more than one episode - "
                       f"choose the parent by hand")
    return value, None


def episode_key(value):
    """Comparable key for an episode, from a sheet cell ("4006", "Episode
    4006", "9", "4006.0" out of a spreadsheet) or an ArchivesSpace subseries
    title ("Episode 09", "Episode pilot"). Numbers compare as numbers, so a
    sheet's 9 finds "Episode 09"; anything else compares case-insensitively.
    Returns None for a blank."""
    value = (value or "").strip()
    match = _EPISODE_TITLE_RE.fullmatch(value)
    if match:
        value = match.group(1).strip()
    if not value:
        return None
    if _re.fullmatch(r"[0-9]+(\.0+)?", value):
        return int(value.split(".")[0])
    return value.casefold()


# The two programmes Sub-Series EJS covers, as episode_identity names them.
SHOWCASE = "EJS"               # Ebony/Jet Showcase: four-digit episodes, nine seasons
CELEBRITY_SHOWCASE = "EJCS"    # Ebony/Jet Celebrity Showcase: two digits (or pilot), no seasons


def episode_identity(text):
    """(programme, episode, season) for one episode as the EJS rule reads
    it (T-162), or None when it is not a canonical episode.

    Stricter than episode_key, and decided on the digit string, never on a
    number: a spreadsheet ".0" is dropped (4006.0 -> 4006), then
      - one ASCII digit 1-9 is Celebrity Showcase, written as two (9 -> 09);
      - two digits other than 00 are Celebrity Showcase;
      - four digits starting 1-9 are Showcase, the first digit its season;
      - the word pilot, in any case, is Celebrity Showcase's pilot.
    Anything else - 0, 00, three digits, 0601, 04006, five or more digits,
    non-ASCII digits, any other word - is None, so 0045 is never read as 45.
    season is None for Celebrity Showcase."""
    value = text.strip() if isinstance(text, str) else ""
    if _re.fullmatch(r"[0-9]+\.0+", value):
        value = value.split(".")[0]
    if value.casefold() == "pilot":
        return CELEBRITY_SHOWCASE, "pilot", None
    if not _re.fullmatch(r"[0-9]+", value):
        return None
    if len(value) == 1 and value != "0":
        return CELEBRITY_SHOWCASE, "0" + value, None
    if len(value) == 2 and value != "00":
        return CELEBRITY_SHOWCASE, value, None
    if len(value) == 4 and value[0] != "0":
        return SHOWCASE, value, int(value[0])
    return None


def overflow_problem(row, row_num):
    """A message if the row has cells beyond the header (DictReader files
    them under the None key), else None. ANY extra cell - blank or not -
    means the row's fields have shifted (an unquoted or trailing comma);
    every reader must refuse such a row the same way the importer does."""
    overflow = row.get(None)
    if not overflow:
        return None
    shown = next((v for v in overflow if (v or '').strip()), '')
    return (f"Row {row_num}: {len(overflow)} extra cell(s) beyond the header "
            f"(first: {shown!r}) - an unquoted or trailing comma? fix the row")


def duplicate_headers(headers):
    """Header names that collide after normalization (case, whitespace).

    DictReader silently keeps only the LAST exact duplicate's value, and a
    variant like "CATALOG_NUMBER " looks identical to a human while being a
    separate stale column - either can hide a bad value behind a good one.
    Empty header cells (stray trailing commas) are ignored. Returns a sorted
    list of descriptions, empty when the headers are clean.
    """
    groups = {}
    for header in headers or []:
        key = (header or '').strip().casefold()
        if key:
            groups.setdefault(key, []).append(header)
    return sorted(', '.join(repr(n) for n in names)
                  for names in groups.values() if len(names) > 1)


def resolve_output_path(custom, default_dir, default_name, create=True):
    """The path a report will be written to, with its parent directory
    created. A custom -o path stands on its own: its parent is created and
    the tool's default reports directory is never touched or required.
    create=False only names the path; ensure_parent creates its folder
    later (once the input has been read and found usable)."""
    import os
    path = custom or os.path.join(default_dir, default_name)
    if create:
        ensure_parent(path)
    return path


def ensure_parent(path):
    """Create the folder `path` will be written into, if it is missing."""
    import os
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)


def same_file(a, b):
    """True when two paths name the same file (resolved path or hard link)."""
    import os
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


def clobber_problem(input_path, out_path):
    """Why writing `out_path` would destroy `input_path`, or None. Check
    BEFORE any network work. The final path is compared, and so is the old
    fixed staging name out_path + ".tmp" (an input literally named
    report.csv.tmp is still refused, as before - save_via_temp itself never
    writes through an existing name)."""
    import os
    for candidate in (out_path, out_path + ".tmp"):
        if os.path.exists(candidate) and same_file(candidate, input_path):
            return (f"refusing to write {candidate} - it is the input file "
                    f"{input_path} (choose another -o)")
    return None


def save_via_temp(path, write, newline=None, encoding="utf-8"):
    """Save `path` in one step. write(f) writes the content into a new
    temporary file this call creates exclusively in the same folder - a
    unique name, opened with O_EXCL, so never through an existing file or
    link - which os.replace then moves into place as `path`, replacing what
    is there (a caller that must not overwrite checks before, as it always
    has). On any error or Ctrl-C before the move, only that temporary file
    is removed, while it is still the one this call created; an existing
    file or link at any staging name is never followed, truncated or
    deleted. A new file gets mode 0666 less the umask, as open() gives.
    Not a guarantee against power loss."""
    import os
    import secrets
    path = os.fspath(path)
    folder, name = os.path.split(os.path.abspath(path))
    tmp = os.path.join(folder, f"{name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                 0o666)
    owned = None
    try:
        st = os.fstat(fd)
        owned = (st.st_dev, st.st_ino)
        with os.fdopen(fd, "w", newline=newline, encoding=encoding) as f:
            fd = None
            write(f)
        os.replace(tmp, path)
        owned = None                      # moved into place: nothing left to remove
    finally:
        if fd is not None:
            os.close(fd)
        if owned is not None:
            _remove_owned(tmp, owned)


def save_new_via_temp(path, write, newline=None, encoding="utf-8"):
    """Save `path` only if nothing is there - never replacing anything.

    Like save_via_temp, write(f) fills a new temporary file this call
    creates exclusively in the same folder. Instead of os.replace, the file
    is published with os.link, which fails with FileExistsError when the
    name is taken - by a file, a folder or a link, even one another run
    created a moment ago - and never follows, truncates or replaces it. A
    folder whose filesystem cannot make hard links raises OSError: there is
    no fallback to replacing. Used where a file must never overwrite
    another (the export's --record package, T-166); save_via_temp keeps its
    replacing behaviour for everything else.

    Removing the temporary name is best effort and kept apart from the
    result: it is tried on every outcome, but only while that name is still
    the file this call created - a replaced or unowned entry is never
    deleted. Once os.link has succeeded the file IS saved: the call returns
    None, or the temporary path when it could not be removed, for the
    caller to report as a leftover. On failure the original error is raised
    - never replaced by a cleanup error - with .leftover set to the
    temporary path when that, too, could not be removed."""
    import os
    import secrets
    path = os.fspath(path)
    folder, name = os.path.split(os.path.abspath(path))
    tmp = os.path.join(folder, f"{name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                 0o666)
    owned = None
    try:
        st = os.fstat(fd)
        owned = (st.st_dev, st.st_ino)
        with os.fdopen(fd, "w", newline=newline, encoding=encoding) as f:
            fd = None
            write(f)
        os.link(tmp, path)                # fails on an existing name; never replaces
    except BaseException as error:
        if fd is not None:
            os.close(fd)
        if owned is not None and _remove_owned_checked(tmp, owned) is False:
            error.leftover = tmp          # reported with the error, never instead of it
        raise
    return tmp if _remove_owned_checked(tmp, owned) is False else None


def _remove_owned_checked(path, ident):
    """Remove `path` only while it is still the file (device, inode) this
    process created there. True: removed. None: nothing of ours is there
    (gone, or replaced by another entry, which is left alone). False: ours,
    or impossible to check, and not removed - a leftover to report."""
    import os
    import stat
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return False
    if (st.st_dev, st.st_ino) != ident or stat.S_ISLNK(st.st_mode):
        return None
    try:
        os.unlink(path)
    except FileNotFoundError:
        return None
    except OSError:
        return False
    return True


def _remove_owned(path, ident):
    """Remove `path` only while it is still the file (device, inode) this
    process created there - never a link, never someone else's file."""
    import os
    import stat
    try:
        st = os.lstat(path)
        if (st.st_dev, st.st_ino) == ident and not stat.S_ISLNK(st.st_mode):
            os.unlink(path)
    except OSError:
        pass


class CsvSnapshot:
    """The complete text of a CSV, read from disk ONCE.

    The importer validates a sheet, then authenticates, then processes it;
    handing the same snapshot to both steps guarantees the rows written are
    exactly the rows validated - a file rewritten in between is never seen.
    Accepted anywhere a path is (open_csv)."""

    def __init__(self, path):
        self.path = path
        with open(path, 'r', encoding='utf-8-sig', newline='') as f:
            self.text = f.read()

    def __str__(self):
        return str(self.path)  # a pathlib.Path is a valid input too


def open_csv(source):
    """Open a CSV for reading, skipping leading '#' provenance lines.

    `source` is a path or a CsvSnapshot. Export files carry the command
    that produced them as a '# ...' first line (so a sheet explains its own
    origin); every tool that reads CSVs opens them through here, making
    that line invisible to header parsing.
    """
    import io
    if isinstance(source, CsvSnapshot):
        f = io.StringIO(source.text, newline='')
    else:
        f = open(source, 'r', encoding='utf-8-sig', newline='')
    while True:
        pos = f.tell()
        line = f.readline()
        if not line.startswith('#'):
            f.seek(pos)
            return f


def read_problem(path, error):
    """How a list or sheet that could not be read is reported - the one
    wording for every reader (--list, --check, the MADS check)."""
    if isinstance(error, UnicodeDecodeError):
        return (f"could not read {path}: not UTF-8 text (byte {error.start}: {error.reason}) "
                f"- save the file as UTF-8 CSV")
    return f"could not read {path}: {error}"


def read_catalog_list(path):
    """Catalog numbers from a list file, order kept, duplicates dropped.

    Two shapes are accepted: plain text (one JPC_AV_xxxxx per line, blanks
    ignored) or a CSV with a CATALOG_NUMBER column - so an old import sheet
    or report can be fed straight back in. Returns (numbers, problem).
    Shared by the exporter (--list, --check) and check_mads.py.
    """
    import csv
    try:
        with open_csv(path) as f:
            pos = f.tell()
            headers = csv.DictReader(f, strict=True).fieldnames or []
            f.seek(pos)
            if CATALOG in headers:
                # CSV-shaped: the exact header must be present once - two
                # CATALOG_NUMBER columns would silently select the last.
                duplicates = duplicate_headers(headers)
                if duplicates:
                    return None, (f"{path}: duplicate column header(s): "
                                  f"{'; '.join(duplicates)} - remove the stale duplicate(s)")
                numbers = []
                for row_num, r in enumerate(csv.DictReader(f, strict=True), 1):
                    overflow = overflow_problem(r, row_num)
                    if overflow:
                        return None, f"{path}: {overflow}"
                    numbers.append((r.get(CATALOG) or '').strip())
            else:
                numbers = [line.strip().strip(',') for line in f
                           if not line.startswith('#')]
    except UnicodeDecodeError as e:
        return None, read_problem(path, e)
    except csv.Error as e:
        return None, f"could not parse {path} as CSV: {e}"
    except OSError as e:
        return None, read_problem(path, e)
    seen = set()
    ordered = []
    for n in numbers:
        if n and n not in seen:
            seen.add(n)
            ordered.append(n)
    if not ordered:
        return None, f"no catalog numbers found in {path}"
    return ordered, None

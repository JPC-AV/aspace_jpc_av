#!/usr/bin/env python3
"""
Pull one Airtable view to a CSV, the same shape as Airtable's own
"Download CSV": the view's visible columns in the view's order, its
filters and sort applied, cells as the text Airtable shows.

Read-only toward Airtable. The CSV lands in __airtable_exports__/ as
<view>_<YYYYMMDD_HHMM>.csv, ready for --fill-parents or the importer.
"""

import argparse
import csv
import io
import os
import re
import shlex
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import requests

import sheet_rules as col  # single source of truth for CSV header names
# The repo root holds what the tool folders share: aspace_client.py,
# console.py and creds.py.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from console import (Colors, print_status, print_header,  # shared display helpers
                     print_run_header, print_result, print_saved, print_next_step,
                     render_options, help_screen, styled_parser, started_by, typed_path)

# ==============================
# CONFIGURATION
# ==============================

# Every import batch comes from the <<< ASpace_import >>> table; only the
# view changes. IDs, not names, so renaming the base or table in Airtable
# does not break the pull.
BASE_ID = "appLc3BwqefNYUKoA"
TABLE_ID = "tblr44TB81eWVXmY1"

API_URL = "https://api.airtable.com/v0"
EXPORT_DIR = Path(__file__).resolve().parent / "__airtable_exports__"

# Required by cellFormat=string. Dates are ISO in Airtable, so neither
# changes a date; they only shape datetime and number fields.
TIME_ZONE = "America/New_York"
USER_LOCALE = "en-us"

TIMEOUT = 30          # seconds per request
PAGE_PAUSE = 0.25     # Airtable allows 5 requests/second per base
RATE_LIMIT_WAIT = 30  # Airtable asks for 30s after a 429
RATE_LIMIT_RETRIES = 3

# Token: airtable_pat_read_only in creds.py (repo root), else
# AIRTABLE_PAT_READ_ONLY in the shell.
import creds_loader  # noqa: E402
AIRTABLE_PAT_READ_ONLY = (creds_loader.setting("airtable_pat_read_only", "")
                          or os.environ.get("AIRTABLE_PAT_READ_ONLY", ""))
# How a refusal names the read token: where it comes from, never the token
READ_TOKEN = ("The Airtable read token", "airtable_pat_read_only", "AIRTABLE_PAT_READ_ONLY")

RUN_COMMAND = " ".join([os.path.basename(sys.executable)]
                       + [shlex.quote(a) for a in sys.argv])

# ==============================
# TERMINAL COLORS
# ==============================


# ==============================
# HELP MENU
# ==============================

TITLE = "Read an Airtable view (read-only)"
ARGUMENTS = [("VIEW", "", "Airtable view name, exactly as spelled (quote it if it has spaces)")]
OPTIONS = [("--no-color", "", "Disable colored output")]


def get_colored_help():
    """The -h screen, in the shared layout."""
    C = Colors
    return help_screen(TITLE, [
        ("DESCRIPTION", f"""    Saves one view of the <<< ASpace_import >>> table as a CSV, the same as
    Airtable's Download CSV: the view's visible columns in its order, with its
    filters and sort, plus {col.HOLD} and {col.ISSUE} even if the view hides
    them. Read-only toward Airtable.

    The view must be a grid view, and the name must match exactly
    (capitals and spaces count). A wrong name lists the table's views."""),
        ("USAGE", f"    {C.GREEN}${C.RESET} python3 data_import_export/airtable_pull.py VIEW"),
        ("ARGUMENTS", render_options(ARGUMENTS)),
        ("OPTIONS", render_options(OPTIONS)),
        ("TOKEN", """    airtable_pat_read_only in creds.py (or AIRTABLE_PAT_READ_ONLY in the shell).
    Read-only: scopes data.records:read and schema.bases:read, this base only."""),
        ("EXAMPLES", f"""    {C.GREEN}${C.RESET} python3 data_import_export/airtable_pull.py OpticalDisc-ASpace
    {C.GREEN}${C.RESET} python3 data_import_export/airtable_pull.py 'DVD batch 2'"""),
        ("OUTPUT", f"""    {C.CYAN}{EXPORT_DIR}/{C.RESET}
    <view>_<YYYYMMDD_HHMM>.csv - never overwrites an earlier pull"""),
        ("EXIT", f"""    {C.GREEN}0{C.RESET}  saved
    {C.YELLOW}2{C.RESET}  a bad argument
    {C.RED}1{C.RESET}  nothing saved: no token, a view or token problem, an empty view, or a
       pull of this view already saved this minute"""),
        ("NEXT STEP", f"""    Creating records:  {C.GREEN}${C.RESET} python3 data_import_export/aspace_csv_export.py --fill-parents FILE --env ENV
    Updating records:  {C.GREEN}${C.RESET} python3 data_import_export/aspace_csv_import.py --update-only -n -f FILE --env ENV
    Replace ENV with production or sandbox - the ArchivesSpace to use."""),
    ])


# ==============================
# AIRTABLE API
# ==============================

class PullError(Exception):
    """A problem the operator can act on; the message says what."""


def airtable_request(url, token):
    """One Airtable call, returning the parsed JSON.

    Every failure becomes a PullError naming the likely cause. A 429 (rate
    limit) waits and retries; nothing else is retried, since the pull is
    cheap to run again.
    """
    problem = creds_loader.token_problem(token)  # the token actually used
    if problem:  # refused before any request: nothing is sent
        raise PullError(creds_loader.token_refusal(*READ_TOKEN, problem))
    headers = {"Authorization": f"Bearer {token}"}
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        # An exception's own text can quote the Authorization header, so
        # only its kind is shown, and none is chained ("from None").
        try:
            resp = requests.get(url, headers=headers, timeout=TIMEOUT, allow_redirects=False)
        except requests.Timeout:
            raise PullError(f"Airtable did not respond within {TIMEOUT}s - check the network "
                            f"or VPN") from None
        except requests.ConnectionError:
            raise PullError("could not reach api.airtable.com - check the network or VPN") from None
        except requests.RequestException as e:
            raise PullError(f"request to Airtable failed ({type(e).__name__}) - check the "
                            f"network or VPN, then the read token") from None
        except ValueError as e:  # refused inside the HTTP library while sending
            raise PullError(f"request to Airtable failed ({type(e).__name__}) - check the "
                            f"read token") from None

        # A redirect is never followed - it would leave api.airtable.com
        # with the token - and its Location is never shown.
        if 300 <= resp.status_code < 400:
            raise PullError(f"Airtable answered with a redirect (HTTP {resp.status_code}), "
                            f"which is not followed - nothing was read; check the network "
                            f"or VPN")
        if resp.status_code == 429 and attempt < RATE_LIMIT_RETRIES:
            print_status("warning", f"Airtable rate limit - waiting {RATE_LIMIT_WAIT}s")
            try:
                sys.stdout.flush()    # the warning shows before the wait, not after it
            except (OSError, ValueError):
                pass                  # a failed output is left to the caller, as before
            time.sleep(RATE_LIMIT_WAIT)
            continue
        if resp.status_code == 401:
            raise PullError("Airtable refused the token (401) - check airtable_pat_read_only in creds.py")
        if resp.status_code in (403, 404):
            raise PullError(f"Airtable denied access (HTTP {resp.status_code}) - the token needs "
                            f"the scopes data.records:read and schema.bases:read and access "
                            f"to base {BASE_ID}; also check BASE_ID/TABLE_ID in this script")
        if resp.status_code >= 400:
            raise PullError(f"Airtable returned HTTP {resp.status_code}: "
                            f"{_error_explanation(resp)}")
        try:
            return resp.json()
        except ValueError:
            raise PullError("Airtable sent a response that is not JSON")
    raise PullError(f"Airtable rate limit - still refused after {RATE_LIMIT_RETRIES} retries")


# Airtable error types this tool explains, each with a fixed explanation.
# Only these strings are ever shown: Airtable's own message, an unrecognized
# type or a non-JSON body can echo back what was sent, token included.
AIRTABLE_ERRORS = {
    "AUTHENTICATION_REQUIRED": "the token was not accepted",
    "INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND": "the token lacks permission, or the "
                                              "base, table or view was not found",
    "INVALID_PERMISSIONS": "the token lacks permission for this",
    "NOT_FOUND": "the base, table or record was not found",
    "ROW_DOES_NOT_EXIST": "a record is no longer in the table",
    "VIEW_NAME_NOT_FOUND": "the view was not found",
    "UNKNOWN_FIELD_NAME": "a field name is not in the table",
    "INVALID_VALUE_FOR_COLUMN": "a value does not fit its field",
    "INVALID_MULTIPLE_CHOICE_OPTIONS": "a value is not one of the field's options",
    "INVALID_REQUEST_UNKNOWN": "Airtable could not process the request",
    "REQUEST_TOO_LARGE": "the request was too large",
}


def _error_explanation(resp):
    """The fixed explanation for an Airtable error type listed above, else
    "details not shown". Never raises."""
    try:
        err = resp.json().get("error")
        code = err.get("type") if isinstance(err, dict) else err
        explanation = AIRTABLE_ERRORS.get(code) if isinstance(code, str) else None
    except Exception:
        explanation = None
    return explanation or "details not shown"


# Airtable view types a refusal may name (not claimed complete): anything
# else in a schema reply's view type is described, never quoted - it is
# text from the reply, not a fixed description.
VIEW_TYPES = frozenset({"grid", "form", "calendar", "gallery", "kanban", "timeline", "block"})


def known_view_type(value):
    """The view type if it is one listed above, else None - checked as text
    first, so an odd value (a list, an object) is never looked up."""
    return value if isinstance(value, str) and value in VIEW_TYPES else None


def fetch_view_columns(token, view_name):
    """Resolve the view by exact name (or view ID) and return
    (view, [(field_id, field_name, field_type), ...]) in the view's column order."""
    url = f"{API_URL}/meta/bases/{BASE_ID}/tables?include[]=visibleFieldIds"
    schema = airtable_request(url, token)
    table = next((t for t in schema.get("tables", []) if t.get("id") == TABLE_ID), None)
    if table is None:
        raise PullError(f"table {TABLE_ID} is not in base {BASE_ID} - check TABLE_ID in this script")

    views = table.get("views", [])
    view = next((v for v in views if v.get("name") == view_name or v.get("id") == view_name), None)
    if view is None:
        names = "\n".join(f"      {v.get('name')}" + (
            "" if v.get("type") == "grid"
            else f"  ({known_view_type(v.get('type')) or 'unrecognized type'} - not pullable)")
            for v in views)
        raise PullError(f"no view named '{view_name}' in {table.get('name')} "
                        f"(names must match exactly). Views:\n{names}")
    if view.get("type") != "grid":
        kind = known_view_type(view.get("type"))
        raise PullError(f"view '{view_name}' is "
                        + (f"a {kind} view" if kind else "a view of an unrecognized type (not shown)")
                        + " - only grid views can be pulled (Airtable reports columns for grid "
                          "views only)")

    visible = view.get("visibleFieldIds")
    if not isinstance(visible, list) or not visible:
        raise PullError(f"Airtable did not report the columns of view '{view_name}'")
    # The primary field is always shown in a grid view; make sure it leads.
    primary = table.get("primaryFieldId")
    if primary and primary not in visible:
        visible = [primary] + list(visible)

    fields = {f.get("id"): f for f in table.get("fields", [])}
    # an ID that is not text is never looked up, only counted
    missing = [fid for fid in visible if not isinstance(fid, str) or fid not in fields]
    if missing:
        raise PullError(f"view lists {len(missing)} field(s) the table schema does not "
                        f"(field IDs not shown)")
    # The hold columns travel with every pull, even when the view hides
    # them: whether an item is held must never depend on the view's layout.
    by_name = {f.get("name"): fid for fid, f in fields.items()}
    misspelled = col.hold_name_problem(list(by_name))
    if misspelled:
        raise PullError(misspelled + " - nothing written")
    for name in (col.HOLD, col.ISSUE):
        fid = by_name.get(name)
        if fid and fid not in visible:
            visible = list(visible) + [fid]
    return view, [(fid, fields[fid].get("name"), fields[fid].get("type")) for fid in visible]


def fetch_records(token, view_id, field_ids):
    """Every record in the view, in view order, cells as display text.

    GET with everything in the query string - the form Airtable documents
    for timeZone/userLocale (its POST variant rejected them live). A view's
    field IDs stay far below Airtable's 16k URL limit.
    """
    params = [("view", view_id), ("cellFormat", "string"),
              ("timeZone", TIME_ZONE), ("userLocale", USER_LOCALE),
              ("returnFieldsByFieldId", "true"), ("pageSize", "100")]
    params += [("fields[]", fid) for fid in field_ids]
    base_url = f"{API_URL}/{BASE_ID}/{TABLE_ID}"
    records = []
    offset = None
    while True:
        query = params + ([("offset", offset)] if offset else [])
        page = airtable_request(f"{base_url}?{urlencode(query)}", token)
        # A page without a records list is malformed, not the last page -
        # accepting it would write the earlier pages as if they were all.
        if not isinstance(page, dict) or not isinstance(page.get("records"), list):
            raise PullError(f"Airtable sent a malformed page after {len(records)} record(s) "
                            f"- nothing written; run the pull again")
        records.extend(page["records"])
        offset = page.get("offset")
        if not offset:
            return records
        time.sleep(PAGE_PAUSE)


# Field types whose string form comes back CSV-quoted when a value holds a
# comma, quote or newline ('"Show #12, Color Stills"'), where Airtable's own
# Download CSV shows the bare text. Only types seen doing it live are listed.
CSV_QUOTED_TYPES = {"multipleLookupValues"}


def cell_text(value, field_type=None):
    """cellFormat=string sends text; anything else is flattened the way
    Airtable's CSV does (lists comma-joined, empty as blank). A lookup value
    that parses as exactly ONE CSV field is unquoted to match the Download
    CSV; anything else (several items, stray quotes) is kept as sent."""
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(cell_text(v) for v in value)
    text = str(value)
    if field_type in CSV_QUOTED_TYPES and text.startswith('"'):
        try:
            rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
        except csv.Error:
            return text
        if len(rows) == 1 and len(rows[0]) == 1:
            return rows[0][0]
    return text

# ==============================
# OUTPUT
# ==============================

def output_path(view_name, now):
    """__airtable_exports__/<view>_<YYYYMMDD_HHMM>.csv, view name made
    filename-safe (spaces and slashes become underscores)."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", view_name).strip("_.") or "view"
    return EXPORT_DIR / f"{safe}_{now.strftime('%Y%m%d_%H%M')}.csv"


def write_csv(path, columns, records, provenance):
    """Provenance line, header, rows - written to a temporary file only this
    run owns and moved into place (col.save_via_temp), so an interrupted
    pull never leaves a half file."""
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(f):
        f.write(f"# {provenance}\n")
        writer = csv.writer(f)
        writer.writerow([name for _, name, _ in columns])
        for rec in records:
            fields = rec.get("fields", {})
            writer.writerow([cell_text(fields.get(fid), ftype) for fid, _, ftype in columns])
    col.save_via_temp(path, write, newline="")

# ==============================
# MAIN EXECUTION
# ==============================

def _script(name):
    """A sibling script's path as the operator would type it from here."""
    return typed_path(Path(__file__).resolve().parent / name)


def build_parser():
    """The command-line parser (module-level so tests can check it against -h)."""
    parser = styled_parser(["VIEW [--no-color]"], get_colored_help, [ARGUMENTS, OPTIONS],
                           hide_values=True)   # an argument error never repeats what was typed
    parser.add_argument('view')
    parser.add_argument('--no-color', action='store_true')
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    if args.no_color:
        Colors.disable()

    print_run_header(TITLE, target=f"a new CSV in {EXPORT_DIR}",
                     input=f"Airtable view '{args.view}' ({BASE_ID} / {TABLE_ID})",
                     mode="read Airtable, save a local file")

    if not AIRTABLE_PAT_READ_ONLY:
        print_status("error", creds_loader.problem()
                     or "No Airtable token - add airtable_pat_read_only = \"pat...\" to creds.py "
                        "(or export AIRTABLE_PAT_READ_ONLY)")
        sys.exit(1)
    problem = creds_loader.token_problem(AIRTABLE_PAT_READ_ONLY)
    if problem:
        print_status("error", creds_loader.token_refusal(*READ_TOKEN, problem))
        sys.exit(1)

    now = datetime.now()
    out_path = output_path(args.view, now)
    if out_path.exists():
        print_status("error", f"{out_path.name} already exists (a pull of this view this "
                              f"minute) - wait a minute and run again")
        sys.exit(1)

    try:
        print_status("info", "Reading the view's columns...")
        view, columns = fetch_view_columns(AIRTABLE_PAT_READ_ONLY, args.view)
        print_status("info", f"Reading records ({len(columns)} columns)...")
        records = fetch_records(AIRTABLE_PAT_READ_ONLY, view["id"], [fid for fid, _, _ in columns])
    except PullError as e:
        print_status("error", str(e))
        sys.exit(1)

    if not records:
        print_status("warning", f"View '{args.view}' has no records (check its filters) - "
                                f"no file written")
        sys.exit(1)

    provenance = f"{RUN_COMMAND} | airtable view: {args.view} | {now.strftime('%Y-%m-%d %H:%M')}"
    write_csv(out_path, columns, records, provenance)

    names = {fid: name for fid, name, _ in columns}
    hold_fid = next((fid for fid, name in names.items() if name == col.HOLD), None)
    issue_fid = next((fid for fid, name in names.items() if name == col.ISSUE), None)
    held = sum(1 for r in records
               if hold_fid and cell_text(r.get("fields", {}).get(hold_fid)).strip())
    issues = sum(1 for r in records
                 if issue_fid and cell_text(r.get("fields", {}).get(issue_fid)).strip()
                 and not (hold_fid and cell_text(r.get("fields", {}).get(hold_fid)).strip()))
    print_result([("Rows", len(records), "ok", True),
                  ("Columns", len(columns), "neutral", True),
                  ("On hold", held, "attention"),
                  ("Open issue (not held)", issues, "attention")])
    shown = set(names.values())
    # Sub-Series is read by --create-records only (T-162), never by updates
    missing = ([c for c in col.REQUIRED_COLUMNS if c not in shown]
               + ([] if col.SUB_SERIES in shown else [col.SUB_SERIES]))
    if col.CATALOG not in shown:
        print()
        print_status("warning", f"The view has no {col.CATALOG} column - every import "
                                f"needs it; show it in the view and pull again")
    elif missing:
        print()
        print_status("warning", f"The view is missing import column(s): {', '.join(missing)} - "
                                f"fine for --update-only (it changes only the columns present); "
                                f"--create-records needs all of them")
    print_saved([("pulled CSV", out_path)])
    print_next_step(next_step_lines(typed_path(out_path)))


def next_step_lines(pulled):
    """The two commands that take the pulled CSV further. A pull has no
    ArchivesSpace target, so both say --env ENV and the last line says to
    replace it - never a guessed environment. Started by jpc-pull: as jpc-
    commands. Otherwise, or when the path cannot go to the launcher as it
    is (a value starting with "-"), the direct commands."""
    if started_by("jpc-pull") and not pulled.startswith("-"):
        create = ["jpc-fill", "--file", pulled, "--env", "ENV"]
        update = ["jpc-update", "--file", pulled, "--env", "ENV", "--dry-run"]
    else:
        create = ["python3", _script("aspace_csv_export.py"), "--fill-parents", pulled,
                  "--env", "ENV"]
        update = ["python3", _script("aspace_csv_import.py"), "--update-only", "-n", "-f",
                  pulled, "--env", "ENV"]
    return ["Creating records:  " + shlex.join(create),
            "Updating records:  " + shlex.join(update),
            "Replace ENV with production or sandbox - the ArchivesSpace to use."]


if __name__ == "__main__":
    main()

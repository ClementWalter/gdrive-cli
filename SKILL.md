---
name: gdrive-cli
description: >
  Google Drive gateway. Use when the user wants to read Google Docs, find/search
  files in Google Drive, read spreadsheets, read PDFs, extract data, or
  fill/compute Google Sheets formulas, read Google Chat spaces and the chat of
  a Google Meet call, or read and manage Google Calendar (agenda, event details,
  free slots, create / move / delete events, accept or decline invitations), or
  save photos the user picks in Google Photos.
  Triggers: "read google doc", "find spreadsheet", "search drive", "fill sheet
  from PDF", "compute sheet", "extract PDF to sheets", "gdrive", "read sheet",
  "update sheet", "google docs", "google drive", "meet chat", "what was said in
  the meeting chat", "google chat", "my calendar", "what's on my agenda",
  "when am I free", "find a slot with", "book a meeting", "schedule a call",
  "move this meeting", "cancel the meeting", "accept the invite",
  "google photos", "get photos from my google photos".
allowed-tools:
  - Bash
  - Read
  - Write
  - Grep
  - Glob
---

# Google Drive Gateway

Read Google Docs, search Drive, extract PDFs, read/write Google Sheets, read
Google Chat (including Google Meet chats), and read and write Google Calendar. Supports multiple Google
accounts.

**This CLI is the only Drive access path.** Do not use a Google Drive MCP
connector, a copied `drive_search.py`, or a bare `python3` that imports `google`
/ `googleapiclient` against the token. Search (including raw Drive v3 `q=`,
`fullText`, `modifiedTime`, shared drives), metadata, comments, reads,
downloads, renames, and Sheets all go through this CLI.

## How to invoke

Invoke it as **`gdrive`**. `uv run claudine/scripts/link_clis.py` links this
repo's `bin/gdrive` into `~/.local/bin`, so it always runs the current checkout:
a `git pull`, or even an uncommitted edit, takes effect immediately. If `gdrive`
is not on `$PATH`, run `<skill-dir>/bin/gdrive` (PEP 723: `uv` resolves the
pinned dependencies on first run).

```bash
gdrive --account foo --non-interactive auth status
```

## Authentication

Uses OAuth2 with a desktop app flow. Supports multiple Google accounts.

```bash
# First-time setup: opens browser for Google OAuth consent.
# Bare login always writes the `default` slot (not auth set-default).
gdrive auth login

# Login with a named account (pre-selects Google account in browser)
gdrive auth login --account foo --login-hint foo@example.com

# List all authenticated accounts
gdrive auth list

# Google identity for the current (or --account) token
gdrive whoami
gdrive --account foo whoami --json

# Check auth status (default or specific account)
gdrive auth status
gdrive --account foo auth status

# Set default account
gdrive auth set-default foo

# Remove credentials for an account
gdrive --account foo auth logout
```

Without a terminal (Claude Desktop extension, every name is a tool):

```bash
gdrive google-setup                 # Cloud Console steps for Claude in Chrome, from the current state
gdrive connect                      # opens Google's sign-in page, returns at once; check with whoami
gdrive connect --account <name> --login-hint me@company.com --wait 120
gdrive accounts --json              # connected accounts and the default
gdrive set-default <name>
gdrive disconnect --account <name> --yes
```

`connect` takes the OAuth client from `--client-file`, then `GOOGLE_CLIENT_ID` /
`GOOGLE_CLIENT_SECRET` or `GOOGLE_CLIENT_FILE` (extension settings), then the
stored client, then email-cli's, then the newest `~/Downloads/client_secret_*.json`,
and stores it as `~/.config/gdrive-cli/client_secret.json` (chmod 600), where
email-cli finds it too. One Google Cloud project and one Desktop app client
serve both CLIs.

Credentials live in `~/.config/gdrive-cli/accounts/<name>/token.json`. The
first run copies any existing `~/.config/gdrive/` accounts into that directory.

### Multi-Account Usage

Account names differ per machine and are not the identity they hold: `work` or
a company name may not exist, and `default` is often a personal account. Choose
the account in two separate steps, never in one shell command:

1. Run `gdrive accounts --json` on its own and read the result. Run
   `gdrive --account <name> whoami` on a candidate when its name does not say
   which Google identity it holds.
2. Only then run the real command with `--account` set to a name from that
   list: the account of the organization that owns the file. A work doc, a
   URL shared in a work channel, or a task run from a work repo needs the work
   account, not `default`.

`File not found`, `403 PERMISSION_DENIED` or `is not connected` on one account
means the wrong account, not a missing file: retry once on the other listed
account before concluding anything.

The flag goes on the top-level command (before the subcommand):

```bash
gdrive --account foo docs read --url "https://..."
gdrive --account foo drive search "budget"
gdrive --account bar sheets read --spreadsheet-id ID --range 'A1:D10'
```

Use a named account per Google identity. Tokens are not interchangeable
across Cloud projects or consent screens. Accounts are not interchangeable
either: a work account sees work files, while a personal account is a separate
project that cannot touch them. Pick the account that owns the files, not the
default.

An OAuth app left in "Testing" status gets refresh tokens Google expires after
7 days; `google-setup` has the user publish it to "In production" to avoid that. `auth status` reporting `token expired (will auto-refresh)` is
fine; `token invalid` or not authenticated means re-login in a real terminal:

```bash
gdrive auth login --account <name> --login-hint <email>
```

### Required OAuth Scopes

- `https://www.googleapis.com/auth/drive`
- `https://www.googleapis.com/auth/spreadsheets`
- `https://www.googleapis.com/auth/chat.spaces.readonly`
- `https://www.googleapis.com/auth/chat.messages.readonly`
- `https://www.googleapis.com/auth/chat.messages.create`
- `https://www.googleapis.com/auth/calendar`
- `https://www.googleapis.com/auth/photospicker.mediaitems.readonly` (`connect --photos`
  only, in a separate `photos_token.json`)

A token connected before the Chat or Calendar scopes existed keeps working for
Drive and Sheets; `chat` and `calendar` commands (and `chat send --yes` on a
token without the create scope) then fail naming
`gdrive --account <name> connect`, which re-consents with every scope.

### Setting Up Google Cloud Credentials

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create or select a project
3. Enable **Google Drive API**, **Google Sheets API**, **Google Chat API**,
   **Google Calendar API** and, for `photos`, **Google Photos Picker API**
4. Create **OAuth 2.0 Client ID** (Desktop application)
5. Download the JSON and save it under the per-user config dir — **never inside
   the skill directory, which is a git repo**:
   - default account: `~/.config/gdrive-cli/accounts/default/client_secret.json`
   - named account `<name>`:
     `~/.config/gdrive-cli/accounts/<name>/client_secret.json`

   The resolver also accepts `~/.config/gdrive-cli/client_secret.json` (shared)
   or `~/.config/gdrive-cli/client_secret_<name>.json`. Keeping secrets in
   `~/.config/gdrive-cli/` guarantees they can never be committed.

## Output conventions

- Default output is human-readable text (rich tables for lists); diagnostics and
  errors go to stderr.
- `--json` on `whoami`, `auth status|sync`, `drive search|ls|get|comments|rename`
  and `sheets read` emits JSON on stdout only. `search` / `ls` emit
  `{q, n, files}` and are empty-safe (`n: 0`); `sheets read --json` is a list of
  rows (`[]` on an empty range).
- `--limit 0` on `drive search` pages until empty.
- `calendar` commands follow the agent standard: default output is one line per
  event (`when  title (my answer)<TAB>event id[<TAB>calendar id]`), `--json` is
  normalized (stable keys, times with the calendar's UTC offset), `--raw` is the
  API document, `--pretty` a rich table for a human.
- Big reads (long docs, folder dumps) go to a file and are read from there:
  `gdrive docs read --doc-id ID --format markdown > doc.md`.
- `--debug` turns on DEBUG logging (stderr).

## Commands

### Docs Operations

```bash
# Read a Google Doc by URL (most common)
gdrive docs read --url "https://docs.google.com/document/d/ID/edit"

# Read by ID with specific format
gdrive docs read --doc-id ID --format text
gdrive docs read --doc-id ID --format markdown
gdrive docs read --doc-id ID --format html

# Large docs (meeting transcripts, specs): markdown, redirected to a file, then
# read the file rather than paging the whole body through the terminal.
gdrive docs read --url "https://docs.google.com/document/d/ID/edit" --format markdown > doc_ID.md
```

### Drive Operations

```bash
# Name search (case-insensitive). Shared drives included by default.
gdrive drive search budget
gdrive drive search "tax 2024" --type spreadsheet
gdrive drive search invoices --type pdf

# Raw Drive v3 q=
gdrive drive search --q "(name contains 'foo' or name contains 'bar') and modifiedTime > '2026-01-01T00:00:00Z' and trashed = false" --json --limit 0

# fullText + modifiedTime + type flags
gdrive drive search --full-text foo --type doc --modified-after 2026-01-01T00:00:00Z --json --limit 0
gdrive drive search --full-text bar --type doc --modified-after 2026-01-01T00:00:00Z --json --limit 0

# Metadata / ACL / comments (ID or URL)
gdrive drive get 1AbC... --json
gdrive drive get "https://docs.google.com/document/d/1AbC.../edit" --permissions --json
gdrive drive comments 1AbC... --json

# List files in a folder
gdrive drive ls --folder-id <FOLDER_ID>
gdrive drive ls --folder-id <FOLDER_ID> --mime-type application/pdf --json

# Download a file (binary) to local path
gdrive drive download --file-id <FILE_ID> --output /tmp/file.pdf

# Rename in place (same file ID / share URL)
gdrive drive rename <FILE_ID> "New title" --json

# Extract text from a PDF on Drive (downloads + extracts)
gdrive drive extract-pdf --file-id <FILE_ID>

# Extract text from all PDFs in a folder
gdrive drive extract-pdfs --folder-id <FOLDER_ID>
```

### Sheets Operations

```bash
# Read a range from a spreadsheet (--json: list of rows, [] on an empty range)
gdrive sheets read --spreadsheet-id <ID> --range 'Sheet1!A1:D10'
gdrive sheets read --spreadsheet-id <ID> --range 'Sheet1!A1:D10' --json

# Write values to a range
gdrive sheets write --spreadsheet-id <ID> --range 'Sheet1!A1' \
  --values '[["Name","Amount"],["Alice",100]]'

# Write a formula to a cell
gdrive sheets write-formula --spreadsheet-id <ID> --range 'Sheet1!B2' \
  --formula '=SUM(C2:C10)'

# Batch update multiple ranges
gdrive sheets batch-write --spreadsheet-id <ID> \
  --data '[{"range":"Sheet1!A1","values":[["hello"]]},{"range":"Sheet1!B1","values":[[42]]}]'

# Get spreadsheet metadata (sheet names, grid properties)
gdrive sheets info --spreadsheet-id <ID>

# Formatting: wrapping, vertical alignment, row heights
gdrive sheets format --spreadsheet-id <ID> --range 'Sheet1!G2:G50' --wrap --valign TOP
gdrive sheets format --spreadsheet-id <ID> --range 'Sheet1!A2:G50' --row-height 21
gdrive sheets format --spreadsheet-id <ID> --range 'Sheet1!A7:G7' --row-height 71
```

### Pipeline: PDF -> Sheets

```bash
# Extract data from a PDF and display as structured table
gdrive pipeline pdf-to-table --file-id <PDF_FILE_ID>

# Extract data from all PDFs in a folder, show summary
gdrive pipeline folder-summary --folder-id <FOLDER_ID>
```

### Chat Operations

Google Meet keeps the in-call chat of a calendar meeting in a Chat space named
`<meeting title> - <date>` (e.g. `Team Weekly - Nov 18`, `Sprint Demo - 20 Nov`).
The Gemini recap is posted there too, with the notes and recording as Drive
attachments (`driveFileId`, readable with `docs read --doc-id`).

```bash
# Spaces, most recently active first; --meet keeps Meet chats only
gdrive --account foo chat spaces --meet --limit 20
gdrive --account foo chat spaces --query weekly --since 2026-11-01 --json

# Messages, oldest first. SPACE: spaces/ID, a chat.google.com URL, or part of the name
gdrive --account foo chat read 'Planning Review - Nov 24'
gdrive --account foo chat read 'Weekly Sync' --latest --json
gdrive --account foo chat read spaces/AAAAbCdEfGh --since 2026-11-24T10:00:00Z --limit 50

# Post as you (dry run unless --yes); in a Meet chat it shows in the call's chat panel
gdrive --account foo chat send 'Weekly Sync' 'Slides: https://...' --latest
gdrive --account foo chat send spaces/AAAAbCdEfGh --file msg.md --yes --json
```

### Google Photos Operations

Google lets no app list or search a library (since March 2025): the user picks
the photos in Google Photos, where search by name, place or face works, and the
CLI saves those. The link also opens on the user's phone, signed in to the same
Google account.

```bash
gdrive --account foo connect --photos --wait 120       # once: a sign-in of its own, Drive's token is untouched
gdrive --account foo photos pick -o ~/Pictures/trip    # opens the picker, waits, saves the originals
gdrive --account foo photos pick --json                # just the link and the session id, at once
gdrive --account foo photos download SESSION_ID -o out --wait 300 --json
gdrive --account foo photos pick -o out --max 30 --size 2048   # JPEG, longest side 2048 px
```

Files are named `<original name>_<8 hex digits of the item>`, so a second run
keeps what is there. Photos keep their EXIF without the place; videos come as
Google's high-quality transcode.

### Calendar Operations

Times accept `now`, `+2d` / `-3h` / `+30m` / `+1w`, `today`, `tomorrow`, a
weekday (its next occurrence, today included), `YYYY-MM-DD`, any of those
followed by `HH:MM`, or RFC 3339. Naive times are read in the calendar's zone
(`--tz` overrides). A relative `--to` / `--end` counts from `--from` / `--start`.
`-c/--calendar` takes an id, `primary`, part of a calendar's name, or a
colleague's email. Every write is a dry run printing the request unless `--yes`;
`--no-notify` skips the guests' emails.

```bash
# Read
gdrive --account foo calendar calendars                       # ids, access, zone
gdrive --account foo calendar events                          # today + 7 days, primary
gdrive --account foo calendar events --from monday --to +5d --all --hide-declined
gdrive --account foo calendar events -c 'Team' -q standup --json
gdrive --account foo calendar events -c someone@example.com --from tomorrow --to +1d
gdrive --account foo calendar event EVENT_ID OTHER_ID          # attendees, Meet, description
gdrive --account foo calendar event 'https://www.google.com/calendar/event?eid=...'
gdrive --account foo calendar free --who a@example.com --who b@example.com --duration 45m --from tomorrow --to +3d
gdrive --account foo calendar free --busy --who a@example.com  # raw busy intervals

# Write (dry run unless --yes)
gdrive --account foo calendar create --title Sync --start 'tomorrow 14:00' --duration 30m \
  --attendee a@example.com --meet --description-file agenda.md --yes
gdrive --account foo calendar create --title Off --start 2026-12-24 --end 2026-12-26 --all-day --yes
gdrive --account foo calendar create --title Weekly --start 'monday 09:30' --duration 15m \
  --repeat 'RRULE:FREQ=WEEKLY;COUNT=10' --yes
gdrive --account foo calendar update EVENT_ID --start 'thursday 16:00' --yes   # keeps its length
gdrive --account foo calendar update EVENT_ID --add-attendee c@example.com --remove-attendee d@example.com --yes
gdrive --account foo calendar delete EVENT_ID OTHER_ID --yes
gdrive --account foo calendar respond EVENT_ID OTHER_ID accept --yes          # accept|decline|tentative
```

## Recipes

```bash
# "Find the doc about X edited since Monday" (verify each hit's modifiedTime)
gdrive --account foo drive search --full-text X --type doc --modified-after 2026-10-26 --json --limit 0

# "Read this Google Doc" (URL as given by the user)
gdrive --account foo docs read --url "https://docs.google.com/document/d/ID/edit" --format markdown > doc.md

# "Who owns this file / is it shared with me?"
gdrive --account foo drive get ID --permissions --json

# "What are the formulas in this sheet?"
gdrive --account foo sheets read --spreadsheet-id ID --range 'Sheet1!A1:H50' --formulas --json

# "Put the PDFs of this folder into a table"
gdrive --account foo pipeline folder-summary --folder-id FOLDER_ID

# "What was said in the chat of today's <meeting>?"
gdrive --account foo chat read '<meeting title>' --latest

# "What's on my agenda this week?"
gdrive --account foo calendar events --from monday --to +5d --all --hide-declined

# "Find 30 min with A and B this week and book it"
gdrive --account foo calendar free --who a@example.com --who b@example.com --duration 30m --json
gdrive --account foo calendar create --title '...' --start '<slot start>' --duration 30m \
  --attendee a@example.com --attendee b@example.com --meet          # dry run, then --yes

# "Which invitations haven't I answered?"
gdrive --account foo calendar events --to +14d --json | jq -r '.events[] | select(.myResponse == "needsAction") | .id'
```

## Gotchas

- **`modifiedTime >` in a query is not authoritative.** Check each hit's own
  `modifiedTime`. The search index can lag hours behind an edit, so a doc can be
  missed by one search and only surface in a later one; an empty result for a
  window does not prove nothing changed in it.
- **Search is permission-bounded.** A doc not shared with the account is
  invisible to every query (name, `fullText`, metadata) but readable by id when a
  link is known. `drive get <id> --json --permissions` shows the owner and
  `sharedWithMeTime`, which tells you whether a search could ever have found it.
- **Gemini meeting notes.** The auto `### Summary` compresses lossily and can
  invert a status; verify load-bearing facts against `### Details` and the
  `## Transcript` timestamps. Default-titled notes (`Meeting … - Notes by
  Gemini`) can be renamed in place with
  `drive rename <id> "<subject> - <original date/time> - Notes by Gemini"`
  (same file id and links). Keep the original date and the suffix so
  title-pattern searches still match.
- **Patching `gdrive_cli.py`.** Do not apply multi-hunk string replaces to the
  file (truncation risk). Restore it from git and patch one anchored replace at a
  time, asserting each anchor occurs exactly once.
- **Only `gdrive auth login` and `gdrive connect` open a browser.** A lapsed
  token on any other command fails naming `connect` (Claude) and the terminal
  command. `--modified-after` accepts a date, a `YYYY-MM-DD HH:MM:SS`, or a
  full `…Z` ISO timestamp.
- **Sheets row heights.** A `\n` inside a written value only shows up if the cell wraps, so pair
  multi-line writes with `--wrap`. **`--autofit-rows` does not grow rows** —
  Sheets' `autoResizeDimensions` leaves them at the default height and the content
  stays clipped; use an explicit `--row-height` (roughly 21px per line) instead.
  Heights persist, so reset a block to its baseline before growing individual
  rows, or a row that loses content stays tall. `format` prints the resulting
  pixel heights, so the outcome is verified rather than assumed.

- **Calendar: patching attendees replaces the whole list.** `update
  --add-attendee/--remove-attendee` and `respond` read the event first and send
  the full list back, so other guests' answers are kept; do not hand-build an
  `attendees` body.
- **Calendar: recurring events.** `events` expands series into instances
  (`singleEvents`), each with its own id and a `recurringEventId`. Updating or
  deleting an instance id touches that occurrence only; pass the
  `recurringEventId` to change the whole series.
- **Calendar: `free` fails on an unreadable `--who`.** Google's free/busy answers
  `notFound` for people outside the organization who have not shared their
  calendar; their time would otherwise look free, so the command errors and
  names them.
- **Calendar: all-day `--end` is the last day, inclusive.** The API's end date is
  exclusive; the CLI adds the day.

- **Meet chat detection is by name.** The Chat API has no meeting marker, so
  `--meet` matches the ` - <date>` suffix Meet gives the space. A recurring
  meeting has one space per occurrence: pick one with the date in the name,
  `--latest`, or the space ID.

## Key Details

- **Auth**: OAuth2 desktop flow with per-account refresh token persistence
- **Config dir**: `~/.config/gdrive-cli/`
- **Multi-account**: Each account stored in `~/.config/gdrive-cli/accounts/<name>/`
- **Migration**: Auto-copies `~/.config/gdrive/` (and the older
  `~/.config/gdrive-sheets-compute/` single-token layout) on first run if the
  new dir has no accounts yet
- **PDF extraction**: Uses `pymupdf` for text extraction
- **Sheets formulas**: Use `write-formula` for single formulas, or include
  formula strings in `write`/`batch-write` values (prefix with `=`)
- **Rate limits**: Google API quotas apply; batch operations preferred over many
  single calls

## Programmatic Access via gspread (Python)

This is **not** a Drive file gateway. It is a sheets compute pipeline
(service-account `gspread`) for creating/populating spreadsheets. Drive file
search, reads, and renames stay on the CLI above.

When writing Python scripts that create/populate Google Sheets (e.g. with
`uv run`), use the `gspread` library with a service account key:

### Auth

```python
import gspread
from pathlib import Path

# Service account key — never inside this repo
gc = gspread.service_account(
    filename=Path.home() / ".config/gdrive-cli/service_account.json"
)
```

- Sheets created by the SA are private — always call
  `spreadsheet.share("", perm_type="anyone", role="writer")` to make them
  accessible.

### CRITICAL: Formulas, Not Hardcoded Values

**NEVER write pre-computed aggregated values to Google Sheets.** The entire
point of a Google Sheet (vs CSV/plot) is that the user wants to do further
computation and trace any number back to raw data.

Architecture for data pipelines:

1. **Raw data sheet**: write values only (the source of truth)
2. **Helper formula columns** in raw data: e.g. `=LEFT(A2,10)` for date
   extraction
3. **Aggregation sheets**: ALL formulas, zero hardcoded values
   - Column A: `=SORT(UNIQUE('Raw Data'!G2:G))` to extract unique periods
   - Other columns: `=SUMIFS(...)` / `=COUNTIFS(...)` referencing raw data
   - Cumulative: running sum `=G2+F3`
   - Guard blanks: `=IFERROR(IF(A2="","", <formula>), "")`
4. **Charts**: reference the formula-driven ranges

```python
# Write formulas with value_input_option="USER_ENTERED" so Sheets evaluates them
ws.update(
    values=[headers, *rows_with_formulas],
    range_name="A1",
    value_input_option="USER_ENTERED",
)
```

### CRITICAL: Cell Formatting (Currency, Dates, etc.)

**ALWAYS set proper number formats via batchUpdate.** Cells containing monetary
values must be formatted as currency. Dates as dates. Counts as integers.

Common format patterns:

- **Currency (USD)**: `{"type": "CURRENCY", "pattern": "$#,##0.00"}`
- **Currency (EUR)**: `{"type": "CURRENCY", "pattern": "\u20ac#,##0.00"}`
- **Integer**: `{"type": "NUMBER", "pattern": "#,##0"}`
- **Percentage**: `{"type": "PERCENT", "pattern": "0.00%"}`
- **Date**: `{"type": "DATE", "pattern": "yyyy-mm-dd"}`

### Pitfalls

- **Grid size**: Chart `anchorCell` must be within the grid. Always allocate
  extra rows/cols.
- **Sharing**: Service account sheets are private by default. Always share after
  creation.
- **value_input_option**: Must be `"USER_ENTERED"` for formulas to be evaluated.
- **Array formula spill**: `SORT(UNIQUE(...))` spills into rows below. Leave
  those cells empty.

# BetterTIA Editor — reference

A local viewer and editor for LAD and FBD networks (view, edit, export check, TIA steps), built on the Reader
export (`.s7dcl` + `.s7res`). Nothing to install: Python 3 standard library, vanilla JS + SVG, headless Chrome
for screenshots.

## Run
```
python server.py --port 8765 --export-root "C:\TIA\export" --data "data\editor"
```
- `--export-root` = the **default** export root, a folder laid out as
  `<project>\<timestamp YYYYMMDD-HHMMSS>\<PLC>\Blocks\…\<block>.s7dcl`. A block is looked up by file name in the
  **newest** export that contains it (partial exports are fine). Projects found here are added to the project
  registry at start; other projects can have their own export root (see [Home, projects and TIA](#home-projects-and-tia)).
- `--data` (required) = folder with the change data, `<data>\<project>\state.json` (see [Changes and states](#changes-and-states))
  and the project registry `<data>\projects.json`.
- On the bundled samples: `--export-root tests\samples`.
- `--mcp-json`, `--writer-cmd`, `--reader-cmd`, `--mcp-timeout` configure the Writer and the Reader (TIA status,
  snapshots, Upload and Check; see [Upload and Check](#upload-and-check)).
- `--no-autoconnect` = do not check TIA Portal at start and when the home page opens (only the Refresh button does).
- `--demo` = a demo instance (see [Demo mode](#demo-mode)); implied when `--writer-cmd` / `--reader-cmd` (or the
  `.mcp.json` entries) run `tests\fake_mcp.py`.
- `--ai-timeout` (60 s) = an AI client (see [MCP server](#mcp-server)) without a heartbeat for this long is forgotten.
- `--tested-retention-days N` (default 0 = off) = at start and every hour delete Tested edits tested at least N days ago
  (as `POST /api/cleanup {states: ["Tested"], older_than_days: N, dry_run: false, force: true}`: backup of `state.json`,
  tombstones, ids are never reused).
- The server listens on `127.0.0.1` only; POST/PUT/DELETE with an `Origin` other than `localhost`/`127.0.0.1` get 403,
  and so does every request whose `Host` is not `localhost:<port>` / `127.0.0.1:<port>` (a page of another name that
  resolves to 127.0.0.1 cannot read the API). A `project` from the URL is a folder name, never a path (400 otherwise).

## Page
`http://localhost:8765/?project=<project>&block=<block>&nw=<n>[&screenshot=1][&theme=light|dark]`
- without parameters = the home page (projects, Add project, see [Home, projects and TIA](#home-projects-and-tia)),
- `?project=<project>` without `block` = the project page with three tabs: block picker over that project's exports,
  `&view=changelog` (filters `&state=`, `&block_filter=`) and `&view=versions` (`&from=`, `&to=`, `&sel=<block>:<nw from>:<nw to>`),
  see [Changelog and versions](#changelog-and-versions),
- every page has the status bar (TIA, Writer, Reader, AI with a state dot each, Refresh), a Home link and a theme
  toggle (light / dark, remembered in the browser's `localStorage`) in the header,
- the page follows the server without F5: the status bar every 10 s (`GET /api/tia/status`, the cached status — no TIA
  call), the data every 90 s and when the window is shown again (`GET /api/state`, on the home page `GET /api/projects`);
  it redraws only on a change and not while something is being worked on (a request running, a focused field, typed
  text, the editor, Clean up, a running snapshot) — open panels, the card filter and the scroll position stay; project,
  network and screen pages only redraw the edit tree; not with `screenshot=1`,
- left: the block's networks (number + title, language when not LAD); right: the network drawn as in TIA Portal,
- `?edit=<id>` opens a change, `?edit=<id>&edit_mode=1` opens it in the editor; `screenshot=1` marks the page for
  a screenshot; `theme` forces the theme (otherwise the saved choice, then the system theme); `lad=1` shows an FBD network
  as LAD (see [Show as LAD](#show-as-lad)).

## Home, projects and TIA
The editor sits between an AI assistant and TIA Portal: with TIA Portal open, it attaches to the open project by
itself, shows the connection state and keeps a copy of the project (a **snapshot** = a Reader export) that edits are
drawn from. Without TIA Portal it is a viewer of exports already on disk.

![Home page](../tests/screenshots/home_tia_attached.png)

**Home page** (`/`): a one-line description with the six states, a warning when the Writer or the Reader is not
configured, one card per project (name, source, last snapshot, number of exports, PLC, edits by state,
Open / New snapshot / Remove, the progress of the last snapshot job) and **Add project**:
- *Export folder* — a folder on disk: a project folder (`<project>\<YYYYMMDD-HHMMSS>\…`) or an export root with
  project folders (each one is added). For a project folder the registry stores its **parent** as `export_root`
  (the project name is the folder name): `{source: "exports", path: "<folder>\Line_A"}` → `export_root: "<folder>"`,
  `name: "Line_A"`;
- *Connect to open TIA project* — snapshot of the project open in TIA Portal (does not start TIA);
- *Open .ap21 file* — the Writer's `OpenTiaProject` opens the project (it **may start TIA Portal and take minutes**),
  then a snapshot; optionally the project is closed afterwards (`CloseProject`, without saving).

Without projects the page shows an empty state with the three first steps. Next to *Add a project* is **Connect an AI agent** (see
[MCP server](#mcp-server)). Screenshots: `tests\screenshots\home_empty.png`, `home_projects.png`,
`home_tia_attached.png`, `snapshot_progress.png`, `home_ai_connected.png`.

**Project registry** `<data>\projects.json`:
`[{name, source: "exports"|"tia"|"ap21", export_root, project_path?, tia: {softwarePath, plcName}?, last_snapshot?, added}]`.
The project name is the key (it is also the folder name under the export root and in `<data>`). Projects in the
default `--export-root` are added at start with `source: "exports"`; a removed one comes back at the next start if it
is still there. `tia` from the registry is used by Upload/Check when `state.json` has no `tia` (state.json is not changed).

| Method | Path | Body → answer |
|---|---|---|
| GET | `/api/projects` | `{projects: [registry entry + {exports, latest_export, edits: {state: count}, job}], default_export_root, running_job}` |
| POST | `/api/projects` | `{source: "exports", path}` → 201 `{projects: [entry]}`; `{source: "tia", portalId?, softwarePath?}` or `{source: "ap21", path, close?, softwarePath?}` → 202 `{job}` |
| DELETE | `/api/projects/<name>` | removes the entry only (exports and edits stay on disk) |
| POST | `/api/projects/<name>/snapshot` | `{portalId?, softwarePath?, close?}` → 202 `{job}` |
| GET | `/api/jobs`, `/api/jobs/<id>` | jobs of this server run (running ones and the last 50 finished): `{id, kind, project, state: running|done|error, steps: [{step, ok, message}], chunks, exported, plc, plc_choices?, portal_choices?, error, result: {project, export_ts, export_folder}}` |
| GET | `/api/tia/status` | the cached status |
| POST | `/api/tia/status` | `{portalId?}` — checks TIA again (starts the Writer; while an Upload / Check / snapshot runs, the cached status with `busy: true`); `portalId` chooses an instance |

**TIA status** (`GET /api/tia/status`): `{tia: "unknown"|"not running"|"running"|"attached"|"choose", project,
project_path, portalId, instances: [{portalId, project, path, attached}], writer, reader: "configured"|"missing"|"error: …",
reader_export_root, ai: "no client"|"connected: <name>[, <name>…]", ai_clients: [{id, name, version, since, last_seen}],
checked, autoconnect, chosen, time, busy?}`.
1. Writer `GetPortals {}` — no instance → `not running`, **no `Connect`** (without `portalId` it would start TIA);
2. one instance (or the one chosen with `portalId`) → `Connect {portalId}` + `GetProject {portalId}` → `attached`;
3. more instances → `choose` (the status bar shows a picker);
4. when attached, Reader `get_project_status {}` checks the Reader.

Every tool call of the check has a 30 s timeout; a Writer that cannot start or fails gives `writer: "error: …"`, never
a crash. The check runs once in the background at start and when the home page opens, unless `--no-autoconnect`;
while a job holds TIA the cached status is returned with `busy: true`. `ai` / `ai_clients` are always current (see
[MCP server](#mcp-server)).

**Snapshot** (a background job; one job at a time, the same lock as Upload/Check → 409 when busy):
1. Writer: `OpenTiaProject {path, portalId?}` for an `.ap21` project, otherwise `Connect {portalId}` (the attached
   instance from the status, or the only one from `GetPortals`; not running / several instances = an error);
2. `GetProject` (project name and path), PLC software from `OpenTiaProject` / `GetProjectTree` / `GetDevices`
   (the first dict entries with `softwarePath`; one PLC is taken, more = the job ends with `plc_choices` and the UI
   offers a button per PLC; `softwarePath` in the body chooses);
3. Reader: `export_to_folder {include: [blocks, types, tagTables], formats: [documents], plcName, timeBudgetSeconds: 120,
   projectPath?}` for the **whole PLC**, repeated with `runId` + `offset` = `nextOffset` while `complete` is false;
4. the export folder is taken from the answer (a path with a `<project>\<YYYYMMDD-HHMMSS>` part), the project is
   registered or updated (`export_root`, `last_snapshot`, `tia`); `.ap21` + `close` → `CloseProject`.

⚠ **The Reader exports into its own export root** — the `--export-root` in its command (or `TIA_MCP_EXPORT_ROOT`),
not into a folder given per call — and names the project folder after the TIA project. A new project from TIA is
therefore registered with the Reader's export root. A *New snapshot* of a project whose export root (or name) differs
from where the Reader writes ends with an error that names both folders: point the editor's `--export-root` (or the
project) to the Reader's export root. The status bar shows the Reader's export root in the Reader tooltip.

## API — browsing the export
| GET | Returns |
|---|---|
| `/api/exports` | `{export_root, projects: [{project, exports: [{ts, block_count}], blocks: [{block, ts}]}]}` — exports with their block count, blocks with their newest `ts` |
| `/api/blocks?project=[&ts=]` | `{project, export_ts, blocks: [{block, name, kind, number, language, title, networks, export_ts}]}` — the header of every block (its newest copy, or the blocks of export `ts`) in one request; a block that cannot be read has `error` |
| `/api/block?project=&block=[&ts=]` | `{project, ts, block, file, kind, number, language, title, networks: [{nw, language, title}]}` |
| `/api/network?project=&block=&nw=[&ts=][&width=px]` | network model: `elements`, `rungs`, `wires`, `layout {id: {r, c}}`, `drawing` (SVG geometry), `warnings`, plus `kind`, `number`, `title`, `comment`, `f` (F-block) |

Element (`elements[]`): `{id, type, …}` — `type` ∈ `contact`, `contact_nc`, `contact_p` / `contact_n` (+ `bit`),
`comparison` (`op`, `in1`, `in2`, `template`), `coil`, `coil_s` / `coil_r` / `coil_neg` / `coil_p` / `coil_n`,
`ret`, `not`, `box` (`call` fb | fc | instruction, `name`, `instance`, `template`, `power` [EN, ENO] / [IN, Q] …,
`inputs` / `outputs` `[{pin, operand}]`, P_TRIG `below`). A pin with operand `wire#wN` is fed from another rung.
`rungs` = the raw shape from `.s7dcl` (`{from, path, to}`), `wires` = graph edges (`{from, to}`, `to: null` = open end).

`width` = canvas width in px; coils are aligned to its right edge (the page sends the window width).

Networks in other languages (SCL, STL) or that cannot be laid out come with a warning and `text` (the network source).

## Changes and states
**Storage:** `<--data>\<project>\state.json` (e.g. `data\editor\Demo_Line\state.json`). **Only the server** writes
it (lock + temporary file + `os.replace`, reads under the same lock); while the server runs, do not edit the file by hand.

Change (edit) of a network: `{id (U001…, unique across projects), project, round, kind: "network", block, block_kind,
block_number, nw, title, language, f, author, time, state, note, history: [{state, time, by}], before: {elements, rungs,
wires, layout, export_ts}, after: {…}, checks: [{time, match, export_ts, note}], writes: […]}` — other kinds (interface
members, a new network, a title) and groups: see [Edit kinds and groups](#edit-kinds-and-groups). Block number, network title, `f` and `before`
are filled in by the server from the current export — never entered by hand (whatever the client sends is ignored).

States: `Proposal → Approved → Signed → Checked → Uploaded → Tested`.
- **Signed** = written to the TIA project (by hand, or by **Upload**); free transition.
- **Checked** = the export after writing matches the proposal; allowed only when the **last** check is a match
  (a later mismatch locks it again), otherwise **409**. `checked_allowed` in `GET /api/edits/<id>`. An export check of the
  editor itself (`check-export`, group check, Reader check) that matches moves a **Signed** edit to Checked (`by: "export check"`).
  **By hand:** Signed → Checked with a `reason` (what a person checked in TIA) is allowed whatever the last check says
  (e.g. a false MISMATCH); it records a matching check `by hand: <reason>` and the history entry `reason: "checked by hand: …"`.
- **Uploaded** / **Tested** are set by the user.
- **Uploaded** records the project version `V<1>.<2>.<3>` (3rd number = one change, 2nd = a larger set of functions, 1st = release; a person confirms it) as `uploaded: {version, time, by}` on the edit, and the project keeps it as its current `version` in `state.json`. The editor proposes the next one (`versions: {current, patch, minor}` in `GET /api/edits/<id>` and `GET /api/groups/<id>` while the next step is Uploaded); the request must carry `version` (a person confirms it; the UI field is prefilled with the patch proposal), without it the step is refused (400). `1.4.2` is accepted and stored as `V1.4.2`. **Tested** records `tested: {version, time, by}` with the version of the Uploaded. A step back drops the record of the state left; edits from before versions keep working (Tested of such an edit takes `version` or the project version).
- Only one step forward or back at a time.
- **Disapproved** is a side state: from Proposal or Approved with `{state: "Disapproved", reason}` (the reason is
  required, 400 without it). It is kept in `disapproved: {reason, time, by}` and in the history, and stays there after
  the edit is reopened, so an AI agent reads it (`get_edit`, `list_edits`) and proposes a fix. A new proposal
  (`/after`, `update_edit`) or `{state: "Proposal"}` reopens it. A group with a Disapproved member is Disapproved.
- **Tested NOK** (P9) is a side state beside Tested: uploaded and tested on the machine, the test failed. Only from
  Uploaded with `{state: "Tested NOK", reason}` (what did not work; 400 without it), back only to Uploaded. It records
  `tested_nok: {reason, version, time, by}` (the version of the Uploaded, like Tested), readable through `GET
  /api/edits/<id>`, `get_edit`, `list_edits`; MCP `set_state` may set it on the person's report. The retention of
  Tested (`--tested-retention-days`) does not delete it. A group whose lowest state is Tested with a Tested NOK member
  is Tested NOK.
- **Reverted** (P8, round 18) is set only by the editor when the revert of the edit is Uploaded (see *Revert* below);
  it ranks as Tested and is final.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/state[?project=]` | the whole `state.json` of a project; without a project `{projects: [{project, edits}]}` |
| PUT | `/api/state/tia?project=` | `{softwarePath, plcName?, groupPath?, upload?, save?}` — sets only the TIA settings (empty values dropped, `{}` clears them) → `{project, tia}` |
| POST | `/api/state/tia/fixed?project=` | `{by}` — the operator confirms TIA was fixed after an Upload that left the project unsafe to save; Uploads are allowed again (kept in `unsafe_fixed`); 409 when nothing is marked |
| POST | `/api/edits` | new change `{project, round, block, nw, after, note}` → 201, state Proposal, author `editor` |
| GET | `/api/edits/<id>[?width=]` | change + drawing of "after" with `diff` marks (`added` / `changed`, ghosts `x:<id>` = `deleted`), `next`, `previous`, `checked_allowed`, `errors`, `tia`, `warnings` |
| POST | `/api/edits/<id>/state` | `{state, by, reason?, version?}` — one step forward/back; `version` for Uploaded (see States); Checked only after a matching check, otherwise 409 with the reason; Disapproved needs `reason` |
| PUT/POST | `/api/edits/<id>/after` | saves the "after" model (Proposal or Disapproved → back to Proposal; rule errors do not block saving) → `{edit, errors}` |
| POST | `/api/check` | `{edit_id, match, export_ts, note}` — records the result of comparing an export with the proposal by hand (automatic: see [Export check](#export-check)) |

The `after` model has the same shape as `/api/network` (`elements` + `rungs`; the server computes `wires` and
`layout`). **Elements are paired by `id`**: keep a kept element's original id, give a new one a new id (e.g. `n1`),
drop a deleted one from both `elements` and `rungs`. Changed operand/pins = orange, new element = green, deleted =
red dashed ghost at its original place (if there is no place for it in "after", it is listed as a warning).

```
# proposal (JSON in a file, so the shell does not fight with quotes)
curl -s -X POST -H "Content-Type: application/json" --data-binary @proposal.json http://localhost:8765/api/edits
#   proposal.json: {"project":"Demo_Line","round":"Round 1","block":"FB_Conveyor","nw":2,"note":"…","after":{"elements":[…],"rungs":[…]}}
#   start "after" from GET /api/network (copy elements + rungs and change them)
# export check recorded by hand
curl -s -X POST -H "Content-Type: application/json" -d '{"edit_id":"U001","match":true,"export_ts":"20261012-130000","note":"export = proposal"}' http://localhost:8765/api/check
# state change (the UI calls the same)
curl -s -X POST -H "Content-Type: application/json" -d '{"state":"Approved","by":"reviewer"}' http://localhost:8765/api/edits/U001/state
```
Page `?edit=U001`: on the left a tree `project → round → block → NW → change (state in colour)` above the block's
network list; on the right the change header, "← previous / next →" buttons (Checked greyed out with a tooltip until
there is a matching check), the checks, a legend and the canvas with the difference. Round names are merged in the
tree regardless of letter case and surrounding spaces. If a change is already Checked or later and its last check is
a mismatch, a warning is shown (the state does not go back by itself).

## Edit kinds and groups
An edit has a `kind` (an older `state.json` is migrated when it is read: its `kind` held the block kind, which moves to
`block_kind`, and `kind` becomes `"network"`). Every kind has the same six states, checks, writes and history, and sits
in the tree under its block.

| kind | Body of `POST /api/edits` (besides `project, round, block, note?, by?`) | Tree item |
|---|---|---|
| `network` (default) | `nw`, `after` (model) and/or `title_after?`, `comment_after?` | `NW 2: <title>` (`→ <new title>`) |
| `interface` | `section: Input\|Output\|InOut\|Static\|Temp\|Constant`, `members: [{name, type, comment?, initial?}]` | `Interface: +4 Static` |
| `new_network` | `after_nw` (0 = at the start), `title` (unique in the block), `comment?`, `language?` (`LAD`/`FBD`, default the block's), `after` | `NW 3+ (new): <title>` |
| `hmi_screen` | `screen`, `new?`, `hmi?`, `after?` (screen model) or `preset` + `params?` — see [HMI screens](#hmi-screens-wincc-unified) | `Screen: <name>` (`(new)`) under the HMI |
| `delete_network` | `nw` (LAD or FBD) | `NW 5: <title> (deleted)` |
| `delete_member` | `names: ["Aux", …]` (one section) | `Interface: −2 Static` |
| `texts` | `texts: [{nw, title_after?, comment_after?}]` (many networks of the block) | `Texts of NW 1, 3, 8` |
| `tags` | `block` = tag table path, `tags: [{name, new_name?, comment_after?, delete?}]`, `hmi?` (HMI device = an HMI tag table), `plc?` (when several PLCs have the table) | `PLC tags: 3 in Default tag table` |

Stored fields per kind (all edits: `id, project, round, kind, block, block_kind, block_number, f, author, time, state,
note, history, checks, writes?, group?`):
- `network`: `nw, title, comment_before, language, before {model, export_ts}, after, title_after?, comment_after?`;
- `interface`: `nw: null, section, members, before {interface: {Section: [{name, type}]}, export_ts}`;
- `new_network`: `nw` (= after_nw + 1, the expected number), `after_nw, after_title` (title of the network it follows),
  `title, comment?, language, after, before {export_ts}` (its "before" is an empty network);
- `delete_network`: `nw, title, comment_before, language, before {model, export_ts}, gap {prev, next, between}` (the
  nearest titled networks around it and how many networks lie between them, the deleted one included);
- `delete_member`: `nw: null, section, members` (as in the export), `before {interface, export_ts}`;
- `texts`: `nw: null, texts: [{nw, title, comment_before, title_after?, comment_after?}], before {export_ts}`;
- `tags`: `nw: null, table, side (plc|hmi), device, tags: [{name, type, address, comment_before, culture, new_name?,
  comment_after?, delete?, hmi_bound?}]` (PLC) or `[{name, type, plc_tag, connection, new_name?, delete?}]` (HMI),
  `before {export_ts}`.

**Deleting a network** (D26 / P12): the edit page draws the network with every element deleted (red, dashed) and warns
that the networks after it move up by one (NW 6 → NW 5 …). A title that occurs twice in the block is refused (400): the
export check finds the network by its title. *Check export*: a titled network is no longer in the export; an untitled
one — between its titled neighbours there is one network fewer. Written only through SimaticML: the network in TIA must
still equal the edit's "before" (else refused before any write); deletions go after the other edits of the block,
the highest number first.

**Deleting interface members** (D26 / P12): refused (400) while the block's code uses `#name` (the networks of the
export, or an SCL body) — except networks that a pending edit of the same block deletes, or changes into an "after"
without the member; then propose them in one group. The edit page shows the deleted rows struck through. *Check export*:
none of the names is in the export interface. Written only through SimaticML, after every other edit of the block
(UPLOAD_ORDER); the Upload refuses before any write when a network of the edited export still uses a deleted member.
Outside the block (answer 7, round 18): before the Writer is started, the Upload reads the Reader's `cross_references_for`
of the FB (its instance DBs and their callers, `calledVia`) and of each instance DB, and refuses (409, NOTHING WAS
WRITTEN) when a block, HMI tag or screen other than the FB itself uses a deleted member (`"DB_X".Member`, also nested
members), when a deleted **Input / Output / InOut** belongs to an FB that is called (every call of it changes), when the
FB is a multi-instance in the newest export (the cross-references miss those) or the block is an FC (the Reader lists no
FC callers). Temp / Constant members and OBs are not checked. When the Reader is not configured, fails, or answers
incomplete / truncated / unreadable, the Upload refuses too (the safe side) and says what to check by hand. A clean
answer is named in the Upload message ("cross-references checked (Reader): no use of … outside …").

**The only network of a block** (answer 8) is not deleted: `delete_network` of it is refused at the proposal (400) and,
for a block that changed meanwhile, by the SimaticML pre-check before any write.

**Revert** (P8 a, round 18): `POST /api/edits/<id>/revert {by?, round?, note?}` (UI *Revert…*, MCP `propose_revert`) on
an edit in Uploaded, Tested or Tested NOK makes a **new Proposal** that writes back its "before": a network edit → a
network edit (before = the original's "after" with the export of its latest matching check, after = the original's
"before"; a changed title / comment swapped back), a new network → its deletion, a deleted titled network → a new
network at its place (an untitled one: 400), added members → their deletion and back, texts swapped. An HMI screen edit
has no revert (400). A group member reverts **the whole group**: a new group *revert of G00x …* in reverse order (`POST
/api/groups/<id>/revert` too). Refused (409) while another revert of it is not written yet (below Signed). The revert is
a normal edit — editable, approved by a person, Upload → Signed → Check → Checked → Uploaded. Links both ways:
`revert_of` on the new edit, `reverts: [...]` and a history entry on the original. When the revert is **Uploaded**
(with its version) the original becomes **Reverted** — `reverted: {version, time, by, edit, from}` and a history
entry; when the revert steps back below Uploaded the original returns to the state it had. Reverted is final: no state
change by hand or MCP. The retention of Tested does not delete it; a group whose members are all Reverted is Reverted.
An empty title / comment the revert would need is not written by the Upload (its note says so: clear it by hand).

**Adopt from TIA** (P8 b): `POST /api/edits/<id>/adopt {export_ts?, by?, round?, note?}` (UI *Adopt from TIA*, MCP
`propose_adopt`) on a `network` / `new_network` edit in Signed … Tested NOK whose network in the export (newest or given)
differs from its "after" (a change made by hand in TIA): a **new network Proposal** with before = the edit's "after",
after = the network in TIA (`adopt_tia` keeps it), linked `adopt_of` / `adopts`. 409 when the export has the "after"
(nothing to adopt), when the network is not readable, or while an adoption of the edit is below Signed. The person may
change it and approves it. The transitions (PLCRuleSet §2 — no step is skipped, each is recorded):

| Adopt edit | Step | Who | Recorded |
|---|---|---|---|
| unchanged ("after" = `adopt_tia`) | Proposal → Approved | a person | history |
| | Upload | — | refused 409 "NOTHING WAS WRITTEN … adopted from TIA unchanged"; the edit page shows *Check in TIA* instead |
| | Approved → Signed | the export check (Check / Check export) with a **match** on an export taken **after the approval** | history `reason: "already in TIA (adopted): the fresh export <ts> … no Upload needed"` |
| | Signed → Checked | the same check (the match) | check record + history |
| | Checked → Uploaded → Tested | a person (version) | as any edit |
| changed by the person | Approved → Upload → Signed → Check → Checked → … | as any edit | the Upload's pre-check compares TIA with `adopt_tia` (not with "before") |

An older export, or a mismatch, records the check and leaves the edit Approved.

**Network texts** (P13): one edit for the titles / comments of many networks; the edit page and the group page show a
table *network · title before → after · comment before → after* (a `network` edit with `title_after` / `comment_after`
is a row too). The new titles must stay unique in the block (400). Written only through SimaticML (every network's
texts in the same import, each network found by its title); *Check export*: every network has its new title / comment.
`GET /api/edits/<id>` → `texts_table`, `GET /api/groups/<id>` → `texts: [{edit, block, nw, title, title_after?, …}]`.

**Tags** (P14): one edit renames tags, changes PLC tag comments (the first language of the export, written in that
culture) or deletes unused tags of one PLC tag table (`<PLC>\Tags\…\<table>.xml`) or HMI tag table (`<HMI>\Tags\…\<table>.json`).
The proposal refuses (400) an unknown tag, a new name taken in the table's device (unless renamed away in the same edit) or
twice in the edit, delete together with a rename / comment, an HMI comment (the Writer has no HMI tag comment) and the
deletion of a PLC tag that HMI tags of the export point at; `hmi_bound` names the HMI tags bound to a renamed PLC tag
(warned on the edit page). The edit page and the group page show *table · tag · name before → after · comment before →
after · delete* (`tags_table`, group `tags: [{edit, table, name, …}]`). **Upload** only through TIAC_Writer; before the
first write it reads and dry-runs: PLC — `GetTags` (each tag still as in the export: table, type, address, comment;
`isSafety` must be `false`, missing = refused), `RenameTags` dry run with every tag of the edit (`x=x` for the
unrenamed: fail-safe users, free names), `WhereUsed` for each deletion (any user = refused), `GetHmiTags` of every HMI
of the export (a deleted tag still bound = refused, a renamed one is read again after the writes and a WARNING names the
HMI tags that do not point at the new name); HMI — `GetHmiTags` (as in the export), the PLC target of each tag (an F-DB of
the export, a safety tag, a tag fail-safe blocks use, or unknown = refused), `RenameHmiTags` / `DeleteHmiTags` dry runs
(a script line holding the name, or a deleted tag still used = refused). Then `SetTagComment`, `RenameTags` (never
`allowFailsafe`), `DeleteTag` / `RenameHmiTags`, `DeleteHmiTags`. A failed pre-check: NOTHING WAS WRITTEN; a failed write:
WRITTEN PARTIALLY with the calls done; a write call without an answer of the Writer: MAYBE WRITTEN — both mark the project
unsafe to save (the next PLC Upload would start with SaveProject). The dry runs are the Writer's own (`dryRun: true`
returns before any setter; the Writer still wraps the call in an empty TIA transaction, as for the HMI Upload's dry runs).
No SaveProject (like the HMI Upload; save in TIA — the next PLC Upload saves it before its first import). When HMI tags
did not follow a PLC rename, the Upload message starts with `WARNING: HMI TAG BINDINGS NOT MOVED` and the write keeps
`hmi_unbound`. *Check export*: the Reader exports only the table (`include: tagTables` / `tags`); every new name and
comment present, every old and deleted name gone, and each `hmi_unbound` HMI tag on the new name in the newest HMI export
(else a mismatch: rebind, export the HMI tags, check again). In a group the tags edits without deletions go before the
code, those with deletions after it (an edit that renames and deletes goes after the code: split it when the code uses
the new names); when the code is refused before its first write after a tags member wrote, the group answers per member
instead of 409.

**Shapes the Upload does not write** (D28): a network edit whose logic changes and whose "after" holds a `PID_…`
technology instruction, or a math box (ADD, SUB, MUL, DIV, MOD, NEG, ABS, INC, DEC, CALCULATE, EXPT, SQR, SQRT) on a
parallel branch that closes into another rung: the proposal is kept (TIA steps by hand, the M1 workflow), but `GET
/api/edits/<id>` warns and gives `upload_note`, and the Upload (single and group) refuses before any write (409, NOTHING
WAS WRITTEN). **A deleted parallel branch** (D21): the edit page warns "Parallel branch deleted: …" with its elements,
since the drawing shows them as deleted elements in series.

**Interface edits** only **add** members (removing: kind `delete_member`; changing a member is not offered — propose that by hand). A
name that is already in the block interface (any section, case-insensitive) is refused (400). The edit page shows the
section before (the export) and after (added rows green), the other sections as counts. *Check export*: each member is
in its section of the export with the same type (order does not matter; another section or another type = mismatch).
TIA steps: "Open the block interface → section **Static** → add `name : Type := start` (comment)". Upload (non-F): the
member lines `name : Type[ := start];` go before the section's `END_VAR` in `.s7dcl` (a missing section is created after
the last `END_VAR`); the text is read back and every member must be there. Member **comments are not written** to the
document (their document form is not verified) — the Upload message says so; add them in TIA.

**#operand warning:** a network or new-network edit whose "after" uses a local operand `#name` (first component; `T#5s`
and `16#FF` are literals) that is not in the block interface of the newest export gets a warning in `warnings`:
`operand #name is not in the block interface — propose it first (interface edit)`, or, when an interface edit of the
same block that is not yet Tested adds it, `… — defined by edit U007 (state Approved)`.

**New network:** the editor's network page has *Propose new network after this one* (a title is required; an empty
canvas, the palette as usual). The diff draws the whole "after" as added. *Check export* finds the network **by its
title** (and language), never by number, and notes the number it got: `the new network is NW 3 in the export`. TIA
steps: select NW n → **Insert network** (`Ctrl+R`, ⟦unverified⟧) → language → title → the elements as for any edit.
Upload (non-F): `s7dcl_write.insert_network(text, after_nw, body, language)` inserts `{ S7_Language := "…" } NETWORK …
END_NETWORK` after NW n (refused when NW n in the project has another title than when the edit was proposed — the
networks moved); the block must read back with one network more and the new one must match the proposal. The
networks after it move by one; edits of those networks are still found by title (`the network moved: NW 4 → NW 5`).

**Title and comment** (`title_after`, `comment_after` on a network edit, alone or with a model; `''` or the current
text = unchanged): the edit page shows `old → new`, the editor has Title / Comment fields, *Check export* compares the
export's title and comment (the network is found by the new title first), TIA steps add "Rename the network title to …".

**Why the title goes through the Writer and not through `.s7res`:** a network's title and comment live in `.s7res`
under ids like `MLC_3` that the `.s7dcl` attributes point to. How TIA numbers those ids on export and what it expects
on import is not visible from the samples, so the editor does not invent ids. After `ImportFromDocuments` it calls
the Writer's `SetNetworkText {softwarePath, blockPath: "<group>/<block>", network, title?, comment?, dryRun: false}`
(the Writer exports, edits and imports the block itself). This costs a second import of the block but needs no guessed
format, and it is the same step for a new network (number `after_nw + 1`) and a renamed one (the number the network
has in the exported block).

**Groups** — several edits that make one change (e.g. two statics + a new network that uses them + a renamed network):
| Method | Path | Body → answer |
|---|---|---|
| POST | `/api/groups` | `{edit_ids: [...] in order, name?, card?, card_title?, task?, goal?}` → 201 the group; at least two edits of one project, none in another group (409); `task`, `name`, `card`, `card_title` at most 200 characters, `goal` 1000 — longer = 400, nothing is cut (D27) |
| GET | `/api/groups` | `?project=&card=&state=` → `{groups: [...]}` (the group shape below); `card` is an exact match. A group whose name starts with `#<card> ` and has no `card` field gets `card` / `card_title` derived from the name when the state is loaded |
| POST | `/api/groups/<id>` | `{name?, card?, card_title?}` — only the given fields change; an empty `card` / `card_title` is cleared (not derived again) |
| POST | `/api/cleanup` | `{project?, states?, group?, card?, older_than_days?, all?, dry_run?, force?, by?}` — deletes many edits (editor state only, TIA is not touched). A filter or `all: true` is required (400); `older_than_days` = reached the current state at least that many days ago (the last history entry). `dry_run` (default **true**) → `{dry_run, count, needs_force: [ids written to TIA], edits: [{id, project, state, where, group}]}`; `dry_run: false` first copies `state.json` to `<data>/backups/state-<project>-<time>.json` (`backups` in the reply), written states (Signed and later) need `force: true` (else 409); tombstones and the changelog as for a single delete |
| GET | `/api/groups/<id>` | `{id, project, name, card, card_title, task, state, next, previous, f, f_note?, blocks, members: [{id, order, kind, block, where, state, f, note}]}` |
| POST | `/api/groups/<id>/state` | `{state, by, reason?, version?}` — one version for every member moved to Uploaded; every member not yet in that state makes the step; when one of them cannot (one step only, Checked after a match), nothing moves → 409 with the reasons |
| GET | `/api/groups/<id>/procedure` | `{parts: [{edit, header, steps}], markdown}` — the members' TIA steps in order; for an F-block one "compile the safety program" part at the end |
| POST | `/api/groups/<id>/upload` | `{compile?: false}`. Every member Approved and none F (else 409). **Before any write** the group is refused (409, nothing written) when Upload cannot make one of its members — an HMI change the Writer has no tool for or whose Writer dry run is refused (D5), or what the SimaticML way does not write when the group goes that way. Then the PLC members in one Upload (see [Upload and Check](#upload-and-check): one export, one import and one compile per block, members applied interface → new networks → changes; through SimaticML by default when it writes every member, always when one member needs it — an OB, GRAPH, a new network, a nested OR, `upload: xml`, `compile: false` — `via: "SimaticML"`); all PLC members succeed or fail together (a failure restores every block already imported). The HMI members come last, one by one, only when the PLC part succeeded → `{ok, results: [{edit, ok, message}], view}`. Every member that was written is recorded (Signed) — nothing raises after the first write |
| POST | `/api/groups/<id>/check-export` | export check of every member → `{match: all, results, view}` |
| DELETE | `/api/groups/<id>[?edits=1][&force=1]` | ungroup (the edits stay); `edits=1` deletes the edits too — an edit already written (Signed and later) only with `force=1`, else 409 → `{project, group, deleted}` |
| DELETE | `/api/edits/<id>` | deletes an edit (editor state only, TIA is not touched): Proposal, Approved, Disapproved; an edit already written (Signed and later) only with `?force=1`, else 409; a group member leaves its group (the rest is renumbered, one left = no group) → `{project, deleted}` |

Deleted edits and groups stay in `state.json` as tombstones (`deleted: [{id, kind: edit|group, time, by, …}]`): their
ids are never given again and the changelog lists them (kind `deleted`). A group member written another way after a
failed group Upload is moved to Signed on its own ("Written by hand → Signed" in the member list), then checked.

Each member stores `group: {id: "G001", order, name?}`; group ids are unique across projects. The group's state is the
**lowest** state of its members. In the tree a group is one expandable item with that state above the rounds; the group
page (`?group=G001`) has the state buttons, *Upload group*, *Check export (all members)*, the members and the TIA steps.
For an F-block the page says **one F-signature change — write all members, then compile the safety program**.

## Editor, catalog, LAD rules
**Editor:** a change in state Proposal has an Edit button (`?edit=<id>&edit_mode=1`); from the network view,
"Propose a change" creates a Proposal with `after = before` in the given round and opens the editor. On the right is
the **palette** (instructions + project blocks, search). Clicking a palette item highlights the **valid insertion
points** (circles on the wires before elements and after the last element of a section) → click a point, or
**drag** the item onto a wire (snaps to the nearest valid point within 45 px). **Branch**: button → click the start
and the end of a section in one rung; the element is the one selected in the palette, otherwise a NO contact; an end
after the last element of an open rung = output branch. Clicking an element = selection + properties panel (operand /
pin table, instance, type) with autocomplete; **Delete** deletes, **Ctrl+Z / Ctrl+Y** (also Ctrl+Shift+Z),
**Esc** cancels insertion/branch/selection. After each change the server recomputes the model (layout + diff against
"before" + errors). "Save proposal" = `POST /api/edits/<id>/after` (also with errors; the change header then shows
"⚠ N LAD errors").

**LAD rules** (`model.validate`, below the canvas + orange frame on the element): a box (FB/FC/instruction) inside a
closed parallel branch; a coil/RET anywhere but at the end of a rung; missing operand, edge memory bit, instance or
instruction input (PT, IN…; FB inputs are optional); a comparison without both operands; an unpowered rung (starts in
a node nothing leads into); a parallel section whose main path is only a wire (e.g. after deleting a contact) →
"Branch without an element in the main path"; a circuit that cannot be laid out.

**Catalog** `GET /api/catalog?project=` → `{project, instruction: [{key, name, group, description, element}],
blocks: [{key 'fb:X'|'fc:X', name, kind, number, interface, instance: ['"DB"'], f, element}], fbd: [FBD palette],
db: [{name, number, instance_type, members}], tags: [{name, type, address, table}]}`. `element` = a template in the
model shape (without `id`). Instruction keys: `NO NC P N C S R NEG RET EQ NE GT GE LT LE TON TOF TP CTU CTD MOVE SWAP
CONV ADD SUB MUL DIV IN_RANGE P_TRIG N_TRIG`. Source: the newest `.s7dcl` of each block (interface
`VAR_INPUT/VAR_OUTPUT/VAR_IN_OUT`, IN_OUT as inputs), `DATA_BLOCK "X" : "FB"` = instance, tag tables
`<PLC>\Tags\**\*.xml` (SimaticML `SW.Tags.PlcTag`).

**Operations and layout trial (for scripts and AI assistants; nothing is saved):** `POST /api/layout`
`{project, after, before?, ops?, width?}` → `{after, drawing, layout, diff, places, errors, warnings, last}`.
Operations (`ops` are applied in order):

| op | shape |
|---|---|
| insert in series | `{"type":"insert","place":{"r":0,"k":2},"element":"TON"}` — `r` = rung index, `k` = position in `path` (before item k; `k = len` = end) |
| branch | `{"type":"branch","from":{"r":0,"k":1},"to":{"r":0,"k":2},"element":"fb:FB_Belt"}` |
| delete | `{"type":"delete","id":"p3"}` (for a box also the rungs feeding its pins) |
| change | `{"type":"change","id":"n1","values":{"operand":"\"Ack\""}}` — fields `operand bit in1 in2 op template instance below inputs outputs` |

`element` is a palette key or a whole element (dict). New elements get `n1, n2…`, new nodes `wire#wN` (the diff pairs
by id). Typical flow: `GET /api/network` → `POST /api/layout` with `after = {elements, rungs}` and `ops` → check
`errors` → `POST /api/edits` (new) or `POST /api/edits/<id>/after` (Proposal) with the returned `after`.

`align: true` (with `before`): the ids of "after" are first taken over from equal elements of "before" (`diff.align`) —
for two exports of one network, which number their elements by order, so one inserted element does not shift every id
after it. Used by the Versions tab.

**Scenario in the URL** (screenshots; headless has no mouse):
`?edit=<id>&edit_mode=1&ops=<URL-encoded JSON list of operations>&select=<id>&palette=<key>&branch=<r>,<k>` — the
operations run as in the UI (not saved). For FBD also `&input=<n>` (selected input).

## Export check
After a change is written to the project (by hand or by the Writer) and exported by the Reader into the server's
export root:
```
python check.py --server http://localhost:8765 --edit U003 [--export-ts 20261012-140000]
```
Exit **0 = match, 1 = mismatch, 2 = error** (server not running, change / export / block not found). Prints one line
`MATCH|MISMATCH <id> · export <ts> · NW <n> · <note>`. The result is always recorded on the change as a check (same
as `POST /api/check`), so the last matching check unlocks Checked.

**From the UI:** a change in state Approved or later has a "check with export" button (uses the newest export); the
result appears under the export checks, a mismatch also at the top as a warning.

**Server:** `POST /api/edits/<id>/check-export` `{export_ts?}` → `{match, export_ts, nw_export, note, diffs, edit}`.
Steps: the newest (or given) export that contains the block → the network by **title** (a moved number is recorded in
the note, e.g. "the network moved: NW 1 → NW 2"), without a title by number → comparison with the "after" model
**by content** (`diff.content_match`): elements without `id`, `call`, `power` and empty values (empty pins are
ignored, `wire#wN` = `wire#`, quotes a member does not need are dropped — `"DB".Step."T"` = `"DB".Step.T`, P10), as a
multiset → readable "missing in the export / extra in the export / different operand / different pins"; when the
elements match, the topology is compared (series / branch tree from `layout.tree`) → "the wiring differs", and then the
**order** of the rungs and branches, top to bottom as drawn (D24: TIA runs a network's rungs in that order; an Upload
writes no change of the order alone, so a reorder that is not in TIA must not pass) → "the order of the rungs / branches
differs" — make such a change by hand or as a separate network. The Upload (one edit or a group, either way) refuses
an edit whose only change is that order before any write (409, the same text as `upload_note` of the edit: "TIA import
does not apply a pure rung reorder — propose the new order as a separate network"). The other comparisons by content (the Upload's
"before" safeguard, compare snapshots) ignore the order. When the export is the same as "before", the note says so.

A group check (`POST /api/groups/<id>/check-export`, MCP `run_check {group}`) parses each block export once and records
all checks with one save of `state.json` (D25: the save is most of a single check's time; a synthetic group of 39 edits
on a 160-network FB, 600 blocks, 400 snapshots, 2.4 MB state: 6.8–7.1 s → 0.9–1.1 s).

Instance DBs and FC calls are resolved from the newest copy of each block up to the given export (also when the
export is partial); `"FC"(…)` is `call: fc` with the FC name.

## FBD — model and viewing
**Model** (`fbd.py`, its own model, not a conversion to LAD): `{language: "FBD", elements: [box], signals: [{from, to, input}]}`.
- box = `{id, type, inputs: [{n, pin, operand, signal, neg}], outputs: [{pin, operand, neg}], operand?, name?,
  instance?, template?, attributes?, neg_output?}`; `type` ∈ `and or xor assign s r sr rs ptrig ntrig call instruction`.
- The 1st input is the chain input (`in1`, `CLK`, `S`/`R`, `EN` for calls/instructions; an F-block call without
  power flow has no EN). `signal` = id of the box whose main output feeds the input (the operand is then `''`);
  `neg` = negation circle.
- `operand` = the operand above the box (`=`, S, R, SR/RS, edge memory bit); `call`: `name` (FB type / F-instruction),
  `instance`, `attributes` (`f_user_card`…).
- Ids from the export are `b1, b2…` (order in the text), new elements `n1…`. `signals` are derived — the server
  computes them from the inputs, sending `elements` is enough.

**FBD grammar in `.s7dcl`** (V21): `RUNG <operand>|wire#wN|true` + elements in sequence (the output of the previous one
= the 1st input of the next): `A(in2 := …, in3 := …)` &, `O(…)` >=1, `X(…)` x (not verified against an export),
`Coil(x)` =, `S_Coil`/`R_Coil`, `S_SR(r1 := …, operand := …)` (not verified), `P_Trig(mem)`/`N_Trig`, `Move(…)`,
calls `#inst.TYPE(…)` / `"Inst"(…)` with attributes `{ f_user_card := "1"; … }`. `NOT` before an element = negated
1st input, `pin := NOT x` = negated input. `wire#wN` inside a rung = a tap after the box, `END_RUNG wire#wN` = the
rung's output; `in2 := wire#wN` / `RUNG wire#wN` = fed from them. Several `Coil`s in a row = a chain of assignments.
`RUNG` + `END_RUNG` = empty network.

**Layout** (`fbd.layout`): a tree by the main consumer (the first in export order); sources on the left, assignments
on the right, a box's output on the line of its 1st input (a chain = a straight line), a box feeding another input
is placed on that input's line; further consumers of the same output = a tap (vertical in the column's channel,
node). Box = rectangle with a title (`&`, `>=1`, `x`, `=`, `S`, `R`, `SR`, `P_TRIG`, FB name), operand / instance
above the box, pins shown only for SR/edges/calls/instructions. A cycle or a signal from a non-existent box →
`LayoutError` → the page shows the network text with a warning.

**API for FBD:**
| Method | Path | FBD |
|---|---|---|
| GET | `/api/network?…` | `language: "FBD"`, `elements`, `signals`, `layout {id: {r, c}}`, `drawing {fbd: true, boxes, lines, nodes}`, `as_lad?` |
| POST | `/api/layout` | `{project, after: {language: "FBD", elements}, before?, ops?, f?}` → `after`, `drawing`, `diff`, `pin_diff`, `places`, `errors` (nothing saved) |
| POST | `/api/edits` | `{project, round, block, nw, after: {elements}, note}` — for an FBD network `after` is the FBD model; number, title, `before` are filled in by the server |
| PUT/POST | `/api/edits/<id>/after` | saves the FBD "after" (Proposal only; the language of a proposal cannot change → 400) |
| GET | `/api/edits/<id>` | `language: "FBD"`, drawing with diff, `pin_diff {id: {inputs: [n], outputs: [pin], above}}`, `errors` (FBD rules) |

Diff: a new box green, a changed one orange — **in a changed box only the changed inputs / outputs / operand are
orange** (`pin_diff`), a deleted box red dashed as a separate ghost (hanging on the signal that fed it).

```
# 1) network -> 2) trial of operations -> 3) proposal (JSON in files, so the shell does not fight with quotes)
curl -s "http://localhost:8765/api/network?project=Demo_Line&block=FB_Safety&nw=1" > net.json
#   layout.json: {"project":"Demo_Line","before":{"language":"FBD","elements":<net.elements>},"after":{"language":"FBD","elements":<net.elements>},
#                 "ops":[{"type":"add_input","id":"b2","operand":"#X"},{"type":"change_operand","id":"b3","operand":"#Y"}]}
curl -s -X POST -H "Content-Type: application/json" --data-binary @layout.json http://localhost:8765/api/layout > layout_out.json
#   proposal.json: {"project":"Demo_Line","round":"FBD demo","block":"FB_Safety","nw":1,"note":"…","after":<layout_out.after>}
curl -s -X POST -H "Content-Type: application/json" --data-binary @proposal.json http://localhost:8765/api/edits
```

## FBD — editor, rules, export check
**FBD operations** (`fbd.apply`, `ops` in `POST /api/layout` — used by both scripts and the editor; new boxes `n1…`):
| op | shape |
|---|---|
| insert box | `{"type":"insert_box","element":"AND","to":{"id":"b2","input":1}}` — the box takes over the input's signal/operand on its 1st input and feeds the input with its output; `input` = count+1 on &/>=1/x = a new input; without `to` = a new logic path. FBD palette keys: `AND OR XOR ASSIGN S R SR RS P_TRIG N_TRIG`, from the catalog `MOVE`, `ADD`… and `fb:X` / `fc:X` |
| insert call | `{"type":"insert_call","element":"fb:FB_Belt","instance":"\"DB_Belt1\"","to":…}` — in an F-block (`f: true` in the body) without EN |
| inputs | `{"type":"add_input","id":"b2","operand":"#X"}` · `{"type":"remove_input","id":"b2","input":3}` (only &/>=1/x with more than 2 inputs) |
| negation | `{"type":"negate","id":"b2","input":2}` · `"output":"Q"` (call pin) · `"output":"main"` (the box's main output → `neg_output`) |
| operands | `{"type":"change_operand","id":"b3","operand":"#Y"}` (above the box / instance) or with `"input": n` / `"output": "PIN"` (the input's signal is replaced by the operand) · `{"type":"change_pin","id":"b1","pin":"ACK","operand":"#Z","neg":false}` |
| delete | `{"type":"delete","id":"b2"}` — inputs the box fed take over its 1st input (chain); a call/instruction without EN leaves them open |

The `/api/layout` response for FBD also carries `places` (`{x, y, to, new_input?}` for the editor) and `errors`
(`warning: true` = a warning only).

**FBD rules** (`fbd.validate`): missing operand (=, S, R, SR/RS, edge bit), missing instance, an unconnected input
without an operand, an &/>=1/x/edge box whose output leads nowhere (warning). In an **F-block** (`S7_Safety := "TRUE"`
in the header → `f` on the change; a client may also send `f: true` in `POST /api/edits`): a call of a block that is
not F (catalog `blocks[].f`) and a connected EN are errors. An empty 1st input of `=`/S/R boxes taken from the export
is not reported (the export has `RUNG` + `Coil(x)` without an input, see below) — unless the edit emptied it, which is
a warning (the box would be "always 1").

**FBD editor in the UI** (`?edit=<id>&edit_mode=1`, same frame as LAD): palette (bit logic, assignment, memory,
edges, instructions, project blocks marked `F-`), insertion points (a circle on every input, below the last input of
&/>=1/x = new input, bottom left = new logic path), click on a box or on one of its inputs → properties (operand with
autocomplete, NOT on an input/output, operand above the box, instance), buttons **+ input / − input / Negate input**,
Delete, Ctrl+Z/Y, Esc, Save proposal. "Propose a change" from the FBD network view works as for LAD. Screenshot
scenario: `&ops=…&select=n1&input=2&palette=AND`.

**FBD export check** (`fbd.content_match`, the button as well as `check.py --edit`): boxes by content (type, operand,
name, instance, inputs operand/negation/"signal"; empty call pins are ignored); for **&, >=1, x the input order does
not matter**, for the others it does; a negated main output (`neg_output`) counts as negated inputs of the boxes it
feeds (that is how it is written and exported); when the boxes match, the wiring is compared (trees from the outputs)
→ "boxes match but the signal wiring differs". Output as for LAD (match / mismatch + note, the last match unlocks Checked).

## TIA steps (procedure)
`procedure.py`, LAD and FBD: `GET /api/edits/<id>/procedure` → `{header, steps, markdown, sources, edit}`; header
`FB30 "FB_Safety" · NW 1: <title>`. The steps use commands verified in the TIA Portal V21 help (table
`procedure.COMMANDS`, each with its help topic as the source): **Insert input** `Ctrl+Shift+3`, **Create a ones
complement** `Ctrl+Shift+4`, **Delete**, Replace through the triangle (`Alt+F2`), `F9`/`F10`/`Shift+F7`, Empty box
`F8`, **Call options** Single/Multi-instance, **Change instance**; anything else is described in words and marked
⟦unverified⟧ (pin→pin gesture, signal take-over on insertion, removing a negation, LAD gestures). For an F-block the
last step is to compile the safety program and check the F-signature (F-CPU password / Safety Administration). In the
UI a "TIA steps" panel below the checks with a **copy** button (markdown).
```
python check.py --procedure U003            # prints the procedure as markdown
curl -s http://localhost:8765/api/edits/U003/procedure
```

## Show as LAD
Read-only. A network made only of &, >=1, negations and = → `as_lad {elements, rungs, drawing}` in `/api/network`;
a "Show as LAD" button (`&lad=1`). & = series, >=1 = parallel branches, negated operand = NC contact, negated result
= NOT; each assignment is its own rung from the power rail (shared parts are repeated).

## Upload and Check
**Upload** — `POST /api/edits/<id>/upload` (only **Approved** and a non-F change; F-block, another state, missing
`tia`, another Upload/Check running → **409**). **Route (round 11):** Upload goes **through SimaticML** (see [Upload
through SimaticML](#upload-through-simaticml)) whenever SimaticML writes every member — a documents import re-reads every
network of the block and fails on what TIA does not parse back from its own export (D16: an absolute DB address `DBx.DBW`
in another network; D1: a repeated MLC id in the `.s7res`), while SimaticML keeps the other networks byte for byte. A block
whose SimaticML preparation (export, *Edit the SimaticML*) fails goes through documents instead, before anything of it is
written (the message says "through documents: <block> (SimaticML: <why>)"). Documents are used when SimaticML cannot write
a member (what it refuses, see below) or with the TIA setting `upload: "documents"`. SimaticML is the only way — refused
before any write when it cannot write a member — for an **OB** (documents lose the event class, number and parameters), a
block with **GRAPH** — itself or a static multi-instance whose type is exported as SimaticML with
`<ProgrammingLanguage>GRAPH` —, a **new network** (the documents import splits it) and a **nested OR** (D15: a branch that
opens inside a parallel branch and closes where that branch closes, e.g. A ∧ (B ∨ C∧D) ∨ E — "Creation of OR gate failed
with END_RUNG"). `GET /api/edits/<id>` shows `upload_via`. A **group member** is
uploaded only with its group (409 otherwise — one member alone leaves the block half changed). When an Upload fails,
the documents of the attempt are kept in `<--data>\<project>\upload-failed\<id>-<time>\` (the message names the folder).
When the export check cannot find a change (e.g. TIA took a new network only as two networks), a person records the
result by hand on a Signed edit ("Record a check by hand…": ✓ Match → `POST /api/edits/<id>/state {state: "Checked", reason}`,
also over a MISMATCH; ✗ Mismatch → `POST /api/check` with the note). The server starts
TIAC_Writer (MCP over stdio, `mcp_client.py`) and:
1. `GetPortals {}` → `Connect {portalId}` (the instance attached in the status, otherwise the only running one). No
   instance → `ok: false` "TIA Portal is not running" and **no `Connect`** (Upload never starts TIA Portal); several
   instances and none attached → `ok: false` "More than one TIA Portal instance…"; nothing else is done,
2. `ResolveObjectPath {softwarePath, name: block, kind: "block"}` → `groupPath` (skipped when `tia.groupPath` is set),
3. `ExportBlocksAsDocuments {softwarePath, exportPath: <temp>, regexName: "^block$", preservePath: false}`,
4. replaces the network in `.s7dcl` (`s7dcl_write.py`): the network by **title** (otherwise number); safeguards: a block
   with `S7_Safety` is never rewritten, the network language must match, the network in the project must still match
   the proposal's "before" by content (otherwise "changed in the project since the proposal" — propose again from a
   fresh snapshot), the text after replacement is parsed again and must match the proposal by content (otherwise stop
   before import); `S7_Templates` texts are copied from the exported block, a template the block has no example of is
   written only for a comparison or TON (other instructions: stop, make it by hand); a title / comment-only edit leaves
   the network text as it is; BOM and CRLF are kept. Rungs are written in the order of TIA's own export (D17a: after a
   main rung the branches closing into it left to right, then those opening from it right to left, each with its own
   branches — TIA refuses a branch far from its rung, "does not comply with the rules for LAD"). `title_after` /
   `comment_after` go into the documents (D17b: a new MLC id in the network's attribute block and its record in the
   `.s7res`, in the order of the uses; the old record goes when nothing uses it). Documents whose `.s7res` repeats an MLC
   id are not imported (D1: TIA refuses its own export as corrupted data) — the message offers SimaticML,
   A block with an **absolute DB access** (`%DB1.DBW2`) in any network never goes through documents (P15: TIA does not
   parse its own export of it back — "expecting DBANY_ABSOLUTE_ADDRESS_IDENTIFIER" —, and the restore would fail the same
   way); the message offers SimaticML,
5. `PreviewImport {softwarePath, importPath, kind: "block", groupPath}` (the text is stored in the record as `preview`),
6. `SaveProject {}` — once per Upload, right before the first import (D4: a TIA crash during the import or the compile
   then loses nothing of before the Upload; turned off by the TIA setting `save: "no"`, UI *save the project before
   Upload*). When it fails, nothing is written,
7. `ImportFromDocuments {softwarePath, groupPath, importPath, fileNameWithoutExtension: block, importOption: "Override",
   expectedContentHash}` — the `contentHash` of the block's item in the `ExportBlocksAsDocuments` answer (M5; the Writer
   refuses with `state_changed` when the block changed since, then nothing is restored); left out when the Writer gives none,
8. `CompileBlock {softwarePath, path: "Group/Block"}` — an imported block is inconsistent until it compiles, and TIA
   exports no inconsistent block (`SetNetworkText`, the Check and the next Upload would find nothing; seen on a real project).
   A block the Writer reports as "still inconsistent after the compile" counts as failed (the structured count
   `meta.stillInconsistent` / the list `stillInconsistent` first, the message only when they are missing — M3). When
   `CompileBlock` fails, **`CompileBlock {path: "Group"}` of its block group** follows (D23 / P1: a block that compiles only
   together with the blocks of its group, e.g. an FB whose instance a GRAPH FB of the same group uses) — only when the
   newest export has **no F-block in that group** (subgroups included; unknown = F) and never with `allowFailsafe` (the
   Writer refuses a group with an F-block, too); step `CompileBlock (group <Group>)`. When that fails as well and the PLC
   of the newest export has **no F-blocks**, `CompileSoftware {softwarePath}` follows (D20b; it fails, too, when its "still
   inconsistent" warning names the block — Openness V21 has no rebuild all). With F-blocks the editor never compiles the
   whole software — it would compile the safety program, which stays with the operator.

**Before the first write** (P15) steps 2–5 (or their SimaticML counterparts) run for **every block** of the Upload; only
then `SaveProject` and the first import. A block that cannot be prepared — TIA exports it only after a compile and it
does not compile (block, its group, `CompileSoftware` as above), the network changed in TIA since the proposal, a
repeated MLC id, an absolute DB access on the documents way, what SimaticML refuses without a documents fallback — refuses
the whole Upload with **409** "Upload refused before any write — NOTHING WAS WRITTEN. <block> cannot be written: …"; nothing
is recorded on the edits (the compile of an inconsistent block before its export is the only thing that may have run).
With compile (the default) a block after the first import is exported and prepared **again** right before its import (an
earlier import may change its calls or consistency, P2 24. 11.); without compile (D12) the exports taken before the first
import are the ones imported (P2 27. 11.: after the import of the first block TIA no longer exports the blocks that use
it), and a block after the first import goes without `expectedContentHash` (the Writer's check would refuse a block that
is inconsistent now).

Several edits of one block (a group) are applied to **one** export of the block and imported and compiled **once** (P2:
interface → new networks → changes; the blocks in the order of their first member, so a block with an interface edit
comes before the blocks that call it; HMI members after all blocks). New networks of one block are inserted from the
highest `after_nw` down (D11: every `after_nw` counts the networks of the same export, so an insertion never moves the
place of one still to come); two after the same network keep the group order; a changed network without a title is
found by its export number shifted by the new networks inserted above it. Only the network texts need a compile each
(`SetNetworkText` imports the block again).

**After a failure past the first import** (E8 / D10b): first `GetPortals` — when the Writer died or the TIA Portal
instance is gone, the result starts with **"TIA PORTAL MAY HAVE CRASHED"** and nothing is restored (D4). Otherwise every
block already imported gets its export from before the write back (`Restore: ImportFromDocuments` with the exported
documents, or `Restore: ImportXmlBlock`) and is compiled as above (`Restore: CompileBlock` → `Restore: CompileBlock (group
…)` → `Restore: CompileSoftware`).
A block that cannot be restored or does not compile afterwards → the message starts with **"BLOCK INCONSISTENT: <blocks>
— DO NOT SAVE THE PROJECT; run Rebuild all in TIA"** (or close TIA without saving: the project was saved right before the
import). The edits stay Approved. Both cases mark the project **unsafe to save** (`unsafe_to_save` in `state.json`,
`tia_unsafe` in `GET /api/edits/<id>`): every further Upload is refused with 409 (checked again under the Upload lock) until
the operator confirms that TIA was fixed — UI *TIA is fixed — allow Uploads* in the TIA settings, `POST
/api/state/tia/fixed?project=` (saving the TIA settings does not confirm it) — otherwise the next Upload's SaveProject
would save the broken block. The marked blocks are kept as `unsafe_blocks`. **P3:** an Upload refused by the mark first
checks those blocks in TIA (`ResolveObjectPath` + `GetBlockInfo` `isConsistent`, read only, skipped while another
Upload / Check holds the lock) and adds "CHECKED IN TIA NOW: the marked block(s) … are consistent" (or "still
INCONSISTENT: …" / "not known: …") to the 409; the result is kept as `unsafe_check` (`tia_unsafe_check {time, blocks}` in
`GET /api/edits/<id>`, shown next to *TIA is fixed* in the UI) and goes into the `unsafe_fixed` entry of the
confirmation as `check`. The editor never clears the mark by itself — consistent blocks do not prove that nothing broken
is left unsaved in TIA; the operator confirms. The HMI Upload checks the mark again under the Upload lock, too (M4).

**Every failed Upload says what is in TIA now** (D22), at the start of the message (after "TIA PORTAL MAY HAVE CRASHED …"
or "BLOCK INCONSISTENT …" when one of those applies): **`NOTHING WAS WRITTEN.`** (no import happened), **`NOTHING REMAINS
WRITTEN: <blocks> imported, then restored from the export before the write.`**, or **`WRITTEN PARTIALLY: <block>
(<edit ids>) — not back as before in TIA (changed or inconsistent); restored: <blocks>.`**. HMI members of a group whose
PLC part stopped get "NOTHING WAS WRITTEN for this member" in `results`.

**Upload without compile** (D12) — body `{"compile": false}` on `/api/edits/<id>/upload` or `/api/groups/<id>/upload`
(UI *Upload without compile*): for blocks whose `CompileBlock` fails after any re-import. Always through SimaticML (the
documents way needs a compiled block for the network texts); no `CompileBlock`, no `CompileSoftware`. The edits go
**Signed** with the history note "not compiled — waiting for Rebuild all"; the message says NOT COMPILED. The Check can
export the block only after Rebuild all in TIA.

Other kinds: step 4 is *Add interface members in .s7dcl* (interface; a member comment as `{ S7_MLC := "…" }` above the
member and its record in the `.s7res`, as TIA exports it) or *Insert the network in .s7dcl* (new network,
only through `insert_network` when called directly — Upload sends a new network through SimaticML);
a network edit with `title_after` / `comment_after` get a step `SetNetworkText` after the compile, followed by a second `CompileBlock` (it imports the block again; see
[Edit kinds and groups](#edit-kinds-and-groups)).

Result → `edit.writes` = `[{time, tool: "TIAC_Writer", steps: [{step, ok, message}], ok, message, preview?}]`; on
success Signed with `by: "TIAC_Writer"`. Response `200 {ok, message, write, edit}` — also on a connection error
(`ok: false`, message "TIA is busy or the Writer/Reader cannot be started: …", the state does not change).
**No SaveProject after the write** — the change is in the open TIA project; saving it is up to the user (the SaveProject
before the first import saves the project as it was before the Upload).

**Check** — `POST /api/edits/<id>/check` (only **Signed**, `tia` required, otherwise 409). TIAC_Reader
`export_to_folder {pathPrefixes: ["<PLC>/Blocks/<Group>/<block>"], include: ["blocks"], formats: ["documents"], plcName}`
(PLC and group from the block's existing export in the editor's export root, `tia.groupPath` overrides them;
`complete: false` → repeated with `runId` + `nextOffset`). The new export folder = the timestamp from the response that
appeared in the export root, otherwise the newest new folder of the project after the call. Then the export check
(`check-export` on that export) → match = **Checked** (`by: "TIAC_Reader"`), mismatch = stays Signed and the check is
recorded as a mismatch. Also recorded in `edit.writes` (`tool: "TIAC_Reader"`). Response
`{ok, match, export_ts, message, write, edit}`. **The Reader must export into the same export root the editor runs on**
(the editor's `--export-root` = the Reader's export root).
```
python check.py --check U003      # CHECKED|MISMATCH|ERROR <id> · state … · export <ts> · message ; exit 0 / 1 / 2
```
**Lock:** one Upload / Check at a time (the second one gets 409). Timeout of one tool call: `--mcp-timeout` (300 s).

### Upload through SimaticML
Used by default whenever it writes every member (`upload_via: "SimaticML (preferred: …)"`, a block it cannot prepare
falls back to documents); always for an OB, a GRAPH block or a block with a GRAPH multi-instance, a new network, a nested
OR, and for every Upload when the TIA settings have `"upload": "xml"` (UI *Upload through: always SimaticML*). A group
goes this way as a whole when any member needs it. `GET /api/edits/<id>` shows `upload_via: "SimaticML (<reason>)"`.
Steps, one import per block (a group: interface → new networks → changes, applied to one export):
1. `GetPortals` → `Connect` → `ResolveObjectPath` (unless `tia.groupPath`), as above,
2. `ExportXmlBlock {softwarePath, blockPath, exportPath, preservePath: false}` (refused as inconsistent or no file: the
   block is compiled as in step 8 above and exported again; when it still does not export, the Upload is refused — no
   fallback to documents, which would not export it either); the returned `contentHash` is kept,
3. *Edit the SimaticML* (`simaticml.py`): interface members go into the `Interface/v5` sections (comment and start
   value; a duplicate name or a missing section stops), a new network becomes a new `SW.Blocks.CompileUnit` after
   network *n* (its `after_title` must still match), a changed network gets a new `FlgNet` v5 only when its logic
   changed — the network in the export must still equal the proposal's "before" (compared as a graph of parts, operands
   and wires, UIds ignored). Titles and comments are written into `MultilingualText` with the culture of the export.
   Everything else stays byte for byte (BOM, CRLF, IDs; new IDs continue after the highest one). An F-block is refused,
4. `ImportXmlBlock {softwarePath, groupPath, importPath, expectedContentHash}` — the Writer refuses (`state_changed`)
   when the block changed since the export; then nothing is restored,
5. `CompileBlock`; for an OB also `GetBlockInfo` — Number, SecondaryType (event class) and, for a cyclic interrupt,
   CyclicTime must equal the export.

SaveProject, the compile with its CompileSoftware fallback, the crash check and the restore are the same as for documents
(see above).

**E8 — restore:** when the import, the compile or the OB check fails, every block already imported gets its original
export back (`Restore: ImportXmlBlock` → `Restore: CompileBlock`) — **without `expectedContentHash`** (the Writer returns no hash after an import; the step says "UNPROTECTED" and the message "WITHOUT a content-hash check": a change made in TIA meanwhile is overwritten). The edits stay **Approved**; the
message has the reason, the Writer's `errorDetail` (when present) and "restored from the export before the write" — or
"NOT RESTORED …" with the path of the original export. Files: `work/export/<block>/<block>.xml` and
`work/import/<block>.xml`, kept in `upload-failed\` after a failure. The record has `via: "SimaticML"` and, for a group,
`edits`.

**What the XML way writes:** LAD and FBD — NO/NC contacts, P/N contacts, coils incl. S/R, P_TRIG/N_TRIG, series and
parallel branches (a join = `O` with `Card`), FBD &, >=1, X with negated inputs; comparisons (==, <>, <, <=, >, >=),
MOVE, ADD/SUB/MUL/DIV, INC, IN_RANGE/OUT_RANGE, TON/TOF/TP (multi- and single-instance), FB and FC calls with
parameters (their `CallInfo` is taken from the export, otherwise from the callee's interface; every parameter the
proposal leaves empty gets an `OpenCon` wire, as in TIA's export — without it TIA refuses "The connection with the name
'n' is not connected"). Operands: `#local`, `"global"`, members, array indexes, literal and typed constants, and a
hardware identifier (`"Device~Module"`, e.g. the `LADDR` of a drive) as `<Access Scope="GlobalConstant"><Constant
Name="…"/>`, the way TIA exports it (P7; a user constant of a tag table reads like a tag in the documents and is not
recognised).

**Scripts that edit an export themselves** (`simaticml.edit_block`): write the result with `simaticml.write(path, text,
bom=True)` — bytes, never `open(…, 'w')`: text mode turns the export's CR LF into CR CR LF and every multi-line network
comment of the block gets empty lines after the import (P4). The parts need no reordering afterwards (the old session
helper `fixflow`): `flgnet` already writes them in the order of the current flow.

**Order in the FlgNet** = TIA's own export order (checked against the untouched networks of real V21 exports): the parts
follow the current flow — depth first from the ends of the rungs (coils, boxes, in model order), each part after the
parts feeding its inputs in pin order (so an `O` comes after its branches and before what it feeds); the power rail's
connections in the order this walk meets them (a call's EN before the contacts feeding its pins); Access UIds in the
order of the parts, then the parts, the OpenCons, the wires (power rail, then per part its inputs and its outputs; a P/N
contact's edge bit before its operand); a branching wire's targets in the order of the parts. TIA refuses parts against
the flow ("The elements must be sorted according to the current flow") and a power rail in another sequence ("… must be
located in the same sequence"); it accepts other wire orders. **Refused before any write** (409, `upload_note` in the detail,
"make the change by hand"; D10c: every network edit the SimaticML way cannot write also gets a warning in
`GET /api/edits/<id>` — so in `propose_edit` / `get_edit` — even when it goes through documents alone, because a group
with a new network or an Upload without compile sends it that way): RET, NOT, negated coils, P/N coils, negated boxes or outputs, other instructions (counters,
SR/RS, CONV, …), absolute addresses (`%I0.0`) and slices. Not yet verified against a live TIA V21: the shapes of
OutRange, TOF, NBox, FBD & / X, a literal array index, `Version` on IEC member types (`TON_TIME`).

**TIA settings per project** (in `state.json` next to `edits`): `"tia": {"softwarePath": "PLC_1", "plcName": "PLC_1",
"groupPath": "Conveyor", "upload": "xml", "save": "no"}` (`groupPath`, `upload` and `save` — no SaveProject before the
first import — are optional — otherwise the Writer resolves the
group, and Upload goes through SimaticML where it can, documents otherwise; `upload`: `auto` (default), `xml` = always
SimaticML, `documents` = documents except where they fail — OB, GRAPH, new network, nested OR). Set through
`PUT /api/state/tia?project=` or in the UI in the collapsible TIA settings on a change. Without it the buttons are greyed
out and the API returns 409 with a hint.

**Where the server takes the Writer and the Reader from:** `--mcp-json` (default `.mcp.json`, only read) — keys
`BTIA_Writer` or `TIAC_Writer`, and `BTIA_Reader` or `tia-portal` — the first one found wins (command, args, `env`); overridden by `--writer-cmd "…"` / `--reader-cmd "…"` (the
whole command as text, paths with spaces in quotes).

**UI:** in the change header **Upload →** (Approved, non-F; for an F-block a note instead that the change is made by
hand following the TIA steps), **Check →** (Signed); while running the buttons are locked with progress text next to
them; the result is in the "Upload / Check (Writer, Reader)" panel with the steps (a failed step in red with its
message), an error also as a warning at the top (the page does not break). A "States: …" line shows the six states
with the current one highlighted.

### Demo mode
A server whose Writer or Reader runs `tests\fake_mcp.py` (or that is started with `--demo`) is a **demo instance**:
- every page shows a striped banner "DEMO — fake TIA, nothing is written to a real project", the status bar says
  `attached (fake)` / `configured (fake)`, and `GET /api/tia/status` returns `demo: true`;
- `POST /api/projects {source: "exports", path}` with a path **outside** the default `--export-root` → **409**
  "demo instance: start the editor without fake Writer/Reader for real projects" (`force: true` in the body overrides
  it — API only, the UI does not offer it);
- Upload and Check of an edit whose project lives outside the default export root → the same 409.

Start the editor for a real project without fake commands; a demo instance and a real one can run side by side on
different ports.

**Fake servers (tests and demo, no TIA):** `tests\fake_mcp.py writer|reader` — MCP over stdio, only the tools above (and the HMI tools, see [HMI screens](#hmi-screens-wincc-unified)).
The "TIA project" = the `--state` folder (default `%TEMP%\tiac_fake_tia`): the Writer exports the block from there
(before the first import from `--sample`, default the `20261012-120000` sample blocks), an import writes the documents
into `--state` and a line into `<state>\imports.jsonl`; the Reader `--export-root <root> --project <p>` creates a new
folder `<root>\<p>\<YYYYMMDD-HHMMSS>\<PLC>\Blocks\…` with the block from `--state`. `--multi-instances` = two TIA
instances (Connect without `portalId` returns an error), `--no-portal` = TIA Portal is not running, `--slow S` =
delayed responses. The TIA side (`GetPortals`, `Connect`, `GetProject`, `GetDevices`, `GetProjectTree`,
`GetSoftwareTree`, `GetState`, `OpenTiaProject`, `CloseProject`, Reader `get_project_status` and `export_to_folder`
of the whole PLC in 2 chunks) answers with made-up JSON shapes; every call is logged to `<state>\calls.jsonl`.
```
rem demo: export root = a COPY of the samples (the fake Reader adds export folders to it)
robocopy tests\samples data\export-demo /E
python server.py --port 8765 --export-root "data\export-demo" --data "data\editor" --writer-cmd "python tests\fake_mcp.py writer" --reader-cmd "python tests\fake_mcp.py reader --export-root data\export-demo --project Demo_Line"
```
⚠ The fake Reader writes new export folders into its `--export-root`; if that were `tests\samples`, a newest export
of the block would appear there and the tests (which expect `TS1`/`TS2` to be the newest export) would fail — hence
a copy of the samples outside the repository.

**Serialization** (`s7dcl_write.py`): `network_text(model)` → the network body (LAD: rungs 1:1, `wire#wN`,
`Contact`/`I_Contact`/`P_Contact`, `XX_Contact` + `S7_Templates`, coils, `NOT Coil`, calls `"Inst"(…)` /
`#inst.TON(…)` / `"FC"(…)` / instructions `Move(…)` with lower-case pins; FBD: a chain of boxes by the 1st input, taps
`wire#wN` in the rung or `END_RUNG wire#wN`, `NOT` before a box = negated 1st input, `pin := NOT x`, F-block call
attributes). `replace_network(text, n, new_text)` swaps only the body of the n-th `NETWORK … END_NETWORK`. Test
`tests\test_s7dcl_write.py`: `parse(serialize(parse(x)))` = content match on **all** sample networks (LAD and FBD),
and replacing a network with itself gives a block the parser reads the same (FB_Conveyor NW4 character by character).

**⟦Not verified against a live TIA Portal⟧ (everything above runs only against the fake servers):**
- the shape of the Reader's `export_to_folder` response (folder keys, `complete`, `runId`, `nextOffset`) — parsed
  tolerantly, the fallback is the new folder in the export root;
- the shape of the `ResolveObjectPath` response (JSON `path` / plain text) and whether `ExportBlocksAsDocuments` puts
  the files directly into `exportPath`;
- the behaviour of `ImportFromDocuments` Override on an existing block (instance DB, interface, network numbers,
  comments), whether TIA renumbers networks or changes the `MLC_x` titles after import;
- `.s7dcl` encoding from the Writer (BOM, CRLF) — both are kept as received;
- serialization: order of call pins (inputs, then outputs), the shape of `P_Contact`/`N_Contact`, `ReturnTrue()`, a negated call output
  `Q => NOT x`, an empty FBD rung without an operand;
- F-blocks have no Upload (409 + the `S7_Safety` safeguard in the export) — nothing here changes the F-signature;
  this holds for every kind of edit and for groups;
- interface members written as `name : Type := start;` before `END_VAR` and a new network as `{ S7_Language := "…" }
  NETWORK … END_NETWORK` — that TIA imports them (and keeps the other networks' numbers and texts) is not verified;
  member comments are not written at all;
- `SetNetworkText` (title / comment after the import) is only driven against the fake Writer; its answer and whether
  a culture (`en-US`…) must be given in a multilingual project are not verified; `Ctrl+R` for *Insert network* is not
  verified in the V21 help;
- `Connect` without `portalId` may **start** TIA Portal when no instance is running (per the Writer's tool description)
  — the editor therefore always calls `GetPortals` first and `Connect` only with a `portalId`.
- home page / snapshots: the answer shapes of `GetPortals`, `GetProject`, `GetProjectTree`, `GetDevices`,
  `OpenTiaProject`, `get_project_status` and of a whole-PLC `export_to_folder` are only guessed (parsed tolerantly:
  `portalId`, `projectPath`/`path`/`name`, `softwarePath` anywhere in the JSON); how long `OpenTiaProject` takes when it
  has to start TIA (timeout 30 min); that the Reader's folder name equals the TIA project name.

## Changelog and versions
The project page (`?project=<name>`) has the tabs **Blocks**, **Changelog** and **Versions**; the home page card links
to the changelog. Nothing new is stored: both are computed from `state.json`, the export folders and the jobs of the
running server.

**Changelog** — `GET /api/projects/<name>/changelog[?since=&until=&state=&block=&format=md]` → `{project, items}`,
oldest first. An item: `{time, kind, edit?, block, nw, title, by, summary, block_kind?, block_number?, state?}`.

| kind | from | by | summary |
|---|---|---|---|
| `proposed` | edit `time`, `author` | the author | the note |
| `state` | each `history` entry after the first | `by` of the entry | `Approved → Signed` |
| `upload` / `write` | `writes` (a Reader write that ran an export check is left out — its check is the item) | the tool | `✓`/`✗` + message |
| `check` | `checks` | `TIAC_Reader` (Check) or `export check` | `match`/`MISMATCH · export <ts> · note` |
| `snapshot` | export folders; snapshot jobs of this server run (a failed one too) | `TIAC_Reader` when a job or a check names the export | `snapshot: full export, N blocks (job J001)` / `partial export: <blocks> (Check U001)` |

`since` / `until` take `YYYY-MM-DD[THH:MM:SS]` or `YYYYMMDD-HHMMSS`; `until` is inclusive at its precision (`until=2026-10-12`
= the whole day). `state` / `block` keep the items of edits in that **current** state / of that block (snapshots drop
out). Within one second the items follow the causal order (a write, then the state it set; an export, then its check).
`format=md` → `text/markdown`: a table per day `| Time | Event | Block · network | By | Details |`, the block column of
an edit is `FB10 "FB_Conveyor" · NW 1: <title>` (the header of the TIA steps), so a reader can find it in TIA Portal.
UI: filters by state and block, **Copy as Markdown** (copies the filtered list).

**Snapshots** — `GET /api/projects/<name>/snapshots` → `{project, snapshots: [{ts, time, block_count, full, blocks?}]}`
newest first. `full` = the export has a `<PLC>\Tags` folder (a snapshot exports blocks and tag tables, a Check only
the block); a partial export lists its `blocks`.

**Compare** — `GET /api/projects/<name>/compare?from=<ts>&to=<ts>[&block=]` → `{project, from, to, blocks: [{block,
status: added|removed|changed, from_ts, to_ts, kind, number, notes, networks: [{nw_from, nw_to, title, language,
status: added|removed|changed|moved, notes, diffs, matches}]}]}`.
- The project at a snapshot = the newest **full** export up to it plus the partial exports after it; a block missing
  from a full export was removed. `from_ts` / `to_ts` = the export the block's copy comes from (use it as `ts` in
  `/api/network`). Byte-equal `.s7dcl` + `.s7res` = unchanged.
- Networks are paired by a title unique in both versions, then by equal content, then by number. Content = the export
  check comparison (`diff.content_match` for LAD, `fbd.content_match` for FBD, text for other languages), with
  "before/after" wording. A changed title or comment makes a network `changed`; a pair with another number is `moved`
  (note "the network moved: NW 1 → NW 2").
- Block notes: interface variables added / removed / with another type, block attributes, or "the export text differs
  outside the networks".
- `matches` = edits of the block (same title or number) whose "after" model equals the network in `to` by content —
  the link between the changelog and the versions.

UI (**Versions**): From / To (default: the second newest → the newest snapshot), the changed blocks with their
networks (differences, notes, *matches edit Uxxx* link to the edit), a click on a network → **Difference**: both
networks from `/api/network?ts=` and `POST /api/layout {before, after, align: true}`, drawn as an edit (added green,
changed orange, deleted red); an added / removed network is drawn whole in green / red. Screenshots:
`tests\screenshots\project_changelog.png`, `project_versions.png`.

**Compare exports** — `GET /api/compare-exports?a=&b=[&project=&block=][&detail=1:1,3:4]` (MCP `compare_exports`).
A / B = full path of a `.s7dcl` inside an export root (default root or a registered project; anything else answers 404; its `.s7res` beside it) or a snapshot timestamp together with `project` and `block`.
→ `{summary: {same, changed, added, removed, networks_a, networks_b}, networks: [{nw_a, nw_b, title, language, status,
code_changed, title_change?, comment_change?, lines? (added / removed), diff? (only for pairs named in detail)}],
truncated, notes}`; the list holds only non-same networks (max 200), a diff is cut at 200 lines.
- The code of each network has `MLC_…` ids masked and is paired with `difflib.SequenceMatcher` (equal runs 1:1, a
  replaced run by position, the rest added / removed). Titles and comments are resolved from the `.s7res` and compared
  apart, so a text change shows although the masked code is equal (`code_changed: false`). A moved network is
  reported as removed + added. `detail` = `A number:B number` pairs. UI: project tab **Compare**.

## HMI screens (WinCC Unified)
The editor shows the screens of a **WinCC Unified** HMI and lets you propose a changed or a new screen as an edit of
kind `hmi_screen`, with the same states, tree, groups and checks as a network edit.

**Data.** The Reader's `export_hmi_to_folder` dumps the HMI into the snapshot folder:
`<project>\<ts>\<HMI>\Screens\…\<screen>.json` (screen attributes + `screenItems[]`; every item has `$type` = the
Openness class such as `HmiIOField`, lower-camel attributes `name, left, top, width, height, visible, backColor,
foreColor, borderColor, text` (multilingual: `{items: [{language, text}]}`), `font {name, size, weight}`,
`dynamizations [{propertyName, tag, useIndirectAddressing}]`, `eventHandlers [{eventType, script {scriptCode}}]`),
`Tags\…\<table>.json` (`tags [{name, dataType, connection, plcTag}]`), `alarms.json`, `connections.json`, and
`<ts>\manifest-hmi.jsonl` (one line per item: `{kind, path, file, bytes, count, error?}`). The editor walks the folder
(an HMI = a child folder of the snapshot with `Screens\`); the manifest is not needed. A snapshot calls
`export_hmi_to_folder` after the PLC export with `runId` = the snapshot's timestamp (same folder, chunked like the PLC
export) when the project tree mentions an HMI; its failure is a `warnings` entry of the job, the PLC snapshot stands.

**Screen model** (`hmi.py`, tolerant: an unknown class is a generic box with its name, a missing attribute gets a
default):
```
{name, width, height, background,                       // colors as CSS "#rrggbb" / "#rrggbbaa" (Openness "#AARRGGBB")
 items: [{name, type, left, top, width, height,         // type = $type without "Hmi" (HmiToggleSwitch -> Switch)
          text?, colors?: {backColor, foreColor, borderColor, lineColor, …}, font?: {name, size, weight},
          bindings: [{property, tag, indirect?}], events?: [{event, script}], visible?}]}
```
Texts: the `en-US` translation (else the first one) without rich-text markup — one language only; a line break
(`<br/>`, `<br />`, `<br>`) is `\n`, and the export check reads `<br/>` in a proposal as `\n` too.

| API | Returns / does |
|---|---|
| `GET /api/hmi/screens?project=[&export_ts=][&hmi=]` | `{project, export_ts, hmi, hmis, screens: [{name, width, height, background, items}], tags: [{name, type, plc_tag, connection, table}], errors}` — the newest HMI export (or the given one) |
| `GET /api/hmi/screen?project=&screen=[&export_ts=][&hmi=]` | the screen model + `project, export_ts, hmi`; 404 when the screen is not there |
| `GET /api/hmi/presets` | `{presets: [{key, name, description}], params}` |
| `POST /api/hmi/preset` `{project, preset, screen?, params?}` | the screen model of a preset (saves nothing; the dialog preview) |

**Pages.** The project page has an **HMI** tab (screens, HMI tags, *New screen from preset*); `?project=&screen=` draws
a screen in a scaled frame (absolutely placed boxes in the screen's own colors and fonts; an IO field shows its tag)
and shows the properties of the clicked item (type, geometry, text, colors, font, tag bindings, events by name);
*Propose change* creates an `hmi_screen` edit of it. `screenshot.py` works for these URLs too.

**Edit `hmi_screen`.** `POST /api/edits {project, round, kind: "hmi_screen", screen, new?, hmi?, after? | preset + params?}`:
`new: false` = a change of an exported screen (`after` defaults to the export), `new: true` = a screen the export does
not have (`after` or a preset is required). Stored: `hmi, screen, new, block` (= the HMI name), `title` (= the screen),
`nw: null`, `before {export_ts, screen}` (the exported screen model, `null` for a new one), `after` (screen model).
`POST /api/edits/<id>/after {after}` replaces the model (only in Proposal). Validation: the shape and **unique item
names** are checked at the boundary (400); rule errors that do not block saving: an item outside the screen (error), a
binding to a tag that is neither an HMI tag nor a PLC tag of the export (warning). `GET /api/edits/<id>` adds
`screen_diff {added, deleted, changed: {item: [{attr, before, after}]}, screen: [...]}` (items paired by name;
attributes `type, left, top, width, height, text, colors.*, font.*, binding <property>`), `ghosts` (deleted items) and
`upload_note` (why Upload cannot write it).

**Designer** (`?edit=<id>&edit_mode=1`): the screen on an 8 px grid, a palette (Text, Rectangle, Line, Button, IOField,
Switch, Bar, Gauge, AlarmControl, ScreenWindow — click, then click the screen), moving by dragging and resizing by the
corner handles (snapped to 8 px), item properties (name, text, geometry, font size, colors, tag bindings with
suggestions from the HMI tags and the PLC tag tables), Delete, Ctrl+Z / Ctrl+Y, Esc, *Save proposal*. Added / changed /
deleted items are outlined green / orange / red (a new screen is not marked); the edit page shows the same and a table
of the attribute changes.

**Presets** (`hmi.PRESETS`, parametrized by `params {machine, tags: [names], width (1280), height (800), screens
(navigation bar, default Overview, Alarms, Manual, Settings)}`; a tag's type comes from the HMI / PLC tag tables):
`machine_overview` (header with the machine name and a state text, label + IO field per value, a lamp per Bool tag,
navigation bar), `alarm_page` (header, an alarm control over the screen, navigation), `manual_control` (a row per tag:
label, switch for a Bool tag or IO field, Start / Stop buttons), `settings` (label + IO field per parameter, Save /
Cancel). *New screen from preset* on the HMI tab: preset, screen name, machine, tags → a preview → an edit with
`new: true`.

**Export check** (`Check export`, `run_check`): the screen in the newest HMI export (or `export_ts`) must have every
item of the proposal by name with the same type, geometry (±1 px), text and tag bindings, and no other items; colors,
fonts and events are not compared.

**TIA steps:** open (or *Add new screen* ⟦unverified⟧ and rename) the screen, delete / change / insert items with
position, size, text, colors and *dynamization <property> → tag* ⟦unverified⟧ (Properties → Dynamization → Tag),
compile the HMI ⟦unverified⟧. The menu and task card names are not from the TIA V21 help.

**Upload** (Approved, `POST /api/edits/<id>/upload`): GetPortals, Connect, then the Writer calls (all with
`softwarePath: <HMI>, screenName`): `DeleteHmiScreenItems {names: "a;b"}` for deleted items, `CreateHmiScreenItems
{items: [{type, name, left, top, width, height, text?, properties: {BackColor, Font.Size, Visible: "false", …},
dynamizations: {<property>: tag | {tag, indirect: true}}, events: {<event>: script}}], culture: en-US}` for new items
(palette `Switch` = `ToggleSwitch`), and per changed attribute of the screen or of an existing item
`SetHmiItemAttribute {itemName ('' = the screen), attribute (Left, Top, Width, Height, Visible, Text with culture en-US,
BackColor/ForeColor/… as "#AARRGGBB", Font.Size/Font.Name/Font.Weight), value}`, `SetHmiItemDynamization {property,
dynamization}` (a new binding) or `SetHmiDynamizationTag {property, tag}` (another tag of a binding). A text keeps its
`\n` — the Writer (≥ `6bdf962`) turns it into Unified markup. **Every call runs first as a dry run** (`dryRun: true`);
the first one the Writer refuses (an error, a batch item that failed its check, or a warning that a tag is no HMI
tag — `SetHmiDynamizationTag` only warns) stops the Upload with nothing
written (recorded, state stays Approved). Then the same calls with `dryRun: false` → Signed; a failure after the first
real call says how many were written (a batch call that skipped an item counts as written) (the screen is half changed in TIA, not saved). In a group the dry runs of every
HMI member run **before the PLC part writes anything** (refused → 409 "refused before any write"); the HMI members
are written after the PLC members as before. **What it cannot do — 409 with the reason:** a new screen, a changed
type, a removed binding, color or font (Openness has no "unset"), a deleted item with `;` in its name; those edits are
made by hand following the
TIA steps. **Check** (Signed): the Reader dumps the screens (`export_hmi_to_folder`, `pathPrefixes: ["Screens"]`) into
a new folder of the export root, then the export check → Checked. The HMI `softwarePath` is the HMI folder name of the
dump — not verified against a real Writer.

## MCP server
`mcp_server.py` makes the editor an MCP server for AI agents (Claude Code, Cursor, any MCP client). The client starts
it as a stdio server (JSON-RPC 2.0, one message per line, protocol `2025-06-18`); it talks to an **already running**
editor over the HTTP API above — no second editor process, no state of its own.
```
python mcp_server.py [--server http://localhost:8765] [--heartbeat 15]     # TIAC_EDITOR_URL overrides the default URL
```
Configuration (paths relative to this repository — the client runs the command in its own working folder, so give the
full path of `mcp_server.py` when it starts elsewhere):
```
// Claude Code: .mcp.json in the project folder   ·   Cursor: .cursor/mcp.json
{ "mcpServers": { "bettertia-editor": { "command": "python", "args": ["mcp_server.py", "--server", "http://localhost:8765"] } } }
```
The home page has the same blocks under **Connect an AI agent** with a copy button.

**Presence:** on `initialize` the server registers the client on the editor — `POST /api/ai/clients {id, name, version}`
with `clientInfo.name/version` — and repeats it every `--heartbeat` seconds and on every tool call; on EOF of stdin it
calls `DELETE /api/ai/clients/<id>`. The editor forgets a client after `--ai-timeout` (60 s) without a heartbeat (a
killed client). `GET /api/ai/clients` and `GET /api/tia/status` return `ai: "connected: <name>"` / `"no client"`; the
status bar shows a green **AI: connected (<name>)** chip with the last heartbeat in its tooltip. If the editor is not
running, `initialize` still succeeds and every tool answers with an error that says so.

**Tools** (output = JSON text, `get_changelog` with `format: "md"` = Markdown text, `screenshot` = an `image` content with a base64 PNG plus the page URL as text; an HTTP
error of the editor = `isError: true` with its message):

| Tool | Arguments | Returns / does |
|---|---|---|
| `list_projects` | — | projects (`name, source, latest_export, exports, edits` by state, `tia`) + TIA status (`tia, project, writer, reader, ai`) |
| `list_blocks` | `project`, `export_ts?` | `GET /api/blocks`: blocks of the newest export of each block (or of one export): `block` (file name — use it as `block`), `name`, `kind`, `number`, `language`, `title`, `networks`, `export_ts` |
| `get_network` | `project`, `block`, `nw`, `export_ts?` | `/api/network` without the SVG geometry: `elements`, `rungs`/`wires` (LAD) or `signals` (FBD), `title`, `comment`, `language`, `f`, `as_lad?` |
| `list_edits` | `project?`, `state?` | edit summaries `{id, project, round, block, nw, title, language, f, state, author, time, note, last_check}` |
| `get_edit` | `id` | `edit` (before/after, checks, writes, history), `diff`, `errors`, `warnings`, `next`/`previous`, `checked_allowed`, `tia`, `procedure` (markdown), `url` |
| `propose_edit` | `project`, `round`, `block`, `kind?` + per kind: `nw`, `after?`, `title_after?`, `comment_after?` (network) · `section`, `members` (interface) · `after_nw`, `title`, `after`, `comment?`, `language?` (new_network) · `nw` (delete_network) · `names` (delete_member) · `texts` (texts) · `tags`, `hmi?`, `plc?` (tags, `block` = the tag table); `note?`, `by?` | new edit in state **Proposal** (`POST /api/edits`, author = `by` or the client name) → `{id, state, errors, warnings, url}`; `errors` = the LAD/FBD rules of `/api/layout`, `warnings` include the #operand warning |
| `update_edit` | `id`, `after?`, `note?`, `section?`, `members?`, `title?`, `comment?`, `title_after?`, `comment_after?`, `texts?`, `tags?` | changes a Proposal (a Disapproved edit goes back to Proposal) → `{id, state, errors}` |
| `delete_edit` | `id`, `force?` | `DELETE /api/edits/<id>` (`force: true` = `?force=1`, also an edit written to TIA; only on a person's explicit instruction) |
| `cleanup_edits` | `project?`, `states?`, `group?`, `card?`, `older_than_days?`, `all?`, `dry_run?` (default true), `force?` | `POST /api/cleanup` |
| `create_group` | `edit_ids`, `name?`, `card?`, `card_title?` | `POST /api/groups` → the group + `url` |
| `update_group` | `id`, `name?`, `card?`, `card_title?` | `POST /api/groups/<id>` → the group |
| `list_groups` | `project?`, `card?`, `state?` | `GET /api/groups` |
| `get_group` | `id` | the group (members, state, F note) + `procedure` (markdown of all members) + `url` |
| `run_check` | `id` (`export_ts?`) or `group` | export check (`/api/edits/<id>/check-export`) → `{match, export_ts, nw_export, note, diffs, state}`; a group (`/api/groups/<id>/check-export`, newest export of each block) → `{match, results}` |
| `propose_revert` | `id`, `note?`, `round?`, `by?` | P8 a: `POST /api/edits/<id>/revert` → `{edits: [{id, state, kind, revert_of, group, url}]}` — new Proposal(s) writing back the "before" of an Uploaded / Tested / Tested NOK edit (a group member: the whole group). Approving stays a person's step |
| `propose_adopt` | `id`, `export_ts?`, `note?`, `round?`, `by?` | P8 b: `POST /api/edits/<id>/adopt` → `{id, state, adopt_of, url}` — a new network Proposal with the network as it is in TIA |
| `set_state` | `id` or `group`, `state`, `by?` (default: the client name), `reason?` (Disapproved; Checked by hand; Signed), `version?` (Uploaded, e.g. `V1.4.2`) | `POST /api/edits/<id>/state` or `/api/groups/<id>/state` → `{id, state, version?}`; the transition rules of the editor apply. The AI sets it only on a person's instruction, Uploaded / Tested only on an explicit one. **Never Approved** (M1: a person approves in the editor; the REST API keeps it for the UI); **Signed only with a reason** — after the approved change was written into TIA another way than the editor's Upload (the Writer); the reason goes into the history |
| `get_procedure` | `id` | the TIA steps as markdown text |
| `tia_status` | `refresh?` | `GET /api/tia/status` (`refresh: true` = `POST /api/tia/status`, checks TIA Portal again) |
| `take_snapshot` | `project` | starts a snapshot job → the job record (`id`, `state`…) |
| `get_job` | `id` | the job record (steps, chunks, result, error) |
| `get_changelog` | `project`, `format?` (`json`/`md`), `since?`, `until?` | the project changelog (see [Changelog and versions](#changelog-and-versions)); `md` = the Markdown text |
| `list_snapshots` | `project` | `GET /api/projects/<name>/snapshots` — snapshots newest first, full or partial |
| `compare_snapshots` | `project`, `from`, `to`, `block?` | `GET /api/projects/<name>/compare` — changed blocks → networks with the differences and `matches` (edit ids) |
| `list_screens` | `project`, `export_ts?` | `GET /api/hmi/screens` — the HMI screens and tags |
| `get_screen` | `project`, `screen`, `export_ts?` | `GET /api/hmi/screen` — the screen model |
| `list_presets` | — | `GET /api/hmi/presets` |
| `propose_screen` | `project`, `round`, `screen`, `after?` or `preset` + `params?`, `new?` (default: the export has no such screen), `hmi?`, `note?`, `by?` | an `hmi_screen` edit in Proposal → `{id, state, new, errors, warnings, changes, upload_note, url}` |
| `screenshot` | `edit`, `project`+`screen` or `project`+`block`+`nw`, `width?` (1400), `height?` (900), `theme?` (`dark`/`light`) | PNG through `screenshot.py`; without Chrome/Edge an error with a hint to use `get_network` / `get_edit` |

A typical flow: `list_projects` → `list_blocks` → `get_network` → change `elements`/`rungs` (keep the ids of kept
elements, new ids for new ones) → `propose_edit` → fix `errors` with `update_edit` → a person approves it in the
editor → after writing to TIA Portal and a new export, `run_check`.

**Not offered on purpose:** Upload. Writing a change of a PLC program into the project is a human decision with
consequences on a real machine; a person reviews the diff and clicks. Approving neither: `set_state` refuses Approved. It
changes the state only on a person's instruction (Uploaded and Tested only on an explicit one: they say the change
reached the PLC and was tested on it; Signed only with a reason);
Checked comes by itself from a matching `run_check` (also the editor's own export checks) when the edit is Signed.

## Reading state and taking a screenshot (scripts, AI assistants)
```
curl -s "http://localhost:8765/api/network?project=Demo_Line&block=FB_Conveyor&nw=2"
python screenshot.py --url "http://localhost:8765/?project=Demo_Line&block=FB_Conveyor&nw=2&screenshot=1" --out nw2.png [--width 1400 --height 900] [--light]
```
`screenshot.py` runs `chrome.exe --headless=new --disable-gpu --window-size --screenshot --virtual-time-budget=4000
--force-dark-mode` with a temporary profile (does not collide with a running Chrome); Edge as a fallback. Do not
commit screenshots of real (customer) projects.

**Real mouse clicks** (`tests\test_clicks.py`): headless Chrome through the DevTools protocol (a mini WebSocket client
from the standard library), `Input.dispatchMouseEvent` = a trusted pointerdown/mousedown → pointerup/mouseup → click
sequence on a box's `rect.hit`, "+ input", a palette item and an insertion point — FBD and LAD editor. Note for live
testing through a browser automation extension: when the tab is hidden (`document.visibilityState === "hidden"`), the
**first** click after the page loads may not reach the page at all — the second one does. This is not an app bug.

## `.s7dcl` grammar (as observed in V21 exports)
- Network: `{ S7_Language := "LAD"; S7_NetworkTitle := "MLC_x"; S7_NetworkComment := "MLC_y" }` + `NETWORK … END_NETWORK`;
  attributes may be missing (`{ S7_Language := "LAD" }`). Texts are in `.s7res` (`- id: MLC_x` / `en-US: …`, values
  also in `'…'` and in `|`, `|-`, `|+` blocks).
- `RUNG wire#powerrail … END_RUNG` = a rung from the power rail with an open end; elements in a rung are in series.
- `wire#wN` **inside** a rung = a named node on the main branch. Another rung `RUNG wire#powerrail|wire#wK … END_RUNG wire#wN`
  = a parallel branch from a node (rail / wK) to node wN → **OR in LAD is not an element, it is several rungs into the
  same node** (latch: `Start wire#w1 …` + `RUNG wire#powerrail Motor END_RUNG wire#w1`).
- `RUNG wire#wN … END_RUNG` (no target) = an output branch (further coils/boxes from node wN).
- Several `RUNG wire#powerrail … END_RUNG` in one network = several independent rungs (stacked from the rail in TIA).
- `pin := wire#wN` = a box input fed by a rung that ends with `END_RUNG wire#wN` (in all exports only from the rail).
- `O( … )`, `A( … )` and `RUNG <operand>` appear **only in FBD** networks; LAD does not use them.
- `"RLO=1"` / `"RLO=0"` are **ordinary global tags** (they are in the tag table), not power-flow syntax.
- Timer/instruction with an instance: `#inst.TON( pt := …, et => … )`, `"DB".TP(…)` — IN/Q go through the rung, they
  are not in the arguments; the type is in `{ S7_Templates := "time_type := Time" }`.
- FB call: `"InstDB"( … )` / `#multiinstance( … )` — **the FB name is not in the export**; it is resolved from
  `DATA_BLOCK "InstDB" : "FB"` or from the block interface (`name : Type;`).
- Empty pin: `pin :=  ,` / `pin =>  `. Quoted names may contain commas (`"…,,,~…"`).

## Samples and tests
- `tests\samples\Demo_Line\20261012-120000\PLC_1\Blocks\…` — made up, no real project data:
  - `Conveyor\FB_Conveyor` NW1 series (title "Připravenost dopravníku" — kept in Czech on purpose to show that
    project text with diacritics passes through) · NW2 latch with 2 branches + NC · NW3 TON · NW4 FB call `"DB_Belt1"`
    with pins (`:=`, `=>`, empty pin, pin fed by rung `wire#w1`) · NW5 `NE_Contact`/`GT_Contact` with `S7_Templates`
    · NW6 MOVE · NW7 S/R coils, output branch, P_TRIG · NW8 empty;
  - `Conveyor\FC_Branches`: nested branch, output branches with a box, an FBD network, a bridge (cannot be laid out),
    two rungs with a chain of boxes;
  - `Conveyor\FB_Belt` + `DBs\DB_Belt1` (FB type resolved from the instance); `DBs\DB_Machine` (global DB with a
    STRUCT); `PLC_1\Tags\Default tag table.xml` (tags for autocomplete);
  - `Safety\FB_Safety` (F-FB, `S7_Safety`): NW1 >=1 + & with a negation + =, NW2 & with a `wire#` input from another
    rung, NW3 tap after & + chain of assignments + `NOT Coil`, NW4 F-block call (multi-instance) with attributes, a
    negated pin and `ACK` from `P_Trig`, NW5 F-block with negated `QBAD`, NW6 S/R/SR, NW7 `RUNG true` + MOVE, NW8 x +
    N_TRIG, NW9 empty.
- `Demo_Line\20261012-120000\HMI_1\` + `manifest-hmi.jsonl` — a made-up WinCC Unified dump in the shape of the Reader's
  `export_hmi_to_folder`: screens `Overview` (header, texts, IO fields, a bar, a gauge, a line, buttons with events, an
  `HmiClock` as an unknown class), `Alarms` (an alarm control) and `Manual` (toggle switches, a bar), one HMI tag table
  bound to the PLC sample (`DB_Machine`, tag table), `alarms.json`, `connections.json`.
- `Demo_Line\20261012-130000\` = a partial export after writing an interface edit (only `FB_Conveyor`, two new statics
  `Jam_Detected : Bool`, `Jam_Count : Int`; `TS_IF` in `tests\common.py`) — older than `20261012-140000`, so it is not
  the newest export of the block.
- `Demo_Line\20261012-140000\` = a partial "export after writing" with only `FB_Conveyor` (NW1 has an extra
  `Contact( "Fuse_OK" )` before the coil) — the **newest** export of that block.
- `Demo_Line\20261012-150000\` = an export after writing an FBD change (only `FB_Safety`, NW1: an extra 4th & input
  and a changed assignment operand) — the newest export of that block.
- Viewer and layout tests are pinned to `20261012-120000` (`TS0` in `tests\common.py`); `TS1` = `20261012-140000`,
  `TS2` = `20261012-150000`. Variants (other operand, moved network) are created inside tests in a temporary export root.
- `python -m unittest discover -s tests` — parser, layout (element positions), API through `http.client` against a
  server on a free port, LAD/FBD editor operations, export check, Upload/Check against the fake servers
  (`tests\test_upload_check.py`), MCP client (`tests\test_mcp_client.py`), the editor's MCP server
  driven through the MCP client (`tests\test_mcp_server.py`), states (`tests\test_state.py`), changelog
  (`tests\test_changelog.py`), snapshot comparison incl. a moved network and the MCP tools (`tests\test_compare.py`),
  serialization, real clicks and screenshots (skipped without Chrome).
- `tests\screenshots\` — screenshots of sample networks and of the main home/editor/change/upload views, the other kinds
  of edits (`edit_interface.png`, `edit_new_network.png`, `edit_group.png`), HMI screens (`hmi_overview.png`,
  `hmi_designer.png`, `hmi_preset_dialog.png`), the demo banner (`demo_banner.png`), and
  `docs\demo.gif`; all regenerated by `python tools\screenshots.py` (temp folders, fake Writer/Reader, port 8765).

## What works / what does not
- ✅ LAD: series, parallel branches (also nested), output branches, several rungs, boxes in the main branch and in
  output branches, EN/ENO box chains, pin feeds from the rail, comparisons, P/N contacts, S/R/negated coils, RET,
  P_TRIG; coils at the right edge; dark/light theme. An empty network shows "(empty network)" at the rail.
- ✅ Parser and layout run without errors over several thousand LAD networks and over all FBD networks of real exports
  (checked ad hoc, nothing stored); only the bundled samples are checked visually.
- ✅ Change tree, states, checks, before/after diff; editor (palette, insert by click and drag, branch, delete,
  operands/pins with autocomplete, undo/redo, Esc), catalog from the export, live LAD/FBD rules; FBD editor, export
  check, TIA steps, show as LAD; Upload/Check against fake servers.
- ✅ HMI (WinCC Unified): screen viewer, designer, presets, `hmi_screen` edits, export check, Upload of changed attributes
  and Check against the fake Writer/Reader. ⚠️ The dump shape is taken from the Reader's exporter source and a made-up
  sample, not from a real export; class names such as `HmiToggleSwitch`, the color and text formats the Writer accepts
  and the HMI `softwarePath` are not verified. ❌ Creating screens and items through the Writer; editing more than one
  language; screen groups and faceplates are only shown (a faceplate as a generic box).
- ⚠️ A circuit that cannot be laid out (bridge, pin fed from somewhere other than the rail) → list of rungs with a
  warning. SCL/STL → warning + text.
- ⚠️ Text width is an estimate (7.2 px/char, Consolas 12 px); an operand longer than 30 chars is shortened with "…"
  (full text in the tooltip). TIA wraps long names.
- ⚠️ A pin feed of a box that is not in series from the rail may cross the vertical of an output branch (not found in
  exports).
- ⚠️ FBD: `RUNG` without an operand + `Coil(x)` is drawn as `=` with an open input `...` — in TIA probably "always 1";
  not verified in TIA. `NOT A(…)` is read as a negation of the 1st input (not of the previous box's output) — not
  verified. A signal taken from a call's output pin (`Q => wire#…`) is not modelled; a signal is always the box's main
  output.
- ⚠️ The catalog reads only `.s7dcl` (not global DBs as `.db` in SCL form), DB members only at the top level; an FC with
  a return value is offered without `Ret_Val`.
- ❌ Moving an element by dragging on the canvas (only delete + insert), manual layout adjustments; FBD: rewiring a
  signal with the mouse (only insertion on an input and deletion), `pin → wire#` from a call's output pin; timers and
  counters in FBD have EN/ENO instead of IN/Q.

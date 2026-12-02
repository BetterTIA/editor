# Changelog — BTIA Editor

## Unreleased

### Tags (round 19)
- New edit kind `tags` (P14): rename / comment / delete the tags of one PLC or HMI tag table, "before" from the export;
  a table "table · tag · name before → after · comment before → after · delete" on the edit and the group page; API, MCP
  `propose_edit` / `update_edit` (`tags`, `hmi?`, `plc?`). The Upload goes through TIAC_Writer and checks every tag first
  (as in the export, no safety tag / F-DB / fail-safe user — unknown is refused, a deleted tag unused, new names free,
  HMI script lines) — nothing is written when one check fails; the HMI tags bound to a renamed PLC tag are read again
  after it. *Check export* exports only the table. In a group: tags before the code, deletions after it.
- Round 19 review: a write without an answer says MAYBE WRITTEN; a half-written table marks the project unsafe to save;
  a PLC rename whose HMI tags did not follow stays a mismatch in *Check export* until an HMI export shows them on the
  new name; an unreadable WhereUsed / HMI dry-run answer refuses; a group whose code is refused after a tags member
  wrote answers per member (no false 409 "NOTHING WAS WRITTEN").
- With round 18: a tags edit has no *Revert…* (400 — a deleted tag cannot come back); in a group whose tags are written
  before the code, the cross-references of a member deletion (answer 7) are read before the tags write.

### Revert, adopt from TIA, deletion checks (round 18)
- P8 a **Revert**: an edit in Uploaded / Tested / Tested NOK gets *Revert…* (REST `POST /api/edits/<id>/revert`,
  `/api/groups/<id>/revert`, MCP `propose_revert`): a new linked Proposal writing back its "before" (a group: a new
  group in reverse order), the normal way through approval and Upload; when it is Uploaded the original becomes the new
  final state **Reverted** with the version, time and link. The retention keeps it.
- P8 b **Adopt from TIA**: a written network edit whose network in a fresh export differs from its "after" gets *Adopt
  from TIA* (`POST /api/edits/<id>/adopt`, MCP `propose_adopt`): a new linked Proposal, before = its "after", after =
  TIA. Approved unchanged, nothing is written — a check on an export taken after the approval moves it Approved → Signed
  ("already in TIA (adopted)") → Checked; changed, it is uploaded as usual over the adopted TIA network. Its Signed is
  never set through the state API / MCP `set_state` (409).
- Answer 7: the Upload of a `delete_member` reads the Reader's cross-references (instance DBs, callers, HMI) first and
  refuses before any write while anything outside the block uses a deleted member, a deleted parameter of a called FB,
  a multi-instance FB or an FC; a missing / failing / incomplete Reader refuses too. Fail-safe parsing: only the known
  non-uses are skipped (declaration, instance entry, `Uses` / `InstanceType`); an unknown reference type, a user without
  locations, an answer without `calledVia`, a block of unknown kind, an array of the FB or an unreadable catalog refuse.
- Answer 8: deleting the only network of a block is refused at the proposal and in the Upload pre-check.
- Answer 1 (A): a compile that covered the safety program (Writer W9 `failsafe`, or an error text starting
  "F-PROGRAM …") is put at the top of the Upload message, into the write record and the history, red in the UI;
  "F-signature unchanged" / "F-program presumably not compiled" go there as one quiet line. Never a refusal.

### Proposals and states (round 17)
- New state **Tested NOK** beside Tested (P9): from Uploaded with what did not work (required), time and the version of
  the Uploaded like Tested; `tested_nok` in the edit, MCP `set_state` / `get_edit` / `list_edits`; the Tested retention
  keeps it; UI button "Tested NOK…" on an Uploaded edit or group.
- New edit kinds `delete_network` and `delete_member` (D26 / P12): "before → nothing" with the later networks moving up;
  a member still used in the block's networks is refused unless a pending edit removes that use; written through
  SimaticML only (pre-checked before the first write), checked as absent in a fresh export. API, MCP `propose_edit`, UI.
- New edit kind `texts` (P13): titles / comments of many networks of a block in one edit; a table "network · title
  before → after · comment before → after" on the edit and the group page; written in one SimaticML import, all checked.
- D28: a network edit with a `PID_…` instruction or a math box on a closing parallel branch is warned at the proposal and
  refused by the Upload before any write. D21: a deleted parallel branch is named in a warning on the edit page.
- D27: a group's task, name and card are no longer cut silently (the task was cut at 40 characters, nothing needed it):
  up to 200 characters (goal 1000), a longer value is refused with 400.
- M2: user-facing messages and tests say "the operator" instead of a person's name.
- A `delete_member` outside Temp / Constant warns on the edit page and in the Upload answer that callers and users of the instance
  DB (`"DB_X".member`) are not checked (round 18: checked through the Reader, see above); a title written twice into one block is refused before any write; the documents
  way's self-check after serializing the proposal compares the rung order too (D24) — review of round 17.

### Export check and the SimaticML generator (round 16)
- The export check compares the order of the rungs and branches too: an edit that only moves a rung, which the Upload does
  not write, is a MISMATCH instead of a false Checked (D24); the Upload refuses such an edit before any write (409,
  `upload_note`: propose the new order as a separate network). Member quotes are normalised: `."T"` = `.T` (P10).
- A group check parses each block export once and records the checks with one save (D25); MCP `run_check {group}`.
- A hardware identifier on a call pin (`LADDR := "Device~Module"`) is written and compared as TIA's `GlobalConstant`,
  so the Upload no longer refuses an unchanged drive call as "changed in the project" (P7).
- `simaticml.write(path, text, bom)`: the one way to write an edited export, byte for byte (P4: text mode made `\r\r\n`).
- MCP `set_state` refuses Approved (a person approves in the editor) and Signed without a reason; the reason of Signed is
  kept in the history (M1).

### Upload guard (round 15)
- Every block of an Upload is prepared before the first write (export, the edit, `PreviewImport`); a block that cannot be
  (inconsistent and not compilable, the network changed in TIA, a repeated MLC id…) refuses the Upload with 409 and
  "NOTHING WAS WRITTEN" — no `SaveProject`, no import (P15). `ExportXmlBlock` of an inconsistent block (the Writer refuses
  it) compiles the block and exports again instead of falling back to documents.
- A block with an absolute DB access (`%DB1.DBW2`) in any network never goes through documents — TIA does not read its own
  documents of it back, nor the restore (P15).
- Every failed Upload starts with what is in TIA now: `NOTHING WAS WRITTEN`, `NOTHING REMAINS WRITTEN` (imported, then
  restored) or `WRITTEN PARTIALLY: <block> (<edits>)`; HMI members of a stopped group say so, too (D22).
- When `CompileBlock` of a block fails after the import or the restore, `CompileBlock` of its block group follows (only
  when the newest export has no F-block in the group; never `allowFailsafe`), before `CompileSoftware` / BLOCK
  INCONSISTENT (D23, P1 27. 11.).
- Upload without compile over several blocks uses the exports taken before the first import (P2 27. 11.); with compile, a
  block after the first import is still exported again (its calls after an interface change).
- An Upload into a project marked unsafe to save checks the marked blocks in TIA (`GetBlockInfo`, read only) and says
  whether they are consistent; the UI shows it next to *TIA is fixed*, and the confirmation keeps it. The mark is never
  cleared by the editor (P3 27. 11.).
- `ImportFromDocuments` gets the `contentHash` of `ExportBlocksAsDocuments` as `expectedContentHash` (M5); "still
  inconsistent" is read from the Writer's structured count first (M3); the HMI Upload checks the unsafe mark again under
  the Upload lock (M4).
- Review: a failed HMI Upload starts with `NOTHING WAS WRITTEN` / `WRITTEN PARTIALLY` too (D22); the text fallback of
  "still inconsistent" stops at the end of the Writer's sentence, so a group compile no longer reports the block from later
  fields of the answer (M3); compile errors in the Upload message are cut at 1500 characters instead of 300–500, so the
  compiler messages after the Writer's SAFETY note stay.

- HMI Upload deletes and creates screen items and sets new dynamizations, visibility and fonts (`DeleteHmiScreenItems`, `CreateHmiScreenItems`, `SetHmiItemDynamization`, `SetHmiDynamizationTag`, `SetHmiItemAttribute`); every Writer call runs as a dry run before the first write, and in a group the HMI dry runs run before the PLC part writes anything. Still by hand: a new screen, a changed type, a removed binding, color or font (D5); a dry run that warns of a tag that is no HMI tag refuses too, and a batch call that skipped an item counts as written.
### Upload route and the documents way (round 11)
- Upload goes through SimaticML by default whenever it writes every member: a documents import re-reads every network of
  the block and fails on what TIA does not parse back (D16: an absolute DB address in another network; D1: a repeated MLC
  id). A block whose SimaticML preparation fails falls back to documents before anything of it is written. TIA setting
  `upload`: `auto` (default) | `xml` | `documents` (the old default); UI *Upload through* select.
- A nested OR (a branch that opens inside a parallel branch and closes where it closes) goes through SimaticML, or is
  refused before any write when SimaticML cannot write the edit (D15).
- Documents: rungs in the order of TIA's own export — branches right after their main rung (D17a); `title_after` /
  `comment_after` written into the `.s7dcl` / `.s7res` (D17b); interface member comments as `{ S7_MLC }` + `.s7res`
  record (D1); a `.s7res` with a repeated MLC id is not imported, SimaticML is offered (D1).
- Several new networks of one block in a group are inserted from the highest `after_nw` down, so a valid group is not
  refused as "the networks moved"; a changed untitled network of the same block is found by its number after them (D11).

- LAD rule "box inside a parallel branch of contacts" no longer fires for a box that TIA already holds there unchanged (same element in the "before" model); new or changed boxes are still reported (D9).
- HMI export: a rich-text line break (`<br/>`, `<br />`, `<br>`) is read as `\n` instead of being dropped; the export check also reads `<br/>` in a proposal as `\n`, so a proposal text with line breaks checks equal (D7b).
- Signed → Checked by hand with a reason, also when the last automatic check is a MISMATCH: `POST /api/edits/<id>/state {state: "Checked", reason}`, MCP `set_state(..., reason)`, UI "Record a check by hand… → ✓ Match → Checked"; recorded as a matching check `by hand: <reason>` and in the history (D20c).
- Retention of Tested edits: `older_than_days` filter of `POST /api/cleanup` / MCP `cleanup_edits`, and the server flag `--tested-retention-days N` (default off) that deletes Tested edits N days after Tested at start and every hour, with the backup and tombstones of a cleanup (D6).
- Project version at Uploaded and Tested: Uploaded records `V<1>.<2>.<3>` (proposed: 3rd number + 1, or 2nd + 1; always passed explicitly, never guessed), Tested records its time and carries the same version. `version` parameter of `POST /api/edits|groups/<id>/state` and MCP `set_state`; shown in the edit, the tree, the group page and the changelog; returned by `get_edit`, `list_edits`, `get_changelog`.
- SimaticML Upload: parts in the order of the current flow and the power rail's connections in the same walk, as TIA exports them (D13, D14, D20a); every unconnected FB/FC call parameter gets an `OpenCon`, an FC's `Ret_Val` as an output (D10a, D2); INC is written (`Part Inc` with `DestType`, D3).

### Upload safety
- A group Upload is refused before the first write when Upload cannot make one of its members (an HMI change the Writer
  has no tool for, what the SimaticML way does not write); after the first write nothing raises — every written member is
  recorded. HMI members are written after the PLC members, only when those succeeded.
- `SaveProject` once per Upload, right before the first import, so a TIA crash during the Upload loses nothing (TIA
  setting `save: "no"` / UI *save the project before Upload* turns it off).
- A failure after the first import first checks that the Writer and the TIA Portal instance are still there; if not, the
  result says "TIA PORTAL MAY HAVE CRASHED" and nothing is restored.
- When `CompileBlock` fails or leaves the block inconsistent, `CompileSoftware` follows — only for a PLC without
  F-blocks (Openness V21 has no rebuild all; what it does not fix needs Rebuild all in TIA). The same after a restore; a block that cannot be restored or does not compile is reported as
  "BLOCK INCONSISTENT — DO NOT SAVE THE PROJECT", and further Uploads are refused until the operator confirms *TIA is fixed* (`POST /api/state/tia/fixed`).
- Upload without compile (`{"compile": false}`, UI *Upload without compile*): through SimaticML, no compile, the edits go
  Signed "waiting for Rebuild all".
- Documents Upload of a group: one export, one import and one compile per block (was one per member), and a restore of
  the block from before the write when anything fails after the import.
- What the SimaticML way cannot write (e.g. PID_Compact / PID_Temp calls, RET) is a warning of the edit at propose time.

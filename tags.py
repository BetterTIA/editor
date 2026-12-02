"""P14: proposals over PLC tags and HMI tags (edit kind "tags"): rename, a new comment, delete an unused tag.

One edit = one tag table: PLC (`<ts>\\<PLC>\\Tags\\…\\<table>.xml`, SimaticML of the Reader's export_to_folder) or WinCC Unified
HMI (`<ts>\\<HMI>\\Tags\\…\\<table>.json`, the Reader's export_hmi_to_folder). The "before" of every row comes from the
newest export holding the table. Here: reading the exports, the proposal, the Writer calls of the Upload and the judgement
of the Writer's answers in the pre-checks (pure functions); the calls themselves are made by server._upload_tags.

HMI tag comments are not offered: the Writer has no tool that sets them (UpdateHmiTag has no comment).
"""
import json
import os
import re
import xml.etree.ElementTree as ET

import state

TS = re.compile(r'^\d{8}-\d{6}$')
BAD_NAME = re.compile(r'[;="\x00-\x1f]')        # the Writer's batch syntax 'a=b; c=d' and a quoted operand
SAFETY = ('safety stays with the operator (PLCRuleSet §3: named confirmation; HMI tags on F-signals are made by the '
          'operator) — make it by hand in TIA')


class Refused(Exception):
    """A pre-check before the first write failed: nothing was written."""


# ---------- reading the exports ----------

def plc_table(fpath):
    """SimaticML tag table -> [{name, type, address, comment, culture, comments: {culture: text}}]; comment = its first
    language (what the Writer's GetTags reads, Helper.FirstText)."""
    res = []
    for t in ET.parse(fpath).getroot().iter('SW.Tags.PlcTag'):
        texts = [(i.findtext('AttributeList/Culture') or '', i.findtext('AttributeList/Text') or '')
                 for c in t.iter('MultilingualText') if c.get('CompositionName') == 'Comment'
                 for i in c.iter('MultilingualTextItem')]
        res.append({'name': t.findtext('AttributeList/Name') or '', 'type': t.findtext('AttributeList/DataTypeName') or '',
                    'address': t.findtext('AttributeList/LogicalAddress') or '', 'comment': texts[0][1] if texts else '',
                    'culture': texts[0][0] if texts else '', 'comments': dict(texts)})
    return res


def hmi_table(fpath):
    """HMI tag table of the Reader's dump -> [{name, type, plc_tag, connection}]."""
    with open(fpath, encoding='utf-8-sig') as f:
        t = json.load(f)
    return [{'name': x['name'], 'type': x.get('dataType') or '', 'plc_tag': x.get('plcTag') or '',
             'connection': x.get('connection') or ''} for x in t.get('tags') or [] if isinstance(x, dict) and x.get('name')]


def tables(root, project, side, ts=None):
    """{(device, table path): (ts, file)} of the newest export holding each table (only export ts when given). The table
    path is the file below Tags without the extension, '/' between groups.
    shortcut: the path is the Reader's file name (SafeName), the same as the TIA name unless that has characters a file
    name cannot hold — then the Upload finds no tag at that path and refuses before any write."""
    ext, res, pd = ('.xml' if side == 'plc' else '.json'), {}, os.path.join(root, project)
    if not os.path.isdir(pd):
        return res
    for t in sorted(x for x in os.listdir(pd) if TS.match(x)):
        if ts and t != ts:
            continue
        for dev in sorted(os.listdir(os.path.join(pd, t))):
            base = os.path.join(pd, t, dev, 'Tags')
            for dp, _, files in os.walk(base):
                for f in files:
                    if f.endswith(ext):
                        res[(dev, os.path.relpath(os.path.join(dp, f), base)[:-len(ext)].replace(os.sep, '/'))] = (t, os.path.join(dp, f))
    return res


def read(side, fpath):
    return plc_table(fpath) if side == 'plc' else hmi_table(fpath)


def plc_root(path):
    """The PLC tag or DB an HMI tag points at: '"DB_Machine".Speed' -> 'DB_Machine', '"Horn"' -> 'Horn', '' -> ''."""
    m = re.match(r'\s*(?:"([^"]+)"|([^.\[\s]+))', path or '')
    return (m.group(1) or m.group(2)) if m else ''


def hmi_bound(root, project, name):
    """HMI tags of the newest HMI exports that point at PLC tag name -> ['HMI_1/Horn', …]."""
    found = tables(root, project, 'hmi')
    return sorted('%s/%s' % (dev, r['name']) for (dev, _), (_, f) in found.items() for r in hmi_table(f)
                  if plc_root(r['plc_tag']).lower() == name.lower())


def hmi_devices(root, project):
    return sorted({dev for dev, _ in tables(root, project, 'hmi')})


# ---------- the proposal ----------

def _name(v, what):
    v = v.strip() if isinstance(v, str) else v
    if not isinstance(v, str) or not v or len(v) > 128 or BAD_NAME.search(v):
        raise state.StateError('%s: a tag name (1–128 characters, none of ; = " or a line break)' % what, 400)
    return v


def new_edit(root, project, table, body, ts=None):
    """POST /api/edits {kind: "tags", block: <table path>, hmi?: <HMI> | plc?: <PLC>, tags: [{name, new_name?,
    comment_after?, delete?}]} -> the edit (rows with their "before" from the export)."""
    side = 'hmi' if body.get('hmi') else 'plc'
    rows_in = body.get('tags')
    if not isinstance(rows_in, list) or not rows_in or len(rows_in) > 200:
        raise state.StateError('tags: [{name, new_name?, comment_after?, delete?}] — 1 to 200 tags of one table', 400)
    found = tables(root, project, side, ts)
    want = body.get('hmi') if side == 'hmi' else body.get('plc')
    cand = [k for k in found if k[1] == table and (not want or k[0] == want)]
    if len(cand) != 1:
        raise state.StateError('tag table "%s" %s — %s tables of the export: %s' % (
            table, 'is in several PLCs: give plc' if cand else 'is not in the export', side.upper(),
            ', '.join(sorted('%s/%s' % k for k in found)) or 'none'), 400)
    dev = cand[0][0]
    t, fpath = found[cand[0]]
    have = {r['name'].lower(): r for r in read(side, fpath)}
    every = {r['name'].lower() for (d, _), (_, f) in found.items() if d == dev for r in read(side, f)}
    cultures = [r['culture'] for r in have.values() if r.get('culture')]
    rows, seen = [], set()
    for x in rows_in:
        if not isinstance(x, dict):
            raise state.StateError('tags: every item is {name, new_name?, comment_after?, delete?}', 400)
        r = have.get(_name(x.get('name'), 'tags.name').lower())
        if r is None:
            raise state.StateError('tag %s is not in table %s of the export %s' % (x['name'], table, t), 400)
        if r['name'].lower() in seen:
            raise state.StateError('tag %s is twice in the edit' % r['name'], 400)
        seen.add(r['name'].lower())
        row = {k: r[k] for k in (('name', 'type', 'address') if side == 'plc' else ('name', 'type', 'plc_tag', 'connection'))}
        if side == 'plc':
            row.update(comment_before=r['comment'], culture=r['culture'] or (cultures[0] if cultures else ''))
        if x.get('new_name') not in (None, ''):
            new = _name(x['new_name'], 'tags.new_name')
            if new != r['name']:
                row['new_name'] = new
        if x.get('comment_after') is not None:
            if side == 'hmi':
                raise state.StateError('HMI tag comments: the Writer has no tool that sets them — change them by hand in TIA', 400)
            c = str(x['comment_after']).strip()
            if len(c) > 2000:
                raise state.StateError('comment_after of %s: at most 2000 characters' % r['name'], 400)
            if c != r['comment']:
                row['comment_after'] = c
        if x.get('delete') is True:
            if 'new_name' in row or 'comment_after' in row:
                raise state.StateError('tag %s: delete, or rename / comment — not both' % r['name'], 400)
            row['delete'] = True
        if not ({'new_name', 'comment_after', 'delete'} & set(row)):
            raise state.StateError('tag %s: no new name, comment or delete (or the same as in the export)' % r['name'], 400)
        if side == 'plc' and ('new_name' in row or 'delete' in row):
            row['hmi_bound'] = hmi_bound(root, project, r['name'])
            if row.get('delete') and row['hmi_bound']:
                raise state.StateError('tag %s: HMI tag(s) %s point at it — rebind or delete them first' % (
                    r['name'], ', '.join(row['hmi_bound'])), 400)
        rows.append(row)
    moving = {r['name'].lower() for r in rows if 'new_name' in r}
    news = [r['new_name'] for r in rows if 'new_name' in r]
    dup = sorted({n for n in news if [x.lower() for x in news].count(n.lower()) > 1})
    taken = sorted(n for n in news if n.lower() in every and n.lower() not in moving)
    if dup or taken:
        raise state.StateError('new tag names must be unique in the %s: %s' % (
            'PLC' if side == 'plc' else 'HMI', ', '.join(['%s (twice in the edit)' % n for n in dup] +
                                                         ['%s (taken by a tag not renamed here)' % n for n in taken])), 400)
    return {'block': table, 'table': table, 'side': side, 'device': dev, 'nw': None, 'title': '', 'tags': rows,
            'before': {'export_ts': t}, '_block': {'kind': '', 'number': None, 'attributes': {}}}


def detail(u):
    """-> (rows for the table, warnings) of GET /api/edits/<id>."""
    w = ['%s → %s: HMI tag(s) %s point at it — the Upload re-reads their binding after the rename and warns when it still '
         'names the old tag' % (r['name'], r['new_name'], ', '.join(r['hmi_bound'])) for r in u['tags'] if r.get('hmi_bound')]
    if u['side'] == 'hmi' and any('new_name' in r for r in u['tags']):
        w.append('HMI rename: the Writer points screen dynamizations at the new name; a script line that holds the old name '
                 'refuses the Upload (change it with ReplaceInHmiScripts first)')
    return u['tags'], w


def where(u):
    k = [('renamed', sum('new_name' in r for r in u['tags'])), ('comment', sum('comment_after' in r for r in u['tags'])),
         ('deleted', sum(bool(r.get('delete')) for r in u['tags']))]
    return '%s tags %s: %s' % (u['side'].upper(), u['table'], ', '.join('%d %s' % (n, x) for x, n in k if n))


# ---------- Upload: the Writer calls and the judgement of the pre-checks ----------

def tag_path(u, name):
    return '%s/%s' % (u['table'], name)


def renames(rows, identity=False):
    """'a=b; c=d' for RenameTags / RenameHmiTags; identity: every row, the ones not renamed as 'x=x' (a dry run that only
    reads the fail-safe users)."""
    return '; '.join('%s=%s' % (r['name'], r.get('new_name', r['name'])) for r in rows if identity or 'new_name' in r)


def writes(u, sp):
    """[(tool, arguments)] in this order: comments (by the old path), renames in one batch, deletes."""
    rows = u['tags']
    if u['side'] == 'hmi':
        calls = [('RenameHmiTags', {'softwarePath': sp, 'renames': renames(rows), 'dryRun': False,
                                    'updateDynamizations': True})] if any('new_name' in r for r in rows) else []
        dels = [r['name'] for r in rows if r.get('delete')]
        return calls + ([('DeleteHmiTags', {'softwarePath': sp, 'names': ';'.join(dels), 'dryRun': False,
                                             'checkUsages': False})] if dels else [])
    calls = [('SetTagComment', {'softwarePath': sp, 'tagPath': tag_path(u, r['name']), 'comment': r['comment_after'],
                                'culture': r.get('culture') or ''}) for r in rows if 'comment_after' in r]
    if any('new_name' in r for r in rows):            # allowFailsafe is never passed (the pre-check refused those)
        calls.append(('RenameTags', {'softwarePath': sp, 'renames': renames(rows), 'dryRun': False}))
    return calls + [('DeleteTag', {'softwarePath': sp, 'tagPath': tag_path(u, r['name'])}) for r in rows if r.get('delete')]


def hmi_unbound(u, root, project):
    """Check export after a PLC rename whose Upload warned that HMI tags stayed on the old name (write hmi_unbound) -> diffs
    until the newest HMI export shows each of them on the new name."""
    lost = next((w.get('hmi_unbound') for w in reversed(u.get('writes') or [])
                 if w.get('ok') and w.get('tool') == 'TIAC_Writer'), None) or {}
    have = {(d, r['name'].lower()): (t, r) for (d, _), (t, f) in tables(root, project, 'hmi').items() for r in hmi_table(f)} \
        if lost else {}
    diffs = []
    for old, bound in lost.items():
        new = next((r.get('new_name') for r in u['tags'] if r['name'] == old), old)
        for x in bound:
            d, _, n = x.partition('/')
            t, r = have.get((d, n.lower()), (None, None))
            if r is None or plc_root(r['plc_tag']).lower() != new.lower():
                diffs.append('HMI tag %s does not point at %s in the HMI export%s (it pointed at %s before the rename) — rebind it '
                             '(SetHmiTagPlcTags or in TIA), export the HMI tags, then check again' % (x, new, ' ' + t if t else '', old))
    return diffs


def text(v):
    """A comment for comparing: LF line ends, no blanks at the ends (TIA and its XML export differ there)."""
    return re.sub(r'\r\n?', '\n', str(v or '')).strip()


def lower(x):
    """A Writer answer (text) -> the JSON with lower-case keys at every level (the real Writer is camelCase, the fakes vary)."""
    if isinstance(x, str):
        try:
            x = json.loads(x)
        except ValueError:
            return {}
    return _keys(x)


def _keys(x):
    if isinstance(x, dict):
        return {str(k).lower(): _keys(v) for k, v in x.items()}
    return [_keys(v) for v in x] if isinstance(x, list) else x


def items(answer):
    a = lower(answer)
    return [x for x in (a.get('items') or a.get('tags') or []) if isinstance(x, dict)] if isinstance(a, dict) else []


def check_plc_before(u, tia_tags):
    """GetTags (every tag of the PLC) against the rows' "before" -> problems. isSafety true or not given = refused."""
    by = {str(x.get('name') or '').lower(): x for x in tia_tags}
    bad = []
    for r in u['tags']:
        x = by.get(r['name'].lower())
        if x is None:
            bad.append('%s is not a PLC tag in TIA any more' % r['name'])
            continue
        table = str(x.get('path') or '').rsplit('/', 1)[0]
        got = {'table': table or x.get('tablename'), 'type': x.get('datatypename'), 'address': x.get('logicaladdress'),
               'comment': text(x.get('comment'))}
        want = {'table': u['table'], 'type': r['type'], 'address': r['address'], 'comment': text(r['comment_before'])}
        diff = ['%s "%s" in TIA, "%s" in the export' % (k, got[k] or '', want[k]) for k in want if (got[k] or '') != want[k]]
        if diff:
            bad.append('%s changed in TIA since the export %s (%s) — propose again from a fresh snapshot' % (
                r['name'], u['before']['export_ts'], '; '.join(diff)))
        if x.get('issafety') is not False:
            bad.append('%s is %s — %s' % (r['name'], 'a safety tag (F-I/O)' if x.get('issafety') else
                                          'not known to be a standard tag (GetTags gives no isSafety)', SAFETY))
    return bad


def check_failsafe(names, dry):
    """RenameTags dry run -> problems: a tag a fail-safe block uses (or whose use is unknown), or not in the answer."""
    by = {str(x.get('oldname') or '').lower(): x for x in items(dry)}
    bad = []
    for n in names:
        x = by.get(n.lower())
        f = (x or {}).get('usedbyfailsafe')
        if x is None or not isinstance(f, list):
            bad.append('%s: its use by fail-safe blocks is unknown — %s' % (n, SAFETY))
        elif f or x.get('failsafe'):
            bad.append('%s is used by fail-safe block(s) %s — %s' % (n, ', '.join(map(str, f)) or n, SAFETY))
    return bad


def users(name, where_used, dry):
    """WhereUsed (+ the userCount of the dry run) -> problem or None: a deleted tag must be used nowhere."""
    a = lower(where_used)
    if not isinstance(a, dict) or not isinstance(a.get('items'), list):     # unreadable is not "unused"
        return '%s: the WhereUsed answer cannot be read, so whether it is used is unknown — delete only an unused tag' % name
    found = items(a)
    n = max(len(found), int((a.get('meta') or {}).get('usercount') or 0),
            int(next((x.get('usercount') or 0 for x in items(dry) if str(x.get('oldname') or '').lower() == name.lower()), 0)))
    if n:
        return '%s is still used (%d user(s): %s) — delete only an unused tag' % (
            name, n, ', '.join(str(x.get('path') or x.get('usedby')) for x in found[:10]) or 'see WhereUsed')
    return None


def bound_now(name, hmi_answers):
    """GetHmiTags of every HMI -> ['HMI/tag', …] bound to PLC tag name now."""
    return sorted('%s/%s' % (h, x.get('name')) for h, a in hmi_answers.items() for x in items(a)
                  if plc_root(str(x.get('plctag') or '')).lower() == name.lower())


def check_hmi_before(u, tia_tags):
    """GetHmiTags of the edit's HMI against the rows' "before" -> problems."""
    by = {str(x.get('name') or '').lower(): x for x in tia_tags}
    bad = []
    for r in u['tags']:
        x = by.get(r['name'].lower())
        if x is None:
            bad.append('%s is not an HMI tag of %s in TIA any more' % (r['name'], u['device']))
            continue
        got = {'PLC tag': x.get('plctag') or '', 'connection': x.get('connection') or ''}
        want = {'PLC tag': r['plc_tag'], 'connection': r['connection']}
        diff = ['%s "%s" in TIA, "%s" in the export' % (k, got[k], want[k]) for k in want if got[k] != want[k]]
        if diff:
            bad.append('%s changed in TIA since the export %s (%s) — propose again from a fresh snapshot' % (
                r['name'], u['before']['export_ts'], '; '.join(diff)))
    return bad


def hmi_usage(dry_rename, dry_delete, dels=()):
    """The dry runs of RenameHmiTags / DeleteHmiTags -> problems: a script line with a renamed name, a deleted tag still in
    use (dynamization, script, alarm) or refused; an answer that cannot be read, or a deleted tag missing from it, too."""
    if dry_rename is not None and not lower(dry_rename):
        return ['the RenameHmiTags dry run cannot be read, so the script lines with the old names are unknown']
    bad = ['script line %s/%s holds "%s" — change it with ReplaceInHmiScripts first' % (x.get('screen'), x.get('item'), x.get('text'))
           for x in (lower(dry_rename).get('usages') or [] if dry_rename else []) if isinstance(x, dict) and x.get('kind') == 'script']
    seen = {str(x.get('name') or '').lower() for x in items(dry_delete)} if dry_delete else set()
    bad += ['%s: not in the answer of the DeleteHmiTags dry run, so whether it is used is unknown' % n
            for n in dels if n.lower() not in seen]
    for x in items(dry_delete) if dry_delete else []:
        d = {k: v for k, v in (x.get('details') or {}).items() if k in ('dynamizations', 'scripts', 'alarms') and v}
        if x.get('ok') is False or d:
            bad.append('%s: %s' % (x.get('name'), x.get('message') or 'still used — ' + '; '.join('%s: %s' % kv for kv in d.items())))
    return bad


def written(nm, answer):
    """A real write's answer -> raises when it says nothing was applied or items failed."""
    a = lower(answer)
    if isinstance(a, dict) and (a.get('applied') is False or a.get('failedcount')):
        raise RuntimeError('the Writer did not apply %s: %s' % (nm, str(answer)[:600]))
    return answer


# ---------- the export check ----------

def check(u, exported):
    """Rows of the table in a fresh export -> (match, diffs): new names there and old ones gone, deleted ones gone, new
    comments in the edit's language."""
    have = {r['name'].lower(): r for r in exported}
    after = {r.get('new_name', r['name']).lower() for r in u['tags'] if not r.get('delete')}
    diffs = []
    for r in u['tags']:
        if r.get('delete') or 'new_name' in r:
            if r['name'].lower() in have and r['name'].lower() not in after:
                diffs.append('%s is still in the export' % r['name'])
        if r.get('delete'):
            continue
        n = r.get('new_name', r['name'])
        x = have.get(n.lower())
        if x is None:
            diffs.append('%s is not in the export' % n)
        elif 'comment_after' in r:
            got = (x.get('comments') or {}).get(r.get('culture'), x.get('comment')) if r.get('culture') else x.get('comment')
            if text(got) != text(r['comment_after']):
                diffs.append('%s comment in the export "%s", the proposal "%s"' % (n, got or '', r['comment_after']))
    return not diffs, diffs

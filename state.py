"""Change storage (`<data>/<project>/state.json`) and the change state machine.

The server is the only writer; writes are atomic (temporary file + os.replace) under a lock.
"""
import json
import os
import re
import threading
import time
from datetime import datetime


# Six states: Signed = written to the project (by hand or by the Writer), Checked = Reader export = proposal.
# An older state.json with five states loads unchanged (the state names stayed the same).
STATES = ['Proposal', 'Approved', 'Signed', 'Checked', 'Uploaded', 'Tested']
# side state off the chain: a person rejects a Proposal / Approved edit with a reason (for the AI to read);
# a new proposal (update) or "← Proposal" reopens it
DISAPPROVED = 'Disapproved'
# P9: side state beside Tested — uploaded and tested on the machine, the test failed; reached from Uploaded with a reason
# ("what did not work"), back only to Uploaded
TESTED_NOK = 'Tested NOK'
# P8: end state of an Uploaded / Tested / Tested NOK edit whose revert edit reached Uploaded; only the editor sets it
# (mark_reverted), carrying the version, time and id of the revert
REVERTED = 'Reverted'
ALL_STATES = STATES + [DISAPPROVED, TESTED_NOK, REVERTED]
# what an edit changes: one network's model (and title/comment), block interface members, a new network, an HMI screen,
# the deletion of a network or of interface members (D26 / P12), the titles / comments of many networks of a block (P13),
# renames / comments / deletions of the tags of one PLC or HMI tag table (P14)
KINDS = ['network', 'interface', 'new_network', 'hmi_screen', 'delete_network', 'delete_member', 'texts', 'tags']
LOCK = threading.RLock()


class StateError(Exception):
    def __init__(self, message, code=409):
        super().__init__(message)
        self.code = code


def now():
    return datetime.now().isoformat(timespec='seconds')


def check_name(project):
    """A project name is a folder name, never a path (it comes from the URL)."""
    if not re.fullmatch(r'[^\\/:*?"<>|]+', project or '') or project.strip('.') == '':
        raise StateError('invalid project', 400)
    return project


def _file(data, project):
    if not data:
        raise StateError('the server runs without --data', 503)
    return os.path.join(data, check_name(project), 'state.json')


def load(data, project):
    c = _file(data, project)
    with LOCK:                                        # an open file would make os.replace fail on Windows
        if not os.path.exists(c):
            return {'edits': []}
        with open(c, encoding='utf-8') as f:
            return migrate(json.load(f))


def migrate(obj):
    """Edits before kinds existed: `kind` held the block kind (FB, FC, OB) -> `block_kind`, `kind` = "network"."""
    for u in (obj.get('edits') if isinstance(obj, dict) else None) or []:
        if isinstance(u, dict) and u.get('kind') not in KINDS:
            if u.get('kind') is not None:
                u['block_kind'] = u['kind']
            u['kind'] = 'network'
        g = u.get('group') if isinstance(u, dict) else None
        if isinstance(g, dict) and 'card' not in g:                   # name "#123 Title – what" -> card #123 (only when missing)
            m = re.match(r'(#\S+)\s+(.*)$', g.get('name') or '')
            if m:
                g['card'], g['card_title'] = m.group(1), m.group(2).split(' – ')[0].strip()
    return obj


def save(data, project, obj):
    """Atomic write: the whole file to .tmp in the same folder, then os.replace (the old file survives an error)."""
    verify_structure(migrate(obj))
    _write_json(_file(data, project), obj)


def _write_json(c, obj):
    os.makedirs(os.path.dirname(c), exist_ok=True)
    tmp = '%s.tmp-%d-%d' % (c, os.getpid(), threading.get_ident())
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        for i in range(20):                           # Windows: a reader outside the lock (antivirus, an editor) blocks it
            try:
                os.replace(tmp, c)
                break
            except PermissionError:
                if i == 19:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def verify_structure(obj):
    if not isinstance(obj, dict) or not isinstance(obj.get('edits'), list):
        raise StateError('state must be {"edits": [...]}', 400)
    t = obj.get('tia')
    if t is not None and not (isinstance(t, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in t.items())):
        raise StateError('tia must be {softwarePath, plcName, groupPath?} (strings)', 400)
    ids = set()
    for u in obj['edits']:
        if not isinstance(u, dict) or not isinstance(u.get('id'), str) or u.get('state') not in ALL_STATES:
            raise StateError('a change needs an id and a state from %s' % ALL_STATES, 400)
        if u['id'] in ids:
            raise StateError('duplicate id %s' % u['id'], 400)
        ids.add(u['id'])


# ---------- project registry <data>/projects.json ----------
# [{name, source: exports|tia|ap21, export_root, project_path?, tia: {softwarePath, plcName}?, last_snapshot?, added}]

def registry(data):
    c = os.path.join(data, 'projects.json') if data else ''
    with LOCK:
        if not c or not os.path.exists(c):
            return []
        with open(c, encoding='utf-8') as f:
            return json.load(f)


def save_registry(data, items):
    if not data:
        raise StateError('the server runs without --data', 503)
    _write_json(os.path.join(data, 'projects.json'), items)


def register(data, name, **fields):
    """Add or update a registry entry (by name) -> entry."""
    _file(data, name)                                 # checks --data and the project name
    with LOCK:
        items = registry(data)
        p = next((x for x in items if x['name'] == name), None)
        if p is None:
            p = {'name': name, 'added': now()}
            items.append(p)
        p.update({k: v for k, v in fields.items() if v is not None})
        save_registry(data, items)
    return p


def projects(data):
    if not data or not os.path.isdir(data):
        return []
    return sorted(p for p in os.listdir(data) if os.path.isfile(os.path.join(data, p, 'state.json')))


def new_id(data):
    """Change ids are unique across all projects (so ?edit=U001 does not need the project); a deleted id is not reused."""
    n = 0
    for p in projects(data):
        s = load(data, p)
        for u in s['edits'] + [x for x in s.get('deleted') or [] if x.get('kind') == 'edit']:
            m = re.fullmatch(r'U(\d+)', u['id'])
            if m:
                n = max(n, int(m.group(1)))
    return 'U%03d' % (n + 1)


def find(data, uid):
    """-> (project, state, edit); KeyError when missing."""
    for p in projects(data):
        s = load(data, p)
        for u in s['edits']:
            if u['id'] == uid:
                return p, s, u
    raise KeyError('change %s does not exist' % uid)


def checked_allowed(u):
    """The last check decides whether Checked is unlocked (a later mismatch locks it again); Signed is free."""
    k = u.get('checks') or []
    return bool(k) and k[-1].get('match') is True


def rank(s):
    """Position in the chain; Disapproved counts as Proposal, Tested NOK and Reverted as Tested."""
    return 0 if s == DISAPPROVED else STATES.index('Tested') if s in (TESTED_NOK, REVERTED) else STATES.index(s)


def transitions(u):
    """-> (next state | None, previous state | None)"""
    if u['state'] == REVERTED:
        return None, None
    if u['state'] == DISAPPROVED:
        return None, 'Proposal'
    if u['state'] == TESTED_NOK:
        return None, 'Uploaded'
    i = STATES.index(u['state'])
    return (STATES[i + 1] if i + 1 < len(STATES) else None, STATES[i - 1] if i > 0 else None)


# project version V<1>.<2>.<3>: 1st = release milestone, 2nd = a larger set of functions, 3rd = one change
VERSION = re.compile(r'[Vv]?(\d+)\.(\d+)\.(\d+)')


def norm_version(v):
    """'1.4.2' / 'v1.4.2' / 'V1.4.2' -> 'V1.4.2'; anything else is a 400."""
    m = VERSION.fullmatch(v.strip()) if isinstance(v, str) else None
    if not m:
        raise StateError('version must be V<1>.<2>.<3>, e.g. V1.4.2 (got %r)' % (v,), 400)
    return 'V%d.%d.%d' % tuple(int(x) for x in m.groups())


def next_versions(s):
    """Proposals for the next Uploaded from the project's current version: patch (3rd + 1, the default) or minor (2nd + 1);
    None when the project has no version yet. The 1st number (release) is only ever typed by a person."""
    v = s.get('version')
    if not v:
        return None
    a, b, c = (int(x) for x in VERSION.fullmatch(v).groups())
    return {'current': v, 'patch': 'V%d.%d.%d' % (a, b, c + 1), 'minor': 'V%d.%d.0' % (a, b + 1)}


def version_for(s, target, given):
    """The version a move to Uploaded / Tested records: the given one; Uploaded never guesses (a person confirms the
    version, the proposals are only offered); Tested of an edit uploaded before versions existed takes the project's
    current version; None = none known."""
    if given not in (None, ''):
        return norm_version(given)
    return s.get('version') if target in ('Tested', TESTED_NOK) else None


def _record(s):
    return s.lower().replace(' ', '_')


def change_state(u, new_value, by, reason=None, version=None):
    if new_value not in ALL_STATES:
        raise StateError('unknown state %r' % (new_value,), 400)
    reason = reason.strip()[:4000] if isinstance(reason, str) else ''
    if REVERTED in (u['state'], new_value):
        raise StateError('transition %s → %s is not allowed (Reverted is set by the editor when the revert edit of this one '
                         'is Uploaded, and it is final)' % (u['state'], new_value))
    if TESTED_NOK in (u['state'], new_value):
        if not (new_value == TESTED_NOK and u['state'] == 'Uploaded' or u['state'] == TESTED_NOK and new_value == 'Uploaded'):
            raise StateError('transition %s → %s is not allowed (Tested NOK only from Uploaded, and back only to Uploaded)'
                             % (u['state'], new_value))
        if new_value == TESTED_NOK and not reason:
            raise StateError('Tested NOK needs a reason: what did not work in the test on the machine', 400)
    elif DISAPPROVED in (u['state'], new_value):
        if not (new_value == DISAPPROVED and u['state'] in ('Proposal', 'Approved')
                or u['state'] == DISAPPROVED and new_value == 'Proposal'):
            raise StateError('transition %s → %s is not allowed (Disapproved only from Proposal or Approved, '
                             'and back only to Proposal)' % (u['state'], new_value))
        if new_value == DISAPPROVED and not reason:
            raise StateError('Disapproved needs a reason: why the edit is rejected (the AI reads it to propose a fix)', 400)
    else:
        i, j = STATES.index(u['state']), STATES.index(new_value)
        if abs(i - j) != 1:
            raise StateError('transition %s → %s is not allowed (only one step forward or back)' % (u['state'], new_value))
        if new_value == 'Checked' and j > i and not (checked_allowed(u) or reason):
            raise StateError('Checked only after an export check with a match (Check / POST /api/check), or by hand with a '
                             'reason: what a person checked in TIA, e.g. {"state": "Checked", "reason": "texts checked on '
                             'the screen, the MISMATCH is the line break"}')
    h = {'state': new_value, 'time': now(), 'by': by or 'user'}
    if new_value == 'Signed' and reason:              # M1: a write outside the editor's Upload, as the AI described it
        h['reason'] = reason
    if new_value == 'Checked' and reason and u['state'] == 'Signed':     # D20c: a manual check, also over a false MISMATCH
        h['reason'] = 'checked by hand: ' + reason
        u.setdefault('checks', []).append({'time': h['time'], 'match': True, 'export_ts': '', 'by': h['by'],
                                           'note': 'by hand: ' + reason})
    if new_value in (DISAPPROVED, TESTED_NOK):
        h['reason'] = reason
    if new_value == DISAPPROVED:
        u['disapproved'] = dict(h)                    # the latest rejection stays readable after a reopen
    forward = u['state'] != DISAPPROVED and rank(new_value) > rank(u['state'])
    if forward and new_value in ('Uploaded', 'Tested', TESTED_NOK):
        h['version'] = (new_value != 'Uploaded' and (u.get('uploaded') or {}).get('version')) or version
        if not h['version']:
            raise StateError('%s needs the project version V<1>.<2>.<3> (3rd number = one change, 2nd = a '
                             'larger set of functions, 1st = release), confirmed by a person — pass it (proposals: '
                             '"versions" of GET /api/edits/<id>), e.g. '
                             '{"state": "%s", "version": "V1.0.1"}' % (new_value, new_value), 400)
        u[_record(new_value)] = dict(h)               # u['uploaded'] / u['tested'] / u['tested_nok']: {version, time, by}
    elif u['state'] in ('Uploaded', 'Tested', TESTED_NOK):    # a step back: the record of the state left no longer holds
        u.pop(_record(u['state']), None)
    u['state'] = new_value
    u.setdefault('history', []).append(h)


def mark_reverted(u, rev, by):
    """P8: the revert edit rev went Uploaded -> u (Uploaded / Tested / Tested NOK) becomes Reverted with rev's version, time
    and id; the state it left is kept for a step back of rev (unmark_reverted). Other states: nothing (-> False)."""
    if u['state'] not in ('Uploaded', 'Tested', TESTED_NOK):
        return False
    h = {'state': REVERTED, 'time': now(), 'by': by or 'editor', 'version': rev['uploaded']['version'],
         'edit': rev['id'], 'reason': 'reverted by %s (uploaded %s)' % (rev['id'], rev['uploaded']['version'])}
    u['reverted'] = dict(h, **{'from': u['state']})
    u['state'] = REVERTED
    u.setdefault('history', []).append(h)
    return True


def unmark_reverted(u, rev, by):
    """rev stepped back from Uploaded: u returns to the state it had before it was marked Reverted by rev."""
    if u['state'] != REVERTED or (u.get('reverted') or {}).get('edit') != rev['id']:
        return False
    back = u.pop('reverted')['from']
    u['state'] = back
    u.setdefault('history', []).append({'state': back, 'time': now(), 'by': by or 'editor', 'edit': rev['id'],
                                        'reason': 'no longer reverted: %s went back from Uploaded' % rev['id']})
    return True

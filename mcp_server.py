"""BetterTIA Editor as an MCP server — stdio, JSON-RPC 2.0, one message per line, standard library only.

An AI client (Claude Code, Cursor, anything that speaks MCP) starts this script; it talks to an editor that is
already running (server.py) over its HTTP API:

    python mcp_server.py [--server http://localhost:8765] [--heartbeat 15]

On `initialize` it registers the client on the editor (POST /api/ai/clients, the status bar shows
"AI: connected: <client name>"), refreshes that every --heartbeat seconds and on every tool call, and unregisters
when stdin closes. No state of its own: everything goes through the editor's HTTP API.

Approving a change and writing it into the PLC project (Upload) are human steps in the editor's UI and are not tools.
`set_state` moves an edit or a group one step along the chain on a person's instruction (never to Approved; to Signed only
with a reason, after a write outside the editor's Upload); a match of `run_check` moves a Signed edit to Checked by itself.
"""
import argparse
import base64
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

import screenshot as shot
from procedure import where
from state import ALL_STATES

PROTOCOL = '2025-06-18'
VERSION = '0.1'


class ToolError(Exception):
    pass


class Editor:
    """HTTP client of a running editor; every failure is a ToolError with a readable message."""

    def __init__(self, url):
        self.url = url.rstrip('/')

    def req(self, method, path, body=None, timeout=120):
        r = urllib.request.Request(self.url + path, method=method, headers={'Content-Type': 'application/json'},
                                   data=json.dumps(body).encode('utf-8') if body is not None else None)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as f:
                t = f.read().decode('utf-8')
                return t if f.headers.get_content_type() == 'text/markdown' else json.loads(t)
        except urllib.error.HTTPError as e:
            try:
                message = json.loads(e.read().decode('utf-8')).get('error')
            except ValueError:
                message = None
            raise ToolError('HTTP %d on %s %s: %s' % (e.code, method, path.split('?')[0], message or e.reason))
        except (urllib.error.URLError, OSError) as e:
            raise ToolError('the editor is not reachable at %s (%s) — start it first: python server.py --export-root '
                            '<folder> --data <folder>' % (self.url, getattr(e, 'reason', e)))

    def get(self, path, **query):
        query = {k: v for k, v in query.items() if v not in (None, '')}
        return self.req('GET', path + ('?' + urllib.parse.urlencode(query) if query else ''))


def q(x):
    return urllib.parse.quote(str(x), safe='')


# ---------- tools ----------

def list_projects(e, a):
    p, st = e.get('/api/projects'), e.get('/api/tia/status')
    return {'projects': [{k: x.get(k) for k in ('name', 'source', 'latest_export', 'exports', 'edits', 'tia')}
                         for x in p['projects']],
            'tia': {k: st.get(k) for k in ('tia', 'project', 'project_path', 'writer', 'reader', 'ai')}}


def list_blocks(e, a):
    return e.get('/api/blocks', project=a['project'], ts=a.get('export_ts'))


def get_network(e, a):
    n = e.get('/api/network', project=a['project'], block=a['block'], nw=a['nw'], ts=a.get('export_ts'))
    for k in ('drawing', 'layout'):                       # SVG geometry: large and useless to a model
        n.pop(k, None)
    if n.get('as_lad'):
        n['as_lad'].pop('drawing', None)
    return n


def _summary(u):
    k = u.get('checks') or []
    return {'id': u['id'], 'project': u['project'], 'kind': u.get('kind', 'network'), 'round': u.get('round'),
            'block': u['block'], 'nw': u['nw'], 'where': where(u),
            'title': u.get('title'), 'language': u.get('language'), 'f': u.get('f'), 'state': u['state'],
            'author': u.get('author'), 'time': u.get('time'), 'note': u.get('note'),
            'disapproved': u.get('disapproved'), 'last_check': k[-1] if k else None,
            'uploaded': u.get('uploaded'), 'tested': u.get('tested'), 'tested_nok': u.get('tested_nok'),
            **{k: u[k] for k in ('reverted', 'revert_of', 'reverts', 'adopt_of', 'adopts') if u.get(k)}}     # P8


def list_edits(e, a):
    if a.get('project'):
        edits = e.get('/api/state', project=a['project'])['edits']
    else:
        edits = [u for p in e.get('/api/state')['projects'] for u in p['edits']]
    return {'edits': [_summary(u) for u in edits if not a.get('state') or u['state'] == a['state']]}


def get_edit(e, a):
    d = e.get('/api/edits/' + q(a['id']))
    return {'edit': d['edit'], 'diff': d.get('diff'), 'errors': d.get('errors'), 'warnings': d.get('warnings'),
            'next': d.get('next'), 'previous': d.get('previous'), 'checked_allowed': d.get('checked_allowed'),
            'versions': d.get('versions'),
            'tia': d.get('tia'), 'procedure': e.get('/api/edits/%s/procedure' % q(a['id']))['markdown'],
            'url': '%s/?edit=%s' % (e.url, q(a['id']))}


KIND_FIELDS = {'network': ('nw',), 'interface': ('section', 'members'), 'new_network': ('after_nw', 'title', 'after'),
               'delete_network': ('nw',), 'delete_member': ('names',), 'texts': ('texts',), 'tags': ('tags',)}
OPTIONAL = ('after', 'comment', 'language', 'title_after', 'comment_after', 'hmi', 'plc')


def propose_edit(e, a, client=None):
    kind = a.get('kind') or 'network'
    if kind not in KIND_FIELDS:
        raise ToolError('kind must be one of %s' % ', '.join(KIND_FIELDS))
    missing = [k for k in KIND_FIELDS[kind] if a.get(k) in (None, '')]
    if missing:
        raise ToolError('kind %s needs: %s' % (kind, ', '.join(missing)))
    body = {k: a[k] for k in KIND_FIELDS[kind] + OPTIONAL if a.get(k) is not None}
    u = e.req('POST', '/api/edits', dict(body, project=a['project'], round=a['round'], block=a['block'], kind=kind,
                                         note=a.get('note') or '', by=a.get('by') or (client or {}).get('name') or 'AI'))
    d = e.get('/api/edits/' + q(u['id']))
    return {'id': u['id'], 'state': u['state'], 'errors': d.get('errors'), 'warnings': d.get('warnings'),
            'url': '%s/?edit=%s' % (e.url, q(u['id']))}


def propose_revert(e, a, client=None):
    """P8 a: a new Proposal writing back the edit's "before" (a group member: the whole group, in reverse order)."""
    body = {k: a[k] for k in ('note', 'round') if a.get(k)}
    r = e.req('POST', '/api/edits/%s/revert' % q(a['id']), dict(body, by=a.get('by') or (client or {}).get('name') or 'AI'))
    return {'edits': [{'id': u['id'], 'state': u['state'], 'kind': u.get('kind'), 'revert_of': u.get('revert_of'),
                       'group': (u.get('group') or {}).get('id'), 'url': '%s/?edit=%s' % (e.url, q(u['id']))} for u in r['edits']]}


def propose_adopt(e, a, client=None):
    """P8 b: a new Proposal taking the network as it is in TIA now (a change made by hand) into the editor."""
    body = {k: a[k] for k in ('note', 'round', 'export_ts') if a.get(k)}
    u = e.req('POST', '/api/edits/%s/adopt' % q(a['id']), dict(body, by=a.get('by') or (client or {}).get('name') or 'AI'))
    return {'id': u['id'], 'state': u['state'], 'adopt_of': u['adopt_of'], 'url': '%s/?edit=%s' % (e.url, q(u['id']))}


def update_edit(e, a):
    r = e.req('POST', '/api/edits/%s/after' % q(a['id']),
              {k: a.get(k) for k in ('after', 'note', 'section', 'members', 'title', 'comment', 'title_after', 'comment_after',
                                     'texts', 'tags')})
    return {'id': r['edit']['id'], 'state': r['edit']['state'], 'errors': r['errors']}


def delete_edit(e, a):
    return e.req('DELETE', '/api/edits/%s%s' % (q(a['id']), '?force=1' if a.get('force') else ''))


def cleanup_edits(e, a):
    return e.req('POST', '/api/cleanup', {k: a[k] for k in ('project', 'states', 'group', 'card', 'older_than_days', 'all', 'dry_run', 'force')
                                          if k in a})


def list_groups(e, a):
    return e.get('/api/groups' + ''.join('%s%s=%s' % ('&' if i else '?', k, q(a[k]))
                                          for i, k in enumerate([k for k in ('project', 'card', 'state') if a.get(k)])))


def update_group(e, a):
    return e.req('POST', '/api/groups/' + q(a['id']), {k: a[k] for k in ('name', 'card', 'card_title') if k in a})


def create_group(e, a):
    g = e.req('POST', '/api/groups', {'edit_ids': a['edit_ids'], 'name': a.get('name') or '', 'card': a.get('card') or '',
                                         'card_title': a.get('card_title') or ''})
    return dict(g, url='%s/?group=%s' % (e.url, q(g['id'])))


def get_group(e, a):
    g = e.get('/api/groups/' + q(a['id']))
    return dict(g, procedure=e.get('/api/groups/%s/procedure' % q(a['id']))['markdown'], url='%s/?group=%s' % (e.url, q(a['id'])))


def run_check(e, a):
    if bool(a.get('id')) == bool(a.get('group')):
        raise ToolError('give exactly one of id (an edit) or group')
    if a.get('group'):                                        # D25: each block export parsed once, the checks saved once
        r = e.req('POST', '/api/groups/%s/check-export' % q(a['group']), {})
        return {'match': r['match'], 'results': r['results']}
    r = e.req('POST', '/api/edits/%s/check-export' % q(a['id']), {'export_ts': a['export_ts']} if a.get('export_ts') else {})
    return {k: r.get(k) for k in ('match', 'export_ts', 'nw_export', 'note', 'diffs')} | {'state': r['edit']['state']}


def set_state(e, a, client=None):
    if bool(a.get('id')) == bool(a.get('group')):
        raise ToolError('give exactly one of id (an edit) or group')
    if a.get('state') == 'Approved':                          # M1: approving is a person's step in the editor's UI
        raise ToolError('Approved is never set by the AI: a person approves the proposal in the editor (Approve). '
                        'Ask the person to approve it there.')
    if a.get('state') == 'Signed' and not str(a.get('reason') or '').strip():
        raise ToolError("Signed through set_state only after the person's approved change was written into TIA another way "
                        "(the Writer, because the editor's Upload could not): pass reason = what was written and how. An "
                        "Upload in the editor sets Signed by itself.")
    body = {k: a[k] for k in ('state', 'by', 'reason', 'version') if a.get(k)}
    body.setdefault('by', (client or {}).get('name') or 'AI')
    r = e.req('POST', '/api/%s/%s/state' % (('edits', q(a['id'])) if a.get('id') else ('groups', q(a['group']))), body)
    out = {'id': a.get('id') or a['group'], 'state': r.get('state')}
    if a['state'] in ('Uploaded', 'Tested', 'Tested NOK'):    # the version recorded (a group: its members')
        k = a['state'].lower().replace(' ', '_')
        out['version'] = ', '.join(sorted({x[k]['version'] for x in ([r] if a.get('id') else r.get('members') or []) if x.get(k)}))
    return out


def get_procedure(e, a):
    return e.get('/api/edits/%s/procedure' % q(a['id']))['markdown']


def tia_status(e, a):
    return e.req('POST', '/api/tia/status', {}) if a.get('refresh') else e.get('/api/tia/status')


def take_snapshot(e, a):
    return e.req('POST', '/api/projects/%s/snapshot' % q(a['project']), {})['job']


def get_job(e, a):
    return e.get('/api/jobs/' + q(a['id']))


def take_screenshot(e, a):
    if a.get('edit'):
        page = {'edit': a['edit']}
    elif a.get('project') and a.get('screen'):
        page = {'project': a['project'], 'screen': a['screen']}
    elif a.get('project') and a.get('block') and a.get('nw'):
        page = {'project': a['project'], 'block': a['block'], 'nw': a['nw']}
    else:
        raise ToolError('give edit, project + screen, or project + block + nw')
    if a.get('edit'):                                     # unknown edit / block -> a clear error instead of a blank PNG
        e.get('/api/edits/' + q(a['edit']))
    elif a.get('screen'):
        e.get('/api/hmi/screen', project=a['project'], screen=a['screen'])
    else:
        e.get('/api/block', project=a['project'], block=a['block'])
    light = a.get('theme') == 'light'
    url = '%s/?%s' % (e.url, urllib.parse.urlencode(dict(page, screenshot=1, theme='light' if light else 'dark')))
    fd, out = tempfile.mkstemp(suffix='.png', prefix='tiac_ai_')
    os.close(fd)
    try:
        try:
            shot.screenshot(url, out, int(a.get('width') or 1400), int(a.get('height') or 900), light)
        except (RuntimeError, OSError, ValueError) as err:
            raise ToolError('screenshot failed: %s — screenshot.py needs Google Chrome or Microsoft Edge installed '
                            '(headless); without it read the model with get_network / get_edit' % err)
        with open(out, 'rb') as f:
            png = base64.b64encode(f.read()).decode('ascii')
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
    return [{'type': 'image', 'data': png, 'mimeType': 'image/png'}, {'type': 'text', 'text': url}]


def get_changelog(e, a):
    return e.get('/api/projects/%s/changelog' % q(a['project']), format='md' if a.get('format') == 'md' else None,
                 since=a.get('since'), until=a.get('until'))


def list_snapshots(e, a):
    return e.get('/api/projects/%s/snapshots' % q(a['project']))


def compare_snapshots(e, a):
    return e.get('/api/projects/%s/compare' % q(a['project']), block=a.get('block'), **{'from': a['from'], 'to': a['to']})


def compare_exports(e, a):
    return e.get('/api/compare-exports', project=a.get('project'), block=a.get('block'), detail=a.get('detail'),
                 a=a['a'], b=a['b'])


def list_screens(e, a):
    return e.get('/api/hmi/screens', project=a['project'], export_ts=a.get('export_ts'))


def get_screen(e, a):
    return e.get('/api/hmi/screen', project=a['project'], screen=a['screen'], export_ts=a.get('export_ts'))


def list_presets(e, a):
    return e.get('/api/hmi/presets')


def propose_screen(e, a, client=None):
    new = a.get('new')
    if new is None:                                       # a screen the export does not have is a new one
        try:
            e.get('/api/hmi/screen', project=a['project'], screen=a['screen'])
            new = False
        except ToolError:
            new = True
    if new and not a.get('after') and not a.get('preset'):
        raise ToolError('a new screen needs after (a screen model) or preset (see list_presets)')
    body = dict(project=a['project'], round=a['round'], kind='hmi_screen', screen=a['screen'], new=new, hmi=a.get('hmi'),
                after=a.get('after'), preset=a.get('preset'), params=a.get('params'), note=a.get('note') or '',
                by=a.get('by') or (client or {}).get('name') or 'AI')
    u = e.req('POST', '/api/edits', {k: v for k, v in body.items() if v is not None})
    d = e.get('/api/edits/' + q(u['id']))
    return {'id': u['id'], 'state': u['state'], 'new': new, 'errors': d.get('errors'), 'warnings': d.get('warnings'),
            'changes': d.get('screen_diff'), 'upload_note': d.get('upload_note'), 'url': '%s/?edit=%s' % (e.url, q(u['id']))}


def _schema(props, required=()):
    return {'type': 'object', 'properties': props, 'required': list(required), 'additionalProperties': False}


S, I, B = {'type': 'string'}, {'type': 'integer', 'minimum': 1}, {'type': 'boolean'}
MODEL = {'type': 'object', 'description': 'network model: LAD {elements, rungs} or FBD {language: "FBD", elements}; '
                                          'start from get_network, keep the ids of kept elements, new ids for new ones'}
TS = {'type': 'string', 'description': 'export timestamp YYYYMMDD-HHMMSS (default: the newest export of the block)'}
HMI_TS = {'type': 'string', 'description': 'HMI export timestamp YYYYMMDD-HHMMSS (default: the newest HMI export)'}
KIND = {'type': 'string', 'enum': list(KIND_FIELDS),
        'description': 'what the edit changes (default network)'}
TITLE_AFTER = {'type': 'string', 'description': 'network edit: the new network title ("" = keep the current one); name the function, no Deck card numbers'}
COMMENT_AFTER = {'type': 'string', 'description': 'network edit: the new network comment ("" = keep the current one); describe the function or give warnings, not our solution (that goes to the edit note)'}
SECTION = {'type': 'string', 'enum': ['Input', 'Output', 'InOut', 'Static', 'Temp', 'Constant'],
           'description': 'interface section the members are added to'}
MEMBERS = {'type': 'array', 'description': 'interface members to add (adding only; removing = kind delete_member, changing is not offered)',
           'items': {'type': 'object', 'required': ['name', 'type'], 'properties': {
               'name': S, 'type': S, 'comment': S, 'initial': {'type': 'string', 'description': 'start value'}}}}

NAMES = {'type': 'array', 'items': S, 'description': 'delete_member: names of interface members of one section to delete; '
                                                  'refused while a network of the block still uses one'}
TEXTS = {'type': 'array', 'description': 'texts: title / comment changes of many networks of the block ("" or missing = keep)',
         'items': {'type': 'object', 'required': ['nw'], 'properties': {'nw': I, 'title_after': TITLE_AFTER,
                                                                       'comment_after': COMMENT_AFTER}}}
TAGS = {'type': 'array', 'description': 'tags: the tags of the table `block` to change, each one: a new name and/or a new comment '
                                        '(PLC only), or delete: true (only an unused tag; the Upload checks it in TIA)',
        'items': {'type': 'object', 'required': ['name'], 'properties': {
            'name': S, 'new_name': {'type': 'string', 'description': 'unique in the PLC / HMI'},
            'comment_after': {'type': 'string', 'description': 'PLC tags: the new comment (its first language)'},
            'delete': B}}}

TOOLS = [
    ('list_projects', 'Projects in the editor with their exports, edits by state and the TIA Portal status.',
     _schema({}), list_projects),
    ('list_blocks', 'Blocks of a project: file name (use it as `block`), number, kind, language, title, network count.',
     _schema({'project': S, 'export_ts': TS}, ['project']), list_blocks),
    ('get_network', 'One network: elements, rungs (LAD) or signals (FBD), title, language, F-block flag, as_lad for '
                    'pure bit-logic FBD.',
     _schema({'project': S, 'block': S, 'nw': I, 'export_ts': TS}, ['project', 'block', 'nw']), get_network),
    ('list_edits', 'Edits (changes) with their state, optionally filtered by project and state.',
     _schema({'project': S, 'state': {'type': 'string', 'enum': ALL_STATES}}), list_edits),
    ('get_edit', 'One edit: before/after models, diff marks, rule errors, checks, writes, history and the TIA steps. '
                 'In state Disapproved, edit.disapproved.reason says why a person rejected it — fix that with update_edit.',
     _schema({'id': S}, ['id']), get_edit),
    ('propose_edit', 'Create a new edit in state Proposal. kind "network" (default): an "after" model of network nw and/or its new title / comment '
                     '(title_after, comment_after). '
                     'kind "interface": add members to one section of the block interface (section + members). '
                     'kind "new_network": a new network after NW after_nw (0 = at the start) with a unique title, '
                     'optional comment and language (LAD/FBD, default the block language) and its "after" model. '
                     'kind "delete_network": delete network nw (the networks after it move up). '
                     'kind "delete_member": delete interface members (names, one section) no network uses any more. '
                     'kind "texts": new titles / comments of many networks of the block in one edit (texts). '
                     'kind "tags": rename / comment / delete tags of one tag table — block = the table path (e.g. '
                     '"Default tag table"), hmi = the HMI device for an HMI tag table, plc = the PLC when several have the '
                     'table; a safety tag is refused by the Upload. '
                     'Returns the id, LAD/FBD rule errors and warnings (e.g. a #operand missing from the interface). '
                     'A human reviews and approves it in the editor.',
     _schema({'project': S, 'round': {'type': 'string', 'description': 'round / topic the edit belongs to'},
              'block': S, 'kind': KIND, 'nw': I, 'after': MODEL, 'note': S,
              'section': SECTION, 'members': MEMBERS, 'names': NAMES, 'texts': TEXTS, 'tags': TAGS,
              'hmi': {'type': 'string', 'description': 'tags: the HMI device of an HMI tag table (missing = a PLC tag table)'},
              'plc': {'type': 'string', 'description': 'tags: the PLC (export folder) when several PLCs have the table'},
              'after_nw': {'type': 'integer', 'minimum': 0, 'description': 'new_network: the network it follows (0 = at the start)'},
              'title': {'type': 'string', 'description': 'new_network: title (unique in the block)'},
              'comment': {'type': 'string', 'description': 'new_network: network comment'},
              'language': {'type': 'string', 'enum': ['LAD', 'FBD'], 'description': 'new_network: default the block language'},
              'title_after': TITLE_AFTER, 'comment_after': COMMENT_AFTER,
              'by': {'type': 'string', 'description': 'author shown in the history (default: the client name)'}},
             ['project', 'round', 'block']), propose_edit),
    ('propose_revert', 'Propose the revert of an edit in Uploaded, Tested or Tested NOK (a group member: the whole group, '
                       'as a new group in reverse order): new Proposal(s) whose "after" is the edit\'s "before". It goes the '
                       'normal way — a person may change and must approve it, then Upload, Check, Uploaded; when the revert '
                       'is Uploaded the original edit becomes Reverted (with the version). Only on a person\'s instruction.',
     _schema({'id': S, 'note': S, 'round': S, 'by': S}, ['id']), propose_revert),
    ('propose_adopt', 'Adopt a change made by hand in TIA: when the edit\'s network (written: Signed … Tested NOK) in the '
                      'newest export (or export_ts) differs from its "after", a new network Proposal with before = the '
                      'edit\'s "after" and after = the network in TIA. A person may change and must approve it; unchanged, '
                      'nothing is written — run_check with a fresh export (taken after the approval) moves it Approved → '
                      'Signed ("already in TIA (adopted)") → Checked; changed, it is uploaded as usual.',
     _schema({'id': S, 'export_ts': TS, 'note': S, 'round': S, 'by': S}, ['id']), propose_adopt),
    ('update_edit', 'Change a Proposal: the "after" model of a network edit, the members/section of an interface edit, '
                    'the texts of a texts edit, the tags of a tags edit, and the note. A Disapproved edit goes back to '
                    'Proposal with the change.',
     _schema({'id': S, 'after': MODEL, 'note': S, 'section': SECTION, 'members': MEMBERS, 'texts': TEXTS, 'tags': TAGS,
              'title': {'type': 'string', 'description': 'new_network: title'},
              'comment': {'type': 'string', 'description': 'new_network: comment'},
              'title_after': TITLE_AFTER, 'comment_after': COMMENT_AFTER}, ['id']), update_edit),
    ('delete_edit', 'Delete an edit from the editor (the changelog records it; TIA is not touched). Proposal, Approved and '
                    'Disapproved only by default; force=true also deletes a Signed/Checked/Uploaded/Tested edit. '
                    'Only on a person\'s explicit instruction.',
     _schema({'id': S, 'force': {'type': 'boolean', 'description': 'also an edit already written to TIA'}}, ['id']), delete_edit),
    ('cleanup_edits', 'Delete many edits by filter (project, states, group, card, older_than_days, or all=true); e.g. Tested '
                      'edits tested 2+ days ago: states=["Tested"], older_than_days=2. dry_run (default true) only '
                      'lists what would be deleted; dry_run=false deletes after a backup of state.json; force=true is needed '
                      'for edits already written to TIA (only the editor state goes, TIA is not touched). Only on a '
                      'person\'s explicit instruction.',
     _schema({'project': S, 'states': {'type': 'array', 'items': S}, 'group': S, 'card': S, 'all': B,
              'older_than_days': {'type': 'number', 'minimum': 0, 'description': 'only edits that reached their current '
                                  'state at least this many days ago'},
              'dry_run': B, 'force': B}), cleanup_edits),
    ('list_groups', 'Groups of edits, optionally of one project, one Deck card (e.g. #123) or one group state.',
     _schema({'project': S, 'card': S, 'state': S}), list_groups),
    ('update_group', 'Change the name, Deck card (`card`: #123 or a link) or `card_title` of a group; an empty value removes it.',
     _schema({'id': S, 'name': S, 'card': S, 'card_title': S}, ['id']), update_group),
    ('create_group', 'Group edits that make one change together (e.g. interface members + new networks + changes of one '
                     'block), in the order they are made. The group has one state (the lowest of its members); a person '
                     'moves, uploads and checks it as a whole in the editor.',
     _schema({'edit_ids': {'type': 'array', 'items': S, 'minItems': 2, 'description': 'edit ids in order'},
              'name': {'type': 'string', 'description': 'short name of the change'},
              'card': {'type': 'string', 'description': 'Deck card of the group (#123 or a link)'},
              'card_title': {'type': 'string', 'description': 'title of the card'}}, ['edit_ids']), create_group),
    ('get_group', 'One group: members in order with their states, the common state, F-block note and the TIA steps of '
                  'all members (markdown).', _schema({'id': S}, ['id']), get_group),
    ('run_check', 'Compare an export (newest or given) with the edit\'s "after" model and record the check; with group '
                  'instead of id every member against the newest export of its block (much faster than one call per edit).',
     _schema({'id': S, 'group': S, 'export_ts': TS}), run_check),
    ('set_state', 'Move an edit (id) or a whole group (group) one step along Proposal → Approved → Signed → Checked → Uploaded → '
                  'Tested, one step back, or to Disapproved (needs a reason). From Uploaded also to "Tested NOK" (P9: the test '
                  'on the machine failed) with reason = what did not work, only on the person\'s report; it records the time and '
                  'the version like Tested, and get_edit / list_edits show it as tested_nok.reason. Never to Approved: a person approves in the editor. '
                  'Signed only with a reason, after the approved change was written into TIA another way than the editor\'s '
                  'Upload (which sets Signed by itself). The editor keeps its transition rules (Checked '
                  'only after a matching run_check, which also sets Checked by itself, or with a reason = a check a person '
                  'made by hand in TIA, also over a false MISMATCH; it is recorded as a manual check). Use it only on a person\'s instruction; '
                  'Uploaded and Tested only on an explicit instruction — they say the change reached the PLC / was tested on it. '
                  'Uploaded records the project version V<1>.<2>.<3> (3rd number = one change, 2nd = a larger set of '
                  'functions, 1st = release; the person confirms it): pass version always - show the person the proposals '
                  '(get_edit / get_group -> versions: current / patch / minor) first; without version Uploaded is refused. Tested records the time and carries the version of the Uploaded. A group moves with one version.',
     _schema({'id': S, 'group': S, 'state': {'type': 'string', 'enum': ALL_STATES}, 'by': {'type': 'string',
              'description': 'who decided (default: the client name)'}, 'reason': {'type': 'string',
              'description': 'required for Disapproved and Tested NOK (what did not work); for Checked: what the person '
                             'checked by hand'}, 'version': {'type': 'string',
              'description': 'project version for Uploaded, e.g. V1.4.2 (1.4.2 is accepted)'}}, ['state']), set_state),
    ('get_procedure', 'Step-by-step instructions for making the edit by hand in TIA Portal (markdown).',
     _schema({'id': S}, ['id']), get_procedure),
    ('tia_status', 'TIA Portal, Writer, Reader and AI client status; refresh=true checks TIA Portal again.',
     _schema({'refresh': B}), tia_status),
    ('take_snapshot', 'Start a background job that exports the whole PLC of a project from TIA Portal; returns the job.',
     _schema({'project': S}, ['project']), take_snapshot),
    ('get_job', 'State and steps of a background job (snapshot).', _schema({'id': S}, ['id']), get_job),
    ('get_changelog', 'What changed in a project and when: edits proposed, state changes (who), writes to TIA, export checks '
                      'and snapshots, oldest first. format "md" = a Markdown table per day.',
     _schema({'project': S, 'format': {'type': 'string', 'enum': ['json', 'md']},
              'since': {'type': 'string', 'description': 'from this time (YYYY-MM-DD[THH:MM:SS] or YYYYMMDD-HHMMSS)'},
              'until': {'type': 'string', 'description': 'up to this time, inclusive (same formats)'}}, ['project']), get_changelog),
    ('list_snapshots', 'Snapshots (Reader exports) of a project, newest first: timestamp, full or partial, block count.',
     _schema({'project': S}, ['project']), list_snapshots),
    ('compare_exports', 'Compare two exports of one block network by network (no TIA): same / changed / added / removed '
                        'networks with MLC ids masked, titles and comments compared separately. a, b = .s7dcl file paths, or '
                        'snapshot timestamps together with project and block. detail "1:1,3:4" (A number:B number) adds a '
                        'unified diff of those pairs; without it the answer stays compact.',
     _schema({'a': S, 'b': S, 'project': S, 'block': S, 'detail': S}, ['a', 'b']), compare_exports),
    ('compare_snapshots', 'Compare two snapshots without TIA Portal: changed blocks and, per block, the networks added / '
                          'removed / changed / moved, with the differences and the edits they match.',
     _schema({'project': S, 'from': {'type': 'string', 'description': 'older snapshot timestamp YYYYMMDD-HHMMSS'},
              'to': {'type': 'string', 'description': 'newer snapshot timestamp YYYYMMDD-HHMMSS'}, 'block': S},
             ['project', 'from', 'to']), compare_snapshots),
    ('list_screens', 'WinCC Unified HMI of a project (newest HMI export or export_ts): screens with size and item count, '
                     'and the HMI tags with their PLC tags.',
     _schema({'project': S, 'export_ts': HMI_TS}, ['project']), list_screens),
    ('get_screen', 'One HMI screen: {name, width, height, background, items: [{name, type, left, top, width, height, text, '
                   'colors, font, bindings: [{property, tag}], events}]}.',
     _schema({'project': S, 'screen': S, 'export_ts': HMI_TS}, ['project', 'screen']), get_screen),
    ('list_presets', 'Presets for new HMI screens (Machine overview, Alarm page, Manual control, Settings) and their params.',
     _schema({}), list_presets),
    ('propose_screen', 'Propose a WinCC Unified screen as an edit in state Proposal: a change of an exported screen ("after" '
                       '= the whole screen model, start from get_screen and keep item names) or a new screen from "after" '
                       'or a preset with params {machine, tags: [tag names], width?, height?, screens?}. Returns the id, the '
                       'changes against the export, rule errors (items outside the screen, unknown tags) and why Upload '
                       'cannot write it if so. A human reviews and approves it in the editor.',
     _schema({'project': S, 'round': {'type': 'string', 'description': 'round / topic the edit belongs to'}, 'screen': S,
              'after': {'type': 'object', 'description': 'screen model {name, width, height, background, items: [...]}'},
              'preset': {'type': 'string', 'enum': ['machine_overview', 'alarm_page', 'manual_control', 'settings']},
              'params': {'type': 'object', 'description': '{machine, tags: [names], width, height, screens: [names]}'},
              'new': {'type': 'boolean', 'description': 'default: true when the HMI export has no screen of this name'},
              'hmi': {'type': 'string', 'description': 'HMI name (default: the HMI of the newest export)'}, 'note': S,
              'by': {'type': 'string', 'description': 'author shown in the history (default: the client name)'}},
             ['project', 'round', 'screen']), propose_screen),
    ('screenshot', 'PNG of an edit (diff), of an HMI screen or of a network as the editor draws it (headless Chrome or Edge).',
     _schema({'edit': S, 'project': S, 'block': S, 'nw': I, 'screen': S, 'width': I, 'height': I,
              'theme': {'type': 'string', 'enum': ['dark', 'light']}}), take_screenshot),
]
BY_NAME = {t[0]: t for t in TOOLS}


def call_tool(e, name, a, client=None):
    """-> MCP tool result {content, isError?}."""
    t = BY_NAME.get(name)
    try:
        if not t:
            raise ToolError('unknown tool %s' % name)
        a = a if isinstance(a, dict) else {}
        missing = [k for k in t[2]['required'] if a.get(k) in (None, '')]
        if missing:
            raise ToolError('missing argument(s): %s' % ', '.join(missing))
        v = t[3](e, a, client) if t[3] in (propose_edit, propose_screen, set_state, propose_revert, propose_adopt) else t[3](e, a)
    except ToolError as err:
        return {'content': [{'type': 'text', 'text': str(err)}], 'isError': True}
    if isinstance(v, list):
        return {'content': v}
    return {'content': [{'type': 'text', 'text': v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=1)}]}


# ---------- registration on the editor ----------

class Presence:
    """Registers the client on the editor and keeps the heartbeat; failures are silent (the editor may start later)."""

    def __init__(self, editor, interval):
        self.e, self.interval, self.id, self.client = editor, interval, uuid.uuid4().hex, None
        self.stop = threading.Event()

    def start(self, client):
        self.client = {'name': str(client.get('name') or 'unknown client'), 'version': str(client.get('version') or '')}
        self.beat()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stop.wait(self.interval):
            self.beat()

    def beat(self):
        if self.client:
            try:
                self.e.req('POST', '/api/ai/clients', dict(self.client, id=self.id), timeout=5)
            except ToolError:
                pass

    def close(self):
        self.stop.set()
        if self.client:
            try:
                self.e.req('DELETE', '/api/ai/clients/' + self.id, timeout=5)
            except ToolError:
                pass


def handle(e, presence, z):
    """One JSON-RPC message -> answer dict, or None for a notification."""
    if 'id' not in z:
        return None                                       # notifications/initialized, cancelled…
    m, p = z.get('method'), z.get('params') or {}
    if m == 'initialize':
        presence.start(p.get('clientInfo') or {})
        res = {'protocolVersion': p.get('protocolVersion') or PROTOCOL, 'capabilities': {'tools': {}},
               'serverInfo': {'name': 'bettertia-editor', 'version': VERSION},
               'instructions': 'BetterTIA Editor at %s: read projects, blocks and networks, propose edits of LAD/FBD '
                               'networks and check exports. Approving and writing to TIA Portal are human steps in the '
                               'editor UI.' % e.url}
    elif m == 'ping':
        res = {}
    elif m == 'tools/list':
        res = {'tools': [{'name': n, 'description': d, 'inputSchema': s} for n, d, s, _ in TOOLS]}
    elif m == 'tools/call':
        presence.beat()
        res = call_tool(e, p.get('name'), p.get('arguments') or {}, presence.client)
    else:
        return {'jsonrpc': '2.0', 'id': z['id'], 'error': {'code': -32601, 'message': 'unknown method %s' % m}}
    return {'jsonrpc': '2.0', 'id': z['id'], 'result': res}


def main(argv=None):
    ap = argparse.ArgumentParser(description='BetterTIA Editor MCP server (stdio)')
    ap.add_argument('--server', default=os.environ.get('TIAC_EDITOR_URL', 'http://localhost:8765'),
                    help='URL of the running editor (default http://localhost:8765)')
    ap.add_argument('--heartbeat', type=float, default=15, help='heartbeat interval to the editor (s)')
    a = ap.parse_args(argv)
    e = Editor(a.server)
    presence = Presence(e, a.heartbeat)
    out = sys.stdout.buffer
    try:
        for line in sys.stdin.buffer:
            if not line.strip():
                continue
            try:
                z = json.loads(line.decode('utf-8'))
            except ValueError:
                r = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'parse error'}}
            else:
                r = handle(e, presence, z) if isinstance(z, dict) else None
            if r is not None:
                out.write((json.dumps(r, ensure_ascii=False) + '\n').encode('utf-8'))
                out.flush()
    finally:
        presence.close()


if __name__ == '__main__':
    sys.exit(main())

"""TIAC_Editor — local server (Python stdlib): network viewer for Reader exports, change tree and states.

python server.py --port 8765 --export-root <folder> --data <folder>
"""
import argparse
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import textwrap
import threading
import time
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

import fbd
import catalog
import hmi
import layout
import mcp_client
import model
import netdiff
import procedure
import diff
import s7dcl
import s7dcl_write
import simaticml
import state
import tags

TS = re.compile(r'^\d{8}-\d{6}$')
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web')


def export_index(root):
    """{project: {ts: {block: path}}} — only timestamp folders that contain .s7dcl files."""
    res = {}
    if not os.path.isdir(root):
        return res
    for project in sorted(os.listdir(root)):
        x = project_index(root, project)
        if x:
            res[project] = x
    return res


_INDEX = {}                          # snapshot folder -> (mtime, {block: path})


def project_index(root, project):
    """{ts: {block: path}} of one project folder <root>/<project> (do not change the dicts: they are cached).
    shortcut: a snapshot folder other than the newest is walked again only when its own mtime changes (not a deeper one)
    — exports always go into a new folder; drop the cache if snapshots are ever edited in place."""
    res, pd = {}, os.path.join(root, project)
    if not os.path.isdir(pd):
        return res
    folders = sorted(ts for ts in os.listdir(pd) if TS.match(ts))
    for ts in folders:
        folder = os.path.join(pd, ts)
        mt, c = os.path.getmtime(folder), _INDEX.get(folder)
        if not c or c[0] != mt or ts == folders[-1]:  # the newest one may still be being written
            blocks = {}
            for dp, _, files in os.walk(folder):
                for f in files:
                    if f.endswith('.s7dcl'):
                        blocks.setdefault(f[:-6], os.path.join(dp, f))
            c = _INDEX[folder] = (mt, blocks)
        if c[1]:
            res[ts] = c[1]
    return res


def project_root(root, data, project):
    """Export root of a project: from the registry, otherwise the server's default --export-root. The name is checked:
    it is joined into paths."""
    if project:
        state.check_name(project)
    try:
        return next((p['export_root'] for p in state.registry(data) if p['name'] == project), root)
    except (OSError, ValueError, KeyError, TypeError):
        return root


def all_exports(root, data):
    """{project: {ts: {block: path}}} of the default export root plus the registered projects with their own root."""
    res = export_index(root)
    try:
        reg = state.registry(data)
    except (OSError, ValueError):
        reg = []
    for p in reg:
        if os.path.normcase(os.path.abspath(p.get('export_root') or root)) != os.path.normcase(os.path.abspath(root)):
            x = project_index(p['export_root'], p['name'])
            if x:
                res[p['name']] = x
            else:
                res.pop(p['name'], None)
    return res


def find_block(root, project, block, ts=None):
    """-> (ts, path, blocks) of the newest export with the block; blocks = newest copies of all project blocks up to ts
    (so a partial export finds instance DBs and FCs in an older one). Names come only from the index (no paths built from the URL)."""
    exp = project_index(root, project)
    if not exp:
        raise KeyError('unknown project')
    for t in sorted(exp, reverse=True):
        if (ts is None or t == ts) and block in exp[t]:
            blocks = {}
            for x in sorted(exp):
                if x <= t:
                    blocks.update(exp[x])
            return t, exp[t][block], blocks
    raise KeyError('block not in the export')


def _load(root, project, block, ts=None):
    t, fpath, blocks = find_block(root, project, block, ts)
    b = s7dcl.load_block(fpath)

    fc = set()

    def find_db(display_name):
        x = blocks.get(display_name) and catalog._read_cache(blocks[display_name], lambda c: catalog.interface(s7dcl.read(c)))
        if x:
            if x['kind'] == 'FC':
                fc.add(display_name)
            return x['instance_type']
    s7dcl.fill_fb_types(b, find_db)
    for nw in b['networks']:                          # "FC"(…) is an FC call, not an FB instance
        for p in nw.get('elements', []):
            if p.get('call') == 'fb' and (p['instance'] or '').strip('"') in fc:
                p.update(call='fc', name=p['instance'].strip('"'), instance=None)
    return t, b


def api_exports(root, data=''):
    res = []
    for project, exp in all_exports(root, data).items():
        latest = {}
        for ts in sorted(exp):
            for block in exp[ts]:
                latest[block] = ts
        res.append({'project': project,
                    'exports': [{'ts': ts, 'block_count': len(b)} for ts, b in sorted(exp.items(), reverse=True)],
                    'blocks': [{'block': k, 'ts': v} for k, v in sorted(latest.items())]})
    return {'export_root': root, 'projects': res}


def api_block(root, project, block, ts=None):
    t, b = _load(root, project, block, ts)
    return {'project': project, 'ts': t, 'block': b['name'], 'file': block, 'kind': b['kind'],
            'number': b['number'], 'language': b['language'], 'title': b['title'],
            'networks': [dict({'nw': n['nw'], 'language': n['language'], 'title': n['title']}, **{k: v for k, v in n.items() if k.endswith(('_ambiguous', '_candidates'))}) for n in b['networks']]}


def api_blocks(root, project, ts=None):
    """Headers of all blocks (the newest copy of each, or the blocks of export ts) in one request (MCP list_blocks);
    only the block header is parsed."""
    exp = project_index(root, project)
    if not exp:
        raise KeyError('unknown project')
    if ts and ts not in exp:
        raise KeyError('project %s has no export %s (exports: %s)' % (project, ts, ', '.join(sorted(exp))))
    files = {}
    for t in sorted(exp):
        if not ts or t == ts:
            files.update({b: (t, f) for b, f in exp[t].items()})
    res = []
    for block, (t, fpath) in sorted(files.items()):
        try:
            text = s7dcl.read(fpath)
            m = re.search(r'^[ \t]*(?:NETWORK|BEGIN)[ \t]*$', text, re.M)
            b = s7dcl.parse_block(text[:m.start()] if m else text)
        except (s7dcl.SourceParseError, OSError, UnicodeDecodeError) as e:
            res.append({'block': block, 'error': str(e)})
            continue
        res.append({'block': block, 'name': b['name'], 'kind': b['kind'], 'number': b['number'], 'language': b['language'],
                    'title': s7dcl.text_mlc(s7dcl.load_s7res(fpath[:-6] + '.s7res'), b['attributes'].get('S7_BlockTitle')),
                    'networks': len(re.findall(r'^[ \t]*NETWORK[ \t]*$', text, re.M)), 'export_ts': t})
    return {'project': project, 'export_ts': ts or 'newest export of each block', 'blocks': res}


def api_network(root, project, block, nw, ts=None, width=0):
    t, b = _load(root, project, block, ts)
    if not 1 <= nw <= len(b['networks']):
        raise KeyError('network does not exist')
    n = b['networks'][nw - 1]
    res = {'project': project, 'ts': t, 'block': b['name'], 'file': block, 'kind': b['kind'],
           'number': b['number'], 'nw': nw, 'language': n['language'], 'title': n['title'], **{k: v for k, v in n.items() if k.endswith(('_ambiguous', '_candidates'))},
           'f': b['attributes'].get('S7_Safety') == 'TRUE',
           'comment': n['comment'], 'elements': n.get('elements', []), 'rungs': n.get('rungs', []),
           'wires': s7dcl.wires(n) if n['language'] == 'LAD' else [],
           'layout': None, 'drawing': None, 'warnings': []}
    if n['language'] == 'FBD' and 'elements' in n:
        res.update(rungs=[], signals=fbd.signals(n['elements']))
        try:
            res['layout'], res['drawing'] = fbd.layout(n['elements'], width)
        except fbd.LayoutError as e:
            res['warnings'].append('FBD layout failed (%s) — showing the text.' % e)
            res['text'] = textwrap.dedent(n['text']).strip(chr(10))
        lad = fbd.as_lad(n['elements'])                  # read-only: pure bit logic
        if lad:
            try:
                res['as_lad'] = {'elements': lad[1], 'rungs': lad[0], 'drawing': layout.layout(lad[0], lad[1], width)[1]}
            except layout.LayoutError:
                pass
        return res
    if n['language'] != 'LAD':
        res['warnings'].append('Network in %s — only LAD and FBD are drawn.' % (n['language'] or '?')
                               if not n.get('error') else 'FBD network cannot be read (%s) — showing the text.' % n['error'])
        res['text'] = textwrap.dedent(n['text']).strip(chr(10))
        return res
    try:
        res['layout'], res['drawing'] = layout.layout(n['rungs'], n['elements'], width)
    except layout.LayoutError as e:
        res['warnings'].append('Layout failed (%s) — shown as a list of rungs.' % e)
    return res


# ---------- changes and states ----------

def _model(net):
    if net['language'] == 'FBD':
        return {'language': 'FBD', 'elements': net['elements'], 'signals': net['signals'], 'layout': net['layout']}
    return {k: net[k] for k in ('elements', 'rungs', 'wires', 'layout')}


def _fbd_after(after, width=0):
    """FBD model from the API -> {language, elements, signals, layout}; wrong shape = 400."""
    try:
        fbd.verify_model(after)
    except ValueError as e:
        raise state.StateError(str(e), 400)
    m = fbd.model(after['elements'])
    try:
        m['layout'] = fbd.layout(m['elements'], width)[0]
    except fbd.LayoutError:
        m['layout'] = None
    return m


TEXT_FIELDS = ('operand', 'op', 'in1', 'in2', 'bit', 'below', 'call', 'name', 'instance', 'template')


def verify_model(after):
    """The "after" model from the API (trust boundary): elements with id/type, boxes with pins, rungs only of existing ids and wire#."""
    error = state.StateError('after must be a network model {elements:[{id, type, …}], rungs:[{from, path, to}]}', 400)
    if not isinstance(after, dict) or not isinstance(after.get('elements'), list) or not isinstance(after.get('rungs'), list):
        raise error
    ids = set()
    for p in after['elements']:
        if not isinstance(p, dict) or not isinstance(p.get('id'), str) or not isinstance(p.get('type'), str) \
                or p['id'].startswith('x:') or p['id'] in ids \
                or any(p.get(k) is not None and not isinstance(p[k], str) for k in TEXT_FIELDS) \
                or p['type'] == 'comparison' and p.get('op') not in s7dcl.COMPARISONS.values():
            raise error
        if p['type'] == 'box':
            pwr = p.get('power')
            if not (isinstance(pwr, list) and len(pwr) == 2 and all(isinstance(x, str) for x in pwr)):
                raise error
            for k in ('inputs', 'outputs'):
                if not isinstance(p.get(k), list) or not all(
                        isinstance(x, dict) and isinstance(x.get('pin'), str) and isinstance(x.get('operand'), str)
                        for x in p[k]):
                    raise error
        ids.add(p['id'])
    for r in after['rungs']:
        if not isinstance(r, dict) or not isinstance(r.get('from'), str) or not isinstance(r.get('path'), list) \
                or not (r.get('to') is None or isinstance(r.get('to'), str)):
            raise error
        if not all(isinstance(it, str) and (it.startswith('wire#') or it in ids) for it in r['path']):
            raise error


def _layout(model, width=0):
    try:
        return layout.layout(model['rungs'], model['elements'], width)
    except layout.LayoutError:
        return None, None


def api_state(data, project=None):
    if project:
        return state.load(data, project)
    return {'projects': [{'project': p, 'edits': state.load(data, p)['edits']} for p in state.projects(data)]}


def api_state_tia(root, data, project, body):
    """PUT /api/state/tia?project= {softwarePath, plcName?, groupPath?, upload?, save?}: only the TIA settings change, under
    the lock (empty values are dropped, {} clears them). upload = 'xml' writes every Upload through SimaticML; default:
    SimaticML wherever it writes every member, documents otherwise (_upload_why); 'documents' = documents except where they
    fail (OB, GRAPH, new network, nested OR); save = 'no' turns off SaveProject before the first import (D4)."""
    if not project_index(root, project):
        raise KeyError('unknown project')
    if not isinstance(body, dict) or set(body) - {'softwarePath', 'plcName', 'groupPath', 'upload', 'save'} \
            or not all(isinstance(v, str) for v in body.values()) or body.get('upload', '').strip() not in ('', 'auto', 'xml', 'documents') \
            or body.get('save', '').strip() not in ('', 'yes', 'no'):
        raise state.StateError('tia must be {softwarePath, plcName?, groupPath?, upload?: auto|xml|documents, save?: yes|no} (strings)', 400)
    t = {k: v.strip() for k, v in body.items() if v.strip() and not (k == 'upload' and v.strip() == 'auto')
         and not (k == 'save' and v.strip() == 'yes')}
    with state.LOCK:
        s = state.load(data, project)
        s['tia'] = t
        if not t:
            del s['tia']
        state.save(data, project, s)
    return {'project': project, 'tia': s.get('tia')}


def api_state_tia_fixed(data, project, body):
    """POST /api/state/tia/fixed?project= {by}: the operator confirms TIA was fixed (Rebuild all, or closed without saving)
    after an Upload that left the project unsafe to save -> Uploads are allowed again; the confirmation is kept."""
    with state.LOCK:
        s = state.load(data, project)
        if not s.get('unsafe_to_save'):
            raise state.StateError('the project is not marked unsafe to save')
        by = str(body.get('by') or '').strip() if isinstance(body, dict) else ''
        check = s.pop('unsafe_check', None)               # P3: the evidence the operator saw, when it is about this mark
        s.pop('unsafe_blocks', None)
        fixed = {'unsafe': s.pop('unsafe_to_save'), 'time': state.now(), 'by': by}
        if check and check.get('mark') == fixed['unsafe']:
            fixed['check'] = {k: check[k] for k in ('time', 'blocks')}
        s.setdefault('unsafe_fixed', []).append(fixed)
        state.save(data, project, s)
    return {'project': project, 'unsafe_to_save': None}


def _after_model(after, language):
    """"after" from the API (trust boundary) -> stored model with wires/layout; wrong shape = 400."""
    if language == 'FBD':
        if not isinstance(after, dict):
            raise state.StateError('after must be an FBD model {language: "FBD", elements: [...]}', 400)
        return _fbd_after(dict(after, language='FBD'))
    verify_model(after)
    m = {'elements': diff.canonical_names(after['elements']), 'rungs': after['rungs']}
    m['wires'] = s7dcl.wires(m)
    m['layout'] = _layout(m)[0]                     # the client's layout is not trusted
    return m


def _before(u):
    """The "before" model of an edit with a model: a new network starts empty."""
    return dict(_empty_model(u['after']), export_ts=u['before'].get('export_ts')) if u.get('kind') == 'new_network' else u['before']


def _empty_model(after):
    return {'language': 'FBD', 'elements': [], 'signals': [], 'layout': {}} if fbd.is_fbd(after) else \
        {'elements': [], 'rungs': [], 'wires': [], 'layout': {}}


# ---------- block interface (E2) ----------

SECTIONS = {'Input': 'inputs', 'Output': 'outputs', 'InOut': 'inout', 'Static': 'static', 'Temp': 'temp',
            'Constant': 'constants'}


def block_interface(root, project, block, ts=None):
    """-> (export ts, {Section: [{name, type}]}) from the block's `.s7dcl` header (top-level members)."""
    t, fpath, _ = find_block(root, project, block, ts)
    r = catalog.interface(s7dcl.read(fpath)) or {'section': {}}
    inv = {v: k for k, v in SECTIONS.items()}
    return t, {inv[k]: v for k, v in r['section'].items() if k in inv}


def _text(v, what, n=300, required=False, multiline=False, bad=''):
    """Text from the API: None / '' = None (or an error when required); one line unless multiline, at most n characters."""
    if v is None or v == '':
        if required:
            raise state.StateError('%s is required' % what, 400)
        return None
    if not isinstance(v, str) or len(v) > n or '\r' in v or '\n' in v and not multiline or any(c in v for c in bad):
        raise state.StateError('%s must be text%s (at most %d characters%s)' % (
            what, '' if multiline else ' on one line', n, ', without %s' % bad if bad else ''), 400)
    return v.strip('\r\n') if multiline else v.strip()


def _members(v, taken):
    """members from the API -> [{name, type, comment?, initial?}]; added members only, a name may not exist yet."""
    if not isinstance(v, list) or not v:
        raise state.StateError('members: [{name, type, comment?, initial?}] — at least one', 400)
    res, seen = [], {x.lower() for x in taken}
    for m in v:
        if not isinstance(m, dict) or not re.fullmatch(r'[A-Za-z_]\w{0,127}', str(m.get('name') or '')) \
                or not re.fullmatch(r'[^;:\r\n{}]{1,200}', str(m.get('type') or '').strip()):
            raise state.StateError('a member needs a name (identifier) and a type, e.g. {"name": "Aux", "type": "Bool"}', 400)
        if m['name'].lower() in seen:
            raise state.StateError('member %s is already in the interface (or twice in the edit)' % m['name'], 400)
        seen.add(m['name'].lower())
        x = {'name': m['name'], 'type': m['type'].strip()}
        for k, bad in (('comment', ''), ('initial', ';')):
            t = _text(m.get(k), 'member %s: %s' % (m['name'], k), 500, bad=bad)
            if t:
                x[k] = t
        res.append(x)
    return res


def _section(v):
    if v not in SECTIONS:
        raise state.StateError('section must be one of %s' % ', '.join(SECTIONS), 400)
    return v


def _interface_rows(u):
    """before = the export's interface, after = the same with the edit's members appended (added: true); a deletion
    (D26 / P12): the deleted members marked removed in "before" and left out of "after"."""
    before = u['before']['interface']
    if u.get('kind') == 'delete_member':
        gone = {m['name'] for m in u['members']}
        mark = lambda k, v: [dict(m, removed=True) if k == u['section'] and m['name'] in gone else m for m in v]
        return {'section': u['section'], 'before': {k: mark(k, v) for k, v in before.items()},
                'after': {k: [m for m in v if not (k == u['section'] and m['name'] in gone)] for k, v in before.items()}}
    after = {k: [dict(m) for m in v] for k, v in before.items()}
    after.setdefault(u['section'], []).extend(dict(m, added=True) for m in u['members'])
    return {'section': u['section'], 'before': before, 'after': after}


def _local_operands(x, res=None):
    """Names of local operands (#name, first component) used anywhere in a model; T#5s, 16#FF are literals."""
    res = set() if res is None else res
    if isinstance(x, dict):
        for k, v in x.items():
            if k not in ('id', 'type', 'call', 'name', 'template', 'power', 'signal', 'pin', 'op', 'layout', 'wires'):
                _local_operands(v, res)
    elif isinstance(x, list):
        for v in x:
            _local_operands(v, res)
    elif isinstance(x, str):
        res.update(m.strip('"') for m in re.findall(r'(?<![\w#])#("[^"]+"|[A-Za-z_]\w*)', x))
    return res


def _operand_warnings(root, data, u):
    """Local operands of "after" that the block interface lacks: defined by a pending interface edit, or not at all."""
    names = _local_operands(u.get('after'))
    if not names:
        return []
    try:
        known = {m['name'].lower() for v in block_interface(root, u['project'], u['block'])[1].values() for m in v}
        edits = [x for x in state.load(data, u['project'])['edits']
                 if x.get('kind') == 'interface' and x['block'] == u['block'] and x['state'] != 'Tested']
    except (KeyError, OSError, ValueError, s7dcl.SourceParseError, state.StateError):
        return []
    res = []
    for n in sorted(names, key=str.lower):
        if n.lower() in known:
            continue
        by = next((x for x in edits if any(m['name'].lower() == n.lower() for m in x.get('members') or [])), None)
        res.append('operand #%s is not in the block interface — %s' % (
            n, 'defined by edit %s (state %s)' % (by['id'], by['state']) if by else 'propose it first (interface edit)'))
    return res


def _new_interface(root, project, block, body):
    t, iface = block_interface(root, project, block)
    _, b = _load(root, project, block, t)
    if b['kind'] not in ('FB', 'FC', 'OB'):
        raise state.StateError('interface edits are for FB, FC and OB blocks (this one is %s)' % b['kind'], 400)
    return {'block': block, 'nw': None, 'title': '', 'section': _section(body.get('section')),
            'members': _members(body.get('members'), [m['name'] for v in iface.values() for m in v]),
            'before': {'interface': iface, 'export_ts': t}, '_block': b}


def _new_net(root, project, block, body):
    """New network after NW after_nw (0 = at the start): title, comment?, language (LAD|FBD, default the block's), after."""
    t, b = _load(root, project, block)
    try:
        after_nw = int(body.get('after_nw'))
    except (TypeError, ValueError):
        raise state.StateError('after_nw: the number of the network the new one follows (0 = at the start)', 400)
    if not 0 <= after_nw <= len(b['networks']):
        raise state.StateError('after_nw must be 0…%d (the block has %d networks)' % (len(b['networks']), len(b['networks'])), 400)
    language = body.get('language') or b['language']
    if language not in ('LAD', 'FBD'):
        raise state.StateError('language must be LAD or FBD (the block language is %s)' % (b['language'] or '?'), 400)
    u = {'block': block, 'nw': after_nw + 1, 'after_nw': after_nw,
         'after_title': b['networks'][after_nw - 1]['title'] if after_nw else '',
         'title': _text(body.get('title'), 'title', required=True), 'language': language,
         'after': _after_model(body.get('after'), language), 'before': {'export_ts': t}, '_block': b}
    comment = _text(body.get('comment'), 'comment', 2000, multiline=True)
    if comment:
        u['comment'] = comment
    if any(n['title'] == u['title'] for n in b['networks']):
        raise state.StateError('a network titled "%s" is already in the block — the export check finds a new network by '
                               'its title, give it a unique one' % u['title'], 400)
    return u


def _new_change(root, project, block, body):
    net = api_network(root, project, block, int(body.get('nw', 0)))
    if net['language'] == 'FBD' and net.get('signals') is not None:
        language = 'FBD'
    elif net['language'] != 'LAD':
        raise state.StateError('changes only for LAD or FBD networks (this one is %s)' % (net['language'] or '?'), 400)
    else:
        language = 'LAD'
    u = {'block': net['file'], 'nw': net['nw'], 'title': net['title'], 'comment_before': net['comment'] or '',
         'language': net['language'], 'f_net': net.get('f'), 'before': dict(_model(net), export_ts=net['ts'])}
    _texts_after(u, body)
    if body.get('after') is None and ('title_after' in u or 'comment_after' in u):    # only the title / comment
        u['after'] = _after_model(dict(_model(net), language=language), language)
    else:
        u['after'] = _after_model(body.get('after'), language)
    return u


def _texts_after(u, body):
    """title_after / comment_after of a network edit (E4): a new title / comment; '' or equal to the export = unchanged."""
    for k, old, what, n in (('title_after', 'title', 'title', 300), ('comment_after', 'comment_before', 'comment', 2000)):
        if k not in body or body[k] is None:
            continue
        v = _text(body[k], what, n, multiline=what == 'comment')
        if v and v != (u.get(old) or ''):
            u[k] = v
        else:
            u.pop(k, None)


def _new_delete_network(root, project, block, body):
    """D26 / P12: delete network nw ("before" -> nothing); the networks after it move up by one."""
    try:
        nw = int(body.get('nw'))
    except (TypeError, ValueError):
        raise state.StateError('nw: the number of the network to delete', 400)
    net = api_network(root, project, block, nw)
    if not (net['language'] == 'LAD' or net['language'] == 'FBD' and net.get('signals') is not None):
        raise state.StateError('deleting a network only for LAD or FBD networks (this one is %s)' % (net['language'] or '?'), 400)
    titles = [n['title'] for n in api_block(root, project, block, net['ts'])['networks']]
    if len(titles) == 1:                              # answer 8: a block without networks — TIA may not take it back
        raise state.StateError('NW %d is the only network of %s — a block is not left without networks; change the network '
                               'instead, or delete the block by hand in TIA' % (nw, block), 400)
    if net['title'] and titles.count(net['title']) > 1:
        raise state.StateError('the title "%s" occurs %d× in the block — the export check finds the network by its title, '
                               'make it unique first' % (net['title'], titles.count(net['title'])), 400)
    return {'block': net['file'], 'nw': nw, 'title': net['title'], 'comment_before': net['comment'] or '',
            'language': net['language'], 'f_net': net.get('f'), 'before': dict(_model(net), export_ts=net['ts']),
            'gap': _gap(titles, nw - 1)}


def _gap(titles, i):
    """An untitled network is found again only by its neighbours: the nearest titled networks around index i and how many
    networks lie between them (the deleted one included)."""
    a = next((j for j in range(i - 1, -1, -1) if titles[j]), -1)
    b = next((j for j in range(i + 1, len(titles)) if titles[j]), len(titles))
    return {'prev': titles[a] if a >= 0 else None, 'next': titles[b] if b < len(titles) else None, 'between': b - a - 1}


MEMBER_USE = r'#(?:"%s"|%s)(?![\w"])'


def _member_uses(text, b, names):
    """{name: ['NW n', ...]}: where the block's code (its networks, or the SCL body) uses #name, from the export text."""
    parts = [('NW %d' % n['nw'], n['text']) for n in b['networks']]
    if not parts:
        m = re.search(r'^[ \t]*BEGIN[ \t]*$', text, re.M)
        parts = [('the block code', text[m.end():])] if m else []
    res = {}
    for name in names:
        rx = re.compile(MEMBER_USE % (re.escape(name), re.escape(name)), re.I)
        hit = [w for w, x in parts if rx.search(x)]
        if hit:
            res[name] = hit
    return res


def _new_delete_member(root, project, block, body, data=None):
    """D26 / P12: delete interface members (one section) — refused while the block's networks use them, except networks
    that a pending edit of the block deletes or replaces without the member."""
    names = body.get('names')
    if not isinstance(names, list) or not names or not all(isinstance(x, str) and re.fullmatch(r'[A-Za-z_]\w{0,127}', x)
                                                           for x in names) or len({x.lower() for x in names}) != len(names):
        raise state.StateError('names: the interface members to delete, e.g. ["Aux", "OldTimer"] — at least one, each once', 400)
    t, iface = block_interface(root, project, block)
    _, fpath, _ = find_block(root, project, block, t)
    b = s7dcl.load_block(fpath)
    if b['kind'] not in ('FB', 'FC', 'OB'):
        raise state.StateError('interface edits are for FB, FC and OB blocks (this one is %s)' % b['kind'], 400)
    where = {m['name'].lower(): (sec, m) for sec, v in iface.items() for m in v}
    missing = [x for x in names if x.lower() not in where]
    if missing:
        raise state.StateError('not in the block interface: %s' % ', '.join(missing), 400)
    sections = {where[x.lower()][0] for x in names}
    if len(sections) > 1:
        raise state.StateError('one section per edit (the members are in %s) — propose one edit per section' % ', '.join(
            sorted(sections)), 400)
    gone = [where[x.lower()][1]['name'] for x in names]
    uses = _member_uses(s7dcl.read(fpath), b, gone)
    pending = [x for x in state.load(data, project)['edits'] if x['block'] == block and x['state'] in DELETABLE] if data else []
    free = {x['nw'] for x in pending if x.get('kind') == 'delete_network'}
    for name in list(uses):                           # networks a pending edit deletes, or replaces without the member
        rest = [w for w in uses[name] if not (w.startswith('NW ') and (int(w[3:]) in free or any(
            x.get('kind', 'network') == 'network' and x['nw'] == int(w[3:]) and name.lower() not in
            {o.lower() for o in _local_operands(x.get('after'))} for x in pending)))]
        if rest:
            uses[name] = rest
        else:
            del uses[name]
    if uses:
        raise state.StateError('the block still uses %s — change those networks first (or in the same group), then delete '
                               'the member' % '; '.join('#%s in %s' % (k, ', '.join(v)) for k, v in uses.items()), 400)
    return {'block': block, 'nw': None, 'title': '', 'section': sections.pop(),
            'members': [dict(where[x.lower()][1]) for x in names], 'before': {'interface': iface, 'export_ts': t}, '_block': b}


def _new_texts(root, project, block, body, ts=None):
    """P13: titles / comments of many networks of one block: texts [{nw, title_after?, comment_after?}]."""
    t, b = _load(root, project, block, ts)
    rows_in = body.get('texts')
    if not isinstance(rows_in, list) or not rows_in:
        raise state.StateError('texts: [{nw, title_after?, comment_after?}] — at least one network', 400)
    rows, seen = [], set()
    for x in rows_in:
        try:
            nw = int(x.get('nw'))
        except (AttributeError, TypeError, ValueError):
            raise state.StateError('texts: every item needs nw (the network number)', 400)
        if not 1 <= nw <= len(b['networks']) or nw in seen:
            raise state.StateError('texts: NW %d is %s' % (nw, 'twice in the edit' if nw in seen else
                                                          'not in the block (it has %d networks)' % len(b['networks'])), 400)
        seen.add(nw)
        n = b['networks'][nw - 1]
        r = {'nw': nw, 'title': n['title'], 'comment_before': n['comment'] or ''}
        _texts_after(r, x)
        if 'title_after' not in r and 'comment_after' not in r:
            raise state.StateError('texts: NW %d — no new title or comment (or the same as in the export)' % nw, 400)
        rows.append(r)
    final = {r['nw']: r.get('title_after', r['title']) for r in rows}
    titles = [final.get(n['nw'], n['title']) for n in b['networks']]
    dup = sorted({final[k] for k in final if final[k] and titles.count(final[k]) > 1})
    if dup:
        raise state.StateError('the network titles must stay unique in the block (the export check finds a network by its '
                               'title): %s' % ', '.join('"%s"' % x for x in dup), 400)
    return {'block': block, 'nw': None, 'title': '', 'texts': rows, 'before': {'export_ts': t}, '_block': b}


def _text_rows(u):
    """P13: [{nw, title, title_after?, comment_before, comment_after?}] of an edit's network text changes (texts / network)."""
    if u.get('kind') == 'texts':
        return u['texts']
    if u.get('kind', 'network') == 'network' and ('title_after' in u or 'comment_after' in u):
        return [{k: u[k] for k in ('nw', 'title', 'title_after', 'comment_before', 'comment_after') if k in u}]
    return []


def api_edit_create(root, data, body):
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    project, block = str(body.get('project', '')), str(body.get('block', ''))
    kind = body.get('kind') or 'network'
    if kind not in state.KINDS:
        raise state.StateError('kind must be one of %s' % ', '.join(state.KINDS), 400)
    state._file(data, project)                      # checks --data and the project name
    u = {'interface': _new_interface, 'network': _new_change, 'new_network': _new_net, 'hmi_screen': _new_hmi,
         'delete_network': _new_delete_network, 'texts': _new_texts,
         'delete_member': lambda *a: _new_delete_member(*a, data=data), 'tags': tags.new_edit}[kind](root, project, block, body)
    b = u.pop('_block', None) or _load(root, project, u['block'])[1]
    f = bool(u.pop('f_net', None) or b['attributes'].get('S7_Safety') == 'TRUE' or body.get('f'))
    when, by = state.now(), str(body.get('by') or 'editor')[:80]
    with state.LOCK:
        s = state.load(data, project)
        u.update({'id': state.new_id(data), 'project': project, 'round': str(body.get('round') or '—'), 'kind': kind,
                  'block_kind': b['kind'], 'block_number': b['number'], 'f': f, 'author': by, 'time': when,
                  'state': 'Proposal', 'note': str(body.get('note') or ''),
                  'history': [{'state': 'Proposal', 'time': when, 'by': by}], 'checks': []})
        s['edits'].append(u)
        state.save(data, project, s)
    return u


# ---------- HMI screens (H2): an edit of one WinCC Unified screen ----------

def _known_tags(root, project, hmi_name=None):
    """{tag name: data type} of the PLC tag tables and the HMI tag tables of the newest exports (binding suggestions)."""
    res = {t['name']: t['type'] for t in catalog.catalog(root, project)['tags']} if project_index(root, project) else {}
    try:
        res.update({t['name']: t['type'] for t in hmi.tags(hmi.find(root, project, None, hmi_name)[2])})
    except KeyError:
        pass
    return res


def _hmi_tables(root, project):
    """Does the newest HMI export hold any HMI tag table? (A partial export has none: unknown tags cannot be judged then.)"""
    try:
        return bool(hmi.tags(hmi.find(root, project, None, None)[2]))
    except KeyError:
        return False


def _hmi_after(m, name):
    """The screen model from the API (trust boundary), named after the edit's screen; wrong shape = 400."""
    try:
        return hmi.verify(dict(m, name=name) if isinstance(m, dict) else m)
    except ValueError as e:
        raise state.StateError(str(e), 400)


def _preset_model(root, project, key, name, params):
    """A preset's screen model; params {machine?, tags?: [names], width?, height?, screens?: [names]} from the API."""
    p = params if isinstance(params, dict) else {}
    tg, scr = p.get('tags') or [], p.get('screens')
    if not isinstance(tg, list) or len(tg) > 200 or not all(isinstance(t, str) and 0 < len(t) <= 300 for t in tg):
        raise state.StateError('params.tags must be a list of tag names', 400)
    if scr is not None and not (isinstance(scr, list) and all(isinstance(x, str) and x for x in scr)):
        raise state.StateError('params.screens must be a list of screen names', 400)
    known = _known_tags(root, project)
    try:
        return hmi.preset(key, name, _text(p.get('machine'), 'machine', 80) or 'Machine',
                          [{'name': t, 'type': known.get(t.strip('"'), '')} for t in tg],
                          int(p.get('width') or 1280), int(p.get('height') or 800), scr)
    except (ValueError, TypeError) as e:
        raise state.StateError(str(e), 400)


def api_hmi_preset(root, body):
    """POST /api/hmi/preset {project, preset, screen?, params?} -> the screen model of a preset (saves nothing)."""
    b = body if isinstance(body, dict) else {}
    return _preset_model(root, str(b.get('project') or ''), b.get('preset'), _text(b.get('screen'), 'screen', 128) or 'New_screen',
                         b.get('params'))


def _new_hmi(root, project, block, body):
    """An HMI screen edit: a change of an exported screen (new: false, "after" defaults to the export) or a new screen
    (new: true) from "after" or a preset."""
    new = bool(body.get('new'))
    name = _text(body.get('screen'), 'screen', 128, required=True, bad='\\/:*?"<>|')
    try:
        t, h, folder = hmi.find(root, project, None, body.get('hmi') or None)
    except KeyError:
        if not new or not body.get('hmi'):
            raise
        t, h, folder = None, _text(body['hmi'], 'hmi', 128, bad='\\/:*?"<>|'), None
    exported = next((s for s in hmi._screens(folder)[0] if s['name'] == name), None) if folder else None
    if new and exported:
        raise state.StateError('screen %s is already in the HMI export %s — propose a change of it (new: false)' % (name, t), 400)
    if not new and not exported:
        raise state.StateError('screen %s is not in the HMI export %s of %s (a new screen: new: true)' % (name, t, h), 400)
    if body.get('preset'):
        after = _preset_model(root, project, body['preset'], name, body.get('params'))
    elif body.get('after') is not None or new:
        if body.get('after') is None:
            raise state.StateError('after: the screen model is required for a new screen (or a preset)', 400)
        after = _hmi_after(body['after'], name)
    else:
        after = exported
    return {'block': h, 'nw': None, 'title': name, 'hmi': h, 'screen': name, 'new': new, 'after': after,
            'before': {'export_ts': t, 'screen': exported}, '_block': {'kind': '', 'number': None, 'attributes': {}}}


HMI_ATTR = {'left': 'Left', 'top': 'Top', 'width': 'Width', 'height': 'Height', 'text': 'Text', 'background': 'BackColor',
            'visible': 'Visible'}
HMI_TYPES = {v: k for k, v in hmi.ALIASES.items()}  # palette name -> Openness class without Hmi (Switch -> ToggleSwitch)


def _hmi_attr(a, v):
    """Model attribute + value -> (Openness attribute or dotted path, value as text for the Writer)."""
    if a.startswith('colors.'):
        return a[7:8].upper() + a[8:], hmi.tia_color(v)
    if a.startswith('font.'):
        return 'Font.' + a[5:6].upper() + a[6:], str(v)
    if a == 'background':
        return 'BackColor', hmi.tia_color(v)
    if a == 'visible':
        return 'Visible', 'true' if v else 'false'
    return HMI_ATTR[a], str(v or '')               # a text keeps its "\n": the Writer (>= 6bdf962) makes the markup


def _hmi_new_item(i):
    """A new item of the screen model -> one item of CreateHmiScreenItems."""
    props = dict(_hmi_attr('colors.' + k, v) for k, v in (i.get('colors') or {}).items())
    props.update(_hmi_attr('font.' + k, v) for k, v in (i.get('font') or {}).items())
    if i.get('visible') is False:
        props['Visible'] = 'false'
    spec = dict({'type': HMI_TYPES.get(i['type'], i['type']), 'name': i['name']}, **{k: i[k] for k in ('left', 'top', 'width', 'height')})
    dyn = {b['property']: {'tag': b['tag'], 'indirect': True} if b.get('indirect') else b['tag'] for b in i.get('bindings') or []}
    ev = {e['event']: e['script'] for e in i.get('events') or [] if e.get('script')}
    spec.update((k, v) for k, v in (('text', i.get('text')), ('properties', props), ('dynamizations', dyn), ('events', ev)) if v)
    return spec


def hmi_writes(u):
    """Writer calls for an HMI edit, in this order: DeleteHmiScreenItems (deleted items), CreateHmiScreenItems (new items
    with their texts, colors, font, bindings and events), then per changed attribute of the screen and of its existing
    items SetHmiItemAttribute (geometry, text, color, font, visibility), SetHmiItemDynamization (a new binding) or
    SetHmiDynamizationTag (another tag). StateError 409 when the edit needs what the Writer cannot do: a new screen, a
    changed type, a removed binding, color or font (Openness has no "unset")."""
    c = hmi.compare(u['before'].get('screen'), u['after'])
    why = (['a new screen'] if u.get('new') else []) + \
        ['deleted item %s (";" in the name)' % n for n in c['deleted'] if ';' in n] + \
        ['%s: %s %s' % (n, x['attr'], 'changed' if x['attr'] == 'type' else 'removed')
         for n, ch in [('screen', c['screen'])] + list(c['changed'].items()) for x in ch
         if x['attr'] == 'type' or x['attr'] != 'text' and x['after'] is None]
    if why:
        raise state.StateError('Upload cannot make this edit: the Writer has no tool for %s — make the change by hand '
                               'following the TIA steps' % ', '.join(why))
    base = {'softwarePath': u['hmi'], 'screenName': u['screen'], 'dryRun': False}
    A = {i['name']: i for i in u['after']['items']}
    calls = [('DeleteHmiScreenItems', dict(base, names=';'.join(c['deleted'])))] if c['deleted'] else []
    if c['added']:
        calls.append(('CreateHmiScreenItems', dict(base, items=json.dumps([_hmi_new_item(A[n]) for n in c['added']],
                                                                          ensure_ascii=False), culture='en-US')))
    for n, ch in [('', c['screen'])] + list(c['changed'].items()):
        for x in ch:
            a, item = x['attr'], dict(base, itemName=n)
            if a.startswith('binding ') and x['before'] is None:
                b = next(b for b in A[n]['bindings'] if b['property'] == a[8:])
                calls.append(('SetHmiItemDynamization', dict(item, property=a[8:], dynamization=json.dumps(
                    {'tag': b['tag'], 'indirect': True}) if b.get('indirect') else b['tag'])))
            elif a.startswith('binding '):
                calls.append(('SetHmiDynamizationTag', dict(item, property=a[8:], tag=x['after'])))
            else:
                attr, value = _hmi_attr(a, x['after'])
                calls.append(('SetHmiItemAttribute', dict(item, attribute=attr, value=value, **({'culture': 'en-US'} if a == 'text' else {}))))
    return calls


def _hmi_label(u, nm, arg):
    return '%s %s %s' % (nm, arg.get('itemName') or u['screen'],
                         arg.get('attribute') or arg.get('property') or arg.get('names') or
                         ', '.join(i['name'] for i in json.loads(arg.get('items') or '[]')))


def _hmi_result(r, dry=False):
    """A Writer answer of an HMI tool -> r; raises when a batch reports failed items (a dry run or a write that skipped some)
    and, in a dry run, when the Writer warns that a tag does not exist (SetHmiDynamizationTag only warns, then writes it)."""
    try:
        j = {k.lower(): v for k, v in json.loads(r).items()}
    except (TypeError, ValueError, AttributeError):
        return r
    if j.get('failedcount'):
        bad = ['%s: %s' % (i.get('name') or i.get('Name'), i.get('message') or i.get('Message'))
               for i in j.get('items') or [] if isinstance(i, dict) and not (i.get('ok', i.get('Ok', True)))]
        raise s7dcl_write.WriteError('the Writer refused %s' % ('; '.join(bad) or r[:600]))
    missing = [w for w in j.get('warnings') or [] if dry and re.search(r'no hmi tag named', str(w), re.I)]
    if missing:
        raise s7dcl_write.WriteError('the Writer refused: %s' % '; '.join(missing))
    return r


def _hmi_dry_run(k, steps, u, calls):
    """D5: every Writer call of the edit as a dry run (checked against the Openness types and the project) — raises at the
    first one the Writer refuses, before anything is written."""
    for nm, arg in calls:
        _step(steps, 'dry run ' + _hmi_label(u, nm, arg), lambda: _hmi_result(k.call(nm, dict(arg, dryRun=True)), dry=True))


def _hmi_dry_runs(mcp, timeout, portal, hmis):
    """D5 in a group: the dry runs of every HMI member before the PLC part writes anything -> the refusal, else None."""
    if not TIA_LOCK.acquire(blocking=False):
        raise state.StateError('another Upload / Check is running — wait until it ends')
    steps, cur = [], 'Writer'
    try:
        with _client(mcp, 'writer', timeout) as k:
            _connect(k, steps, portal)
            for u in hmis:
                cur = u['id']
                _hmi_dry_run(k, steps, u, hmi_writes(u))
    except Exception as e:
        return '%s: %s — %s' % (cur, steps[-1]['step'] if steps else 'Writer', _reason(e))
    finally:
        TIA_LOCK.release()
    return None


def _upload_hmi(data, uid, u, mcp, timeout, portal):
    """Approved HMI edit -> TIAC_Writer: GetPortals, Connect, every call of hmi_writes as a dry run, then the same calls
    for real -> Signed (by TIAC_Writer). A refused dry run writes nothing; a failure after the first write says so."""
    calls = hmi_writes(u)
    if not TIA_LOCK.acquire(blocking=False):
        raise state.StateError('another Upload / Check is running — wait until it ends')
    try:                                              # M4: an Upload that ended meanwhile may have marked the project unsafe
        _upload_guard(state.load(data, u['project']))
    except Exception:
        TIA_LOCK.release()
        raise
    steps, done = [], []
    try:
        try:
            with _client(mcp, 'writer', timeout) as k:
                _connect(k, steps, portal)
                _hmi_dry_run(k, steps, u, calls)
                for nm, arg in calls:
                    def write():
                        r = k.call(nm, arg)
                        done.append(nm)               # the call went through: a batch with failed items wrote the others
                        return _hmi_result(r)
                    _step(steps, _hmi_label(u, nm, arg), write)
            ok, message = True, ('%d Writer call(s) written to screen %s of %s — compile the HMI and save the project in TIA '
                                 '(the Writer does not call SaveProject)' % (len(calls), u['screen'], u['hmi']))
        except Exception as e:                        # whatever stops it must be recorded
            failed = steps and not steps[-1]['ok'] and steps[-1]['step'] not in ('GetPortals', 'Connect')
            ok, message = False, ('Upload stopped at %s: %s' % (steps[-1]['step'], _reason(e)) if failed else
                                  CONNECTION_ERROR + str(e) if isinstance(e, mcp_client.MCPError) else 'Upload stopped: %s' % e)
        if not ok:                                    # D22: the verdict first, as in the PLC Upload
            message = ('WRITTEN PARTIALLY: %d of %d Writer call(s) were written — the screen is half changed in TIA (not '
                       'saved): close TIA without saving or finish it by hand. ' % (len(done), len(calls)) if done
                       else 'NOTHING WAS WRITTEN. ') + message
        write = {'time': state.now(), 'tool': 'TIAC_Writer', 'steps': steps, 'ok': ok, 'message': message}
        u = _write(data, uid, write, 'Signed' if ok else None, 'TIAC_Writer')
    finally:
        TIA_LOCK.release()
    return {'ok': ok, 'message': write['message'], 'write': write, 'edit': u}


def _check_hmi(root, data, uid, u, body):
    """HMI edit: the screen in the HMI export (newest / given) has the items of the proposal (hmi.check)."""
    t, _, folder = hmi.find(root, u['project'], str(body['export_ts']) if body.get('export_ts') else None, u['hmi'])
    match, diffs = hmi.check(u['after'], next((s for s in hmi._screens(folder)[0] if s['name'] == u['screen']), None))
    note = 'export = proposal (%d items)' % len(u['after']['items']) if match else 'MISMATCH: %s' % '; '.join(diffs[:20])
    if t == u['before'].get('export_ts'):
        note += ' · note: the export is the same as before the change'
    u = api_add_check(data, {'edit_id': uid, 'match': match, 'export_ts': t, 'note': note, 'by': body.get('by')}, advance=True)
    return {'match': match, 'export_ts': t, 'nw_export': None, 'note': note, 'diffs': diffs, 'edit': u}


# ---------- P14: tags edits (one PLC / HMI tag table) ----------

def _upload_tags(root, data, uid, u, mcp, timeout, portal):
    """Approved tags edit -> TIAC_Writer: GetPortals, Connect, the pre-checks (only reads and dry runs), then the writes of
    tags.writes -> Signed (by TIAC_Writer). Any pre-check that fails or cannot read its answer refuses the Upload before
    the first write (tags.Refused / a failed step: NOTHING WAS WRITTEN). A PLC rename re-reads afterwards the HMI tags
    bound to the tag and warns when they still name the old one (then the Check export stays a mismatch until an HMI export
    shows them on the new name). Like the HMI Upload, no SaveProject (short, transaction-wrapped calls; the PLC Upload's
    SaveProject before its first import saves them later); a half-written table — or a write without answer — marks the
    project unsafe to save, so the next PLC Upload does not save it."""
    s = state.load(data, u['project'])
    try:
        plc_sp = _tia(s, u['project'], data)['softwarePath']
    except state.StateError:
        if u['side'] == 'plc':
            raise
        plc_sp = None                                 # an HMI tag that points at the PLC: its safety is then unknown
    sp = plc_sp if u['side'] == 'plc' else u['device']
    calls = tags.writes(u, sp)
    if not TIA_LOCK.acquire(blocking=False):
        raise state.StateError('another Upload / Check is running — wait until it ends')
    try:
        _upload_guard(state.load(data, u['project']))
    except Exception:
        TIA_LOCK.release()
        raise
    steps, done, notes, lost, sent = [], [], [], {}, []
    try:
        try:
            with _client(mcp, 'writer', timeout) as k:
                call = lambda label, nm, arg: _step(steps, label, lambda: k.call(nm, arg))
                _connect(k, steps, portal)
                bad, bound = _tags_prechecks(root, u, call, sp, plc_sp)
                if bad:
                    steps.append({'step': 'pre-checks before any write', 'ok': False, 'message': '; '.join(bad)[:4000]})
                    raise tags.Refused('; '.join(bad))
                for nm, arg in calls:
                    def write():
                        sent.append(nm)
                        r = k.call(nm, arg)
                        done.append(nm)               # the call went through: a batch with failed items wrote the others
                        return tags.written(nm, r)
                    _step(steps, '%s %s' % (nm, arg.get('tagPath') or arg.get('renames') or arg.get('names')), write)
                notes, lost = _tags_bound_after(u, call, bound)
            ok, message = True, ('%s%d Writer call(s) written to the %s tag table %s/%s — compile and save the project in TIA (the '
                                 'Writer does not call SaveProject)%s' % (
                                     'WARNING: HMI TAG BINDINGS NOT MOVED (%s) — the Check export stays a mismatch until the '
                                     'HMI export shows them on the new name. ' % ', '.join(x for b in lost.values() for x in b)
                                     if lost else '', len(calls), u['side'].upper(), u['device'], u['table'],
                                     ''.join(' · ' + x for x in notes)))
        except Exception as e:                        # whatever stops it must be recorded
            failed = steps and not steps[-1]['ok'] and steps[-1]['step'] not in ('GetPortals', 'Connect')
            ok, message = False, ('Upload stopped at %s: %s' % (steps[-1]['step'], _reason(e)) if failed else
                                  CONNECTION_ERROR + str(e) if isinstance(e, mcp_client.MCPError) else 'Upload stopped: %s' % e)
            # a write call that got no answer of the Writer (timeout, Writer gone) may have changed TIA; an answered error
            # rolled its transaction back
            unknown = len(sent) > len(done) and 'returned an error' not in str(e)
            message = ('WRITTEN PARTIALLY: %d of %d Writer call(s) were written (%s)%s — the tag table is half changed in TIA '
                       '(not saved): close TIA without saving or finish it by hand. ' % (
                           len(done), len(calls), ', '.join(done), ', %s got no answer' % sent[-1] if unknown else '')
                       if done else 'MAYBE WRITTEN: %s got no answer of the Writer — whether it changed the tag table is not '
                       'known: check it in TIA, close TIA without saving if unsure. ' % sent[-1] if unknown
                       else 'NOTHING WAS WRITTEN. ') + message
            if done or unknown:                       # the next PLC Upload starts with SaveProject: not with a half table
                _set_unsafe(data, u['project'], 'tag table %s/%s half changed by the failed Upload of %s' % (
                    u['device'], u['table'], uid))
        write = {'time': state.now(), 'tool': 'TIAC_Writer', 'steps': steps, 'ok': ok, 'message': message}
        if lost:
            write['hmi_unbound'] = lost
        u = _write(data, uid, write, 'Signed' if ok else None, 'TIAC_Writer')
    finally:
        TIA_LOCK.release()
    return {'ok': ok, 'message': write['message'], 'write': write, 'edit': u}


def _tags_prechecks(root, u, call, sp, plc_sp):
    """-> (problems, {renamed PLC tag: [HMI tags bound to it now]}). Only reads and dry runs; a call that fails raises (the
    Upload stops before any write: what cannot be read is refused)."""
    rows, bad, bound = u['tags'], [], {}
    if u['side'] == 'hmi':
        bad += tags.check_hmi_before(u, tags.items(call('GetHmiTags %s (before)' % sp, 'GetHmiTags', {'softwarePath': sp})))
        bad += _hmi_tags_safety(root, u, call, plc_sp)
        dels = [r['name'] for r in rows if r.get('delete')]
        dr = call('RenameHmiTags dry run (script lines)', 'RenameHmiTags', {'softwarePath': sp, 'renames': tags.renames(rows),
                                                                             'dryRun': True}) if tags.renames(rows) else None
        dd = call('DeleteHmiTags dry run (usages)', 'DeleteHmiTags', {'softwarePath': sp, 'names': ';'.join(dels), 'dryRun': True,
                                                                       'checkUsages': True}) if dels else None
        return bad + tags.hmi_usage(dr, dd, dels), bound
    bad += tags.check_plc_before(u, tags.items(call('GetTags (before, isSafety)', 'GetTags', {'softwarePath': sp})))
    dry = call('RenameTags dry run (fail-safe users, free names)', 'RenameTags',
               {'softwarePath': sp, 'renames': tags.renames(rows, identity=True), 'dryRun': True})
    bad += tags.check_failsafe([r['name'] for r in rows], dry)
    for r in rows:
        if r.get('delete'):
            w = call('WhereUsed %s' % r['name'], 'WhereUsed', {'softwarePath': sp, 'name': tags.tag_path(u, r['name']), 'kind': 'tag'})
            bad += [x for x in [tags.users(r['name'], w, dry)] if x]
    moved = [r for r in rows if 'new_name' in r or r.get('delete')]
    hmis = tags.hmi_devices(root, u['project']) if moved else []
    answers = {h: call('GetHmiTags %s (bindings)' % h, 'GetHmiTags', {'softwarePath': h}) for h in hmis}
    for r in moved:
        b = tags.bound_now(r['name'], answers)
        if r.get('delete') and b:
            bad.append('%s: HMI tag(s) %s point at it — rebind or delete them first' % (r['name'], ', '.join(b)))
        elif b:
            bound[r['name']] = b
    return bad, bound


def _hmi_tags_safety(root, u, call, plc_sp):
    """HMI rows that point at the PLC: refused when the target is an F-DB, a safety tag, a tag fail-safe blocks use, or
    unknown (not a block of the export, not a PLC tag in TIA, no TIA settings)."""
    targets = {r['name']: tags.plc_root(r['plc_tag']) for r in u['tags'] if r['plc_tag']}
    if not targets:
        return []
    f = {b['name'].lower(): bool(b.get('f')) for b in (catalog._read_cache(p, lambda c: catalog.interface(s7dcl.read(c)))
                                                        for p in catalog._latest(root, u['project'], '.s7dcl').values()) if b}
    bad = ['%s → %s: an F-DB — %s' % (n, x, tags.SAFETY) for n, x in targets.items() if f.get(x.lower())]
    plc = {n: x for n, x in targets.items() if x.lower() not in f}
    if plc and not plc_sp:
        return bad + ['%s → %s: no TIA settings of the PLC, so whether it is a safety tag is unknown — %s' % (n, x, tags.SAFETY)
                      for n, x in plc.items()]
    if plc:
        have = {str(x.get('name') or '').lower(): x for x in tags.items(call('GetTags %s (targets of the HMI tags)' % plc_sp,
                                                                           'GetTags', {'softwarePath': plc_sp}))}
        bad += ['%s → %s: neither a block of the export nor a PLC tag in TIA — unknown, %s' % (n, x, tags.SAFETY)
                for n, x in plc.items() if x.lower() not in have]
        known = sorted({x for x in plc.values() if x.lower() in have})
        bad += ['%s is %s — %s' % (x, 'a safety tag (F-I/O)' if have[x.lower()].get('issafety') else 'not known to be a '
                                   'standard tag', tags.SAFETY) for x in known if have[x.lower()].get('issafety') is not False]
        if known:
            bad += tags.check_failsafe(known, call('RenameTags dry run (fail-safe users of %s)' % ', '.join(known), 'RenameTags',
                                                   {'softwarePath': plc_sp, 'renames': '; '.join('%s=%s' % (x, x) for x in known),
                                                    'dryRun': True}))
    return bad


def _tags_bound_after(u, call, bound):
    """After a PLC rename: the HMI tags that pointed at the old name, read again -> notes (a WARNING when one does not point at
    the new name) and {old name: [HMI tags not shown on the new name]} (kept in the write: the Check export waits for an
    HMI export with them on the new name). Never raises: the writes are done."""
    notes, lost = [], {}
    for old, b in bound.items():
        new = next(r['new_name'] for r in u['tags'] if r['name'] == old)
        try:
            answers = {h: call('GetHmiTags %s (bindings after)' % h, 'GetHmiTags', {'softwarePath': h})
                       for h in sorted({x.split('/')[0] for x in b})}
        except Exception as e:
            notes.append('WARNING: the HMI tags %s bound to %s could not be read again (%s) — check them in TIA' % (
                ', '.join(b), old, _reason(e)[:300]))
            lost[old] = list(b)
            continue
        miss = [x for x in b if x not in tags.bound_now(new, answers)]
        if miss:
            lost[old] = miss
        notes.append('WARNING: HMI tag(s) %s do not point at %s (renamed from %s) — rebind them (SetHmiTagPlcTags) or in TIA'
                     % (', '.join(miss), new, old) if miss else 'HMI tag(s) %s point at %s' % (', '.join(b), new))
    return notes, lost


def _check_tags(root, data, uid, u, body, batch=None):
    """Tags edit: the table in the export (the newest holding it, or the given one) has the new names and comments and no
    deleted or renamed-away tag."""
    ts = str(body['export_ts']) if body.get('export_ts') else None
    hit = tags.tables(root, u['project'], u['side'], ts).get((u['device'], u['table']))
    if hit is None:
        raise KeyError('tag table %s/%s is not in the export%s' % (u['device'], u['table'], ' ' + ts if ts else ''))
    _, diffs = tags.check(u, tags.read(u['side'], hit[1]))
    diffs += tags.hmi_unbound(u, root, u['project'])  # never Checked while the Upload's HMI warning stands unproven
    return _export_check(data, uid, u, body, batch, not diffs, diffs, [], hit[0], None)


def api_edit_state(data, uid, body):
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    with state.LOCK:
        project, s, u = state.find(data, uid)
        _adopt_signed_by_check(u, body.get('state'))
        state.change_state(u, body.get('state'), body.get('by'), body.get('reason'),
                           state.version_for(s, body.get('state'), body.get('version')))
        _keep_version(s, [u])
        _follow_reverts(s, [u], body.get('by'))
        state.save(data, project, s)
    return u


def _keep_version(s, moved):
    """The version a move forward to Uploaded recorded becomes the project's current version (base of the next proposal)."""
    v = next((u['history'][-1]['version'] for u in moved if u['history'][-1]['state'] == 'Uploaded'
              and u['history'][-1].get('version')), None)
    if v:
        s['version'] = v


def api_add_check(data, body, advance=False):
    """Record a check. advance=True (the export checks of the editor itself): a match moves a Signed edit to Checked, which the
    state machine allows only after a matching check; any other state stays."""
    if not isinstance(body, dict) or not isinstance(body.get('match'), bool):
        raise state.StateError('check: {edit_id, match: true|false, export_ts, note}', 400)
    return _record_checks(data, [body], advance)[0]


def _record_checks(data, bodies, advance):
    """The checks (valid bodies) recorded with one save per project (D25: saving the state is most of a check's time)."""
    loaded, res = {}, []
    with state.LOCK:
        for body in bodies:
            uid = str(body.get('edit_id', ''))
            project, s, u = next(((p, s, x) for p, s in loaded.items() for x in s['edits'] if x['id'] == uid), None) or \
                state.find(data, uid)
            loaded[project] = s
            u.setdefault('checks', []).append({
                'time': state.now(), 'match': body['match'], 'export_ts': str(body.get('export_ts') or ''),
                'note': str(body.get('note') or '')})
            fresh = advance and body['match'] and u['state'] == 'Approved' and _adopt_fresh(u, body.get('export_ts'))
            if fresh:                                 # P8 b: already in TIA — Signed with the export as the evidence
                state.change_state(u, 'Signed', body.get('by') or 'export check', ADOPTED % body['export_ts'])
            if advance and body['match'] and u['state'] == 'Signed':
                state.change_state(u, 'Checked', body.get('by') or 'export check')
            res.append(u)
        for project, s in loaded.items():
            state.save(data, project, s)
    return res


def _diff_drawing(before, after, width=0):
    """Drawing of the "after" model with deleted elements as ghosts and diff marks against "before"."""
    changes, deleted = diff.compare(before, after)
    if fbd.is_fbd(after):
        return _diff_drawing_fbd(before, after, changes, deleted, width)
    elements, rungs, unplaced = diff.merge(before, after, deleted)
    warnings = []
    lay, drawing = _layout({'elements': elements, 'rungs': rungs}, width)
    if drawing is None:                                # ghosts broke the layout -> "after" only
        elements, rungs, unplaced = after['elements'], after['rungs'], list(deleted)
        lay, drawing = _layout(after, width)
        if drawing is None:
            warnings.append('The "after" model cannot be laid out — shown as a list of rungs.')
    marks = dict(changes)
    marks.update({'x:' + i: 'deleted' for i in deleted if i not in unplaced})
    if unplaced:
        P = {p['id']: p for p in before['elements']}
        warnings.append('Deleted (no place in the drawing): %s' % ', '.join(
            '%s %s' % (P[i]['type'], P[i].get('operand') or P[i].get('name') or '') for i in unplaced))
    warnings += _deleted_branches(before, after)
    return {'elements': elements, 'rungs': rungs, 'layout': lay, 'drawing': drawing, 'diff': marks,
            'warnings': warnings,
            'pin_diff': diff.box_pin_changes(before, after, {i for i, z in changes.items() if z == 'changed'})}


def _deleted_branches(before, after):
    """D21: parallel branches of "before" (a rung that starts on a wire or closes into one) none of whose elements is on a
    branch of "after", when "after" has fewer branches -> warnings. The drawing shows such elements as deleted ones in
    series (or not at all); the warning says a whole branch went."""
    def branches(m):
        return [r for r in m.get('rungs') or [] if r['from'] != 'powerrail' or r.get('to')]
    a, b = branches(before), branches(after)
    if len(b) >= len(a):
        return []
    P = {p['id']: p for p in before.get('elements', [])}
    kept = {i for r in b for i in r['path']}
    res = []
    for r in a:
        ids = [i for i in r['path'] if i in P]
        if not kept & set(ids):
            res.append('Parallel branch deleted: %s' % (' – '.join(diff._description(P[i]) for i in ids) or
                                                         'an empty branch (a wire bypass)'))
    return res or ['%d parallel branch(es) fewer than before — check the drawing' % (len(a) - len(b))]


def _diff_drawing_fbd(before, after, changes, deleted, width):
    """FBD: deleted boxes as ghosts (separate trees; signals from kept boxes stay)."""
    warnings, elements = [], fbd.merge(before, after, deleted)
    try:
        lay, drawing = fbd.layout(elements, width)
        marks = dict(changes, **{'x:' + i: 'deleted' for i in deleted})
    except fbd.LayoutError:
        elements, marks = after['elements'], dict(changes)
        try:
            lay, drawing = fbd.layout(elements, width)
        except fbd.LayoutError as e:
            lay, drawing = None, None
            warnings.append('The "after" model cannot be laid out (%s).' % e)
        if deleted:
            P = {p['id']: p for p in before['elements']}
            warnings.append('Deleted: %s' % ', '.join(fbd.display_name(P[i]) for i in deleted))
    return {'language': 'FBD', 'elements': elements, 'rungs': [], 'signals': fbd.signals(elements), 'layout': lay,
            'drawing': drawing, 'diff': marks, 'warnings': warnings,
            'pin_diff': fbd.pin_changes(before, after, {i for i, z in changes.items() if z == 'changed'})}


def _non_f(root, project):
    """Names of project blocks that are not F-blocks (for the rule "only F in an F-block")."""
    try:
        return {b['name'] for b in api_catalog(root, project)['blocks'] if not b.get('f')}
    except KeyError:
        return set()


def _validate(after, f=False, root=None, project=None, before=None):
    if 'items' in after:                              # an HMI screen
        return hmi.validate(after, set(_known_tags(root, project)) if root else None, _hmi_tables(root, project) if root else True)
    if fbd.is_fbd(after):
        return fbd.validate(after, f, _non_f(root, project) if f and root else (), before)
    return model.validate(after, before)


NO_BLOCK = ('hmi_screen', 'tags')                    # edits of no block: neither the SimaticML nor the documents way


def api_edit_detail(data, uid, width=0, root=None):
    """Change + "after" drawing with the diff, LAD rule errors, state transitions."""
    _, s, u = state.find(data, uid)
    if u.get('kind') in ('interface', 'delete_member'):
        res = {'interface': _interface_rows(u), 'diff': {}, 'drawing': None, 'elements': [], 'rungs': [], 'warnings': []}
    elif u.get('kind') == 'texts':
        res = {'diff': {}, 'drawing': None, 'elements': [], 'rungs': [], 'warnings': []}
    elif u.get('kind') == 'delete_network':                 # "before -> nothing": the network drawn, every element deleted
        res = _diff_drawing(u['before'], u['before'], width)
        res['diff'] = {p['id']: 'deleted' for p in u['before']['elements']}
        res['warnings'].append('NW %d "%s" is deleted — the networks after it move up by one (NW %d → NW %d …)' % (
            u['nw'], u['title'], u['nw'] + 1, u['nw']))
    elif u.get('kind') == 'tags':                     # P14: table · tag · name before → after · comment before → after · delete
        res = {'diff': {}, 'drawing': None, 'elements': [], 'rungs': [], 'warnings': []}
        res['tags_table'], res['warnings'] = tags.detail(u)
    elif u.get('kind') == 'hmi_screen':
        b = u['before'].get('screen')
        c = hmi.compare(b, u['after'])
        res = {'screen_diff': c, 'ghosts': [i for i in (b or {}).get('items', []) if i['name'] in c['deleted']],
               'diff': {}, 'drawing': None, 'elements': [], 'rungs': [], 'warnings': []}
        try:
            hmi_writes(u)
        except state.StateError as e:
            res['upload_note'] = str(e)
    else:
        res = _diff_drawing(_before(u), u['after'], width)
        if root:
            res['warnings'] += _operand_warnings(root, data, u)
        if 'title_after' in u or 'comment_after' in u:
            res['texts'] = {k: [u.get(old) or '', u.get(k, u.get(old) or '')]
                            for k, old in (('title_after', 'title'), ('comment_after', 'comment_before')) if k in u}
    if _text_rows(u):                                 # P13: network · title before → after · comment before → after
        res['texts_table'] = _text_rows(u)
    why = root and u.get('kind') not in NO_BLOCK and xml_reason(root, u, s.get('tia'))
    try:
        refused = root and u.get('kind') not in NO_BLOCK + ('interface',) and xml_refused(root, u)
    except Exception as e:                            # the detail must open even when the check itself breaks
        refused = 'not checked (%s)' % e if why else None
    if why:
        res['upload_via'] = 'SimaticML (%s)' % why
    elif root and u.get('kind') not in NO_BLOCK and not refused and (s.get('tia') or {}).get('upload') != 'documents':
        res['upload_via'] = 'SimaticML (%s)' % PREFER_XML
    if refused:                                       # D10c: told at propose time, not only by the Upload
        res['warnings'].insert(0, 'Upload through SimaticML cannot write this edit: %s — %s' % (refused, (
            'this edit goes that way (%s), so Upload refuses it: make the change by hand (TIA steps)' % why) if why else (
            'it goes through documents alone, but not in a group with a new network, an OB or a GRAPH block, with the TIA '
            'setting "every Upload through SimaticML" or with an Upload without CompileBlock')))
    if _outside_note(u):                              # D26 / P12 / answer 7: the blocks outside, checked at the Upload
        res['warnings'].append('%s: only %s itself is checked here — the Upload reads the cross-references of %s (Reader: '
                               'instance DBs, callers, HMI) first and refuses, NOTHING WRITTEN, while anything outside '
                               'uses them or the Reader cannot tell' % (u['id'], u['block'], ', '.join(
                                   m['name'] for m in u['members'])))
    nw_ = _not_writable(u)
    if _adopted_unchanged(u):                         # P8 b: nothing to write
        res['upload_note'] = ADOPT_NOTE
        res['adopt_check'] = u['state'] == 'Approved'
    elif nw_:                                         # D28: refused by the Upload before any write
        res['warnings'].insert(0, 'Upload cannot write this edit: %s' % nw_)
        res['upload_note'] = nw_
    elif _reorder_only(u):                            # D24: refused by the Upload before any write
        res['upload_note'] = REORDER_ONLY
    elif refused and why:
        res['upload_note'] = 'Upload through SimaticML (%s) refused — %s; make the change by hand (TIA steps)' % (why, refused)
    elif u.get('group'):
        res['upload_note'] = 'member of group %s — Upload is on the group page (members in order)' % u['group']['id']
    res['tia'] = s.get('tia')
    if s.get('unsafe_to_save'):
        res['tia_unsafe'] = s['unsafe_to_save']
        if (s.get('unsafe_check') or {}).get('mark') == s['unsafe_to_save']:
            res['tia_unsafe_check'] = {k: s['unsafe_check'][k] for k in ('time', 'blocks')}
    k = u.get('checks') or []
    if state.rank(u['state']) >= state.STATES.index('Checked') and k and k[-1].get('match') is False:
        res['warnings'].insert(0, 'The last export check is a MISMATCH, but the change is already %s — the state does not go '
                                     'back by itself; check what was written to the project.' % u['state'])
    following, previous = state.transitions(u)
    res['can_revert'] = u['state'] in REVERTIBLE and u.get('kind') not in NO_BLOCK    # P8: no revert of HMI / tags
    res['can_adopt'] = u['state'] in ADOPTABLE and u.get('kind', 'network') in ('network', 'new_network')
    res.update({'edit': u, 'next': following, 'previous': previous, 'checked_allowed': state.checked_allowed(u),
                'versions': state.next_versions(s) if following == 'Uploaded' else None,
                'errors': _validate(u['after'], u.get('f'), root, u['project'], _before(u)) if 'after' in u else []})
    return res


def api_procedure(data, uid, root=None):
    _, _, u = state.find(data, uid)
    if 'f' not in u and root:                         # older changes have no F-block flag -> take it from the export
        try:
            u = dict(u, f=_load(root, u['project'], u['block'])[1]['attributes'].get('S7_Safety') == 'TRUE')
        except KeyError:
            pass
    return dict(procedure.procedure(u), edit=uid)


# ---------- catalog, editor ----------

def api_catalog(root, project):
    if not project_index(root, project):
        raise KeyError('unknown project')
    return catalog.catalog(root, project)


def api_layout(root, body):
    """Editor / dry run: {after, before?, ops?: [op], project?, width?} -> "after" after the operations, drawing with
    the diff against "before", insertion places, LAD rule errors. Saves nothing."""
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    if fbd.is_fbd(body.get('after')):
        return _layout_fbd(body, root)
    verify_model(body.get('after'))
    after = {'elements': body['after']['elements'], 'rungs': body['after']['rungs']}
    before = body.get('before')
    if before is not None:
        verify_model(before)
        if body.get('align'):                         # two exports of one network: ids follow content, not order
            after = diff.align(before, after)
    cat = []

    def template(key):                                # palette key ('NO', 'fb:FB_Belt') -> element from the catalog
        if not cat:
            cat.append(api_catalog(root, str(body.get('project', ''))))
        try:
            return catalog.element(cat[0], key)
        except KeyError as e:
            raise model.OperationError(str(e).strip("'"))
    ops = body.get('ops') or []
    if not isinstance(ops, list):
        raise state.StateError('ops must be a list of operations', 400)
    last = None
    for op in ops:
        after, last = model.apply(after, op, template)
        verify_model(after)
    res = _diff_drawing(before or after, after, int(body.get('width') or 0))
    res.update({'after': after, 'places': model.places(after, res['drawing']), 'errors': model.validate(after, before), 'last': last})
    if res['drawing'] is None:
        res['errors'].append({'id': None, 'error': 'The circuit cannot be laid out (it is not series-parallel).'})
    return res


def _layout_fbd(body, root=None):
    """FBD: operations (fbd.apply; FBD palette and catalog keys), drawing with the diff against before, insertion places, rules."""
    after = _fbd_after(body['after'])
    before = _fbd_after(dict(body['before'], language='FBD')) if isinstance(body.get('before'), dict) else None
    if before is not None and body.get('align'):
        after = _fbd_after(diff.align(before, after))
    ops = body.get('ops') or []
    if not isinstance(ops, list):
        raise state.StateError('ops must be a list of operations', 400)
    last, cat, f = None, [], bool(body.get('f'))

    def from_catalog(key):
        if not cat:
            cat.append(api_catalog(root, str(body.get('project', ''))))
        return catalog.element(cat[0], key)
    for op in ops:
        try:
            after, last = fbd.apply(after, op, from_catalog, f)
        except fbd.OperationError as e:
            raise state.StateError(str(e), 400)
    res = _diff_drawing(before or after, after, int(body.get('width') or 0))
    if res['drawing'] is not None:
        after['layout'] = fbd.layout(after['elements'])[0]
    res.update({'after': after, 'places': fbd.places(after, res['drawing']), 'last': last,
                'errors': _validate(after, f, root, str(body.get('project', '')), before)})
    return res


def _norm_type(t):
    return re.sub(r'\s+', '', str(t or '')).strip('"').lower()


def _check_interface(root, data, uid, u, body):
    """Interface edit: every member is in its section of the export with the same type (order does not matter); a member
    deletion (D26 / P12): none of them is in the export any more."""
    t, iface = block_interface(root, u['project'], u['block'], str(body['export_ts']) if body.get('export_ts') else None)
    diffs = []
    if u.get('kind') == 'delete_member':
        left = ['%s (%s)' % (x['name'], sec) for sec, v in iface.items() for x in v
                if x['name'].lower() in {m['name'].lower() for m in u['members']}]
        diffs = ['still in the export: %s' % ', '.join(left)] if left else []
        note = 'export = proposal (%d member(s) deleted from %s)' % (len(u['members']), u['section']) if not diffs else \
            'MISMATCH: %s' % '; '.join(diffs)
        u = api_add_check(data, {'edit_id': uid, 'match': not diffs, 'export_ts': t, 'note': note, 'by': body.get('by')},
                          advance=True)
        return {'match': not diffs, 'export_ts': t, 'nw_export': None, 'note': note, 'diffs': diffs, 'edit': u}
    for m in u['members']:
        where = {sec: x for sec, v in iface.items() for x in v if x['name'].lower() == m['name'].lower()}
        if not where:
            diffs.append('missing in the export: %s : %s (%s)' % (m['name'], m['type'], u['section']))
        elif u['section'] not in where:
            diffs.append('%s is in section %s, the proposal says %s' % (m['name'], ', '.join(where), u['section']))
        elif _norm_type(where[u['section']]['type']) != _norm_type(m['type']):
            diffs.append('different type: %s : %s in the export, %s in the proposal' % (m['name'], where[u['section']]['type'], m['type']))
    match = not diffs
    note = ('export = proposal (%d member%s in %s)' % (len(u['members']), '' if len(u['members']) == 1 else 's', u['section'])
            if match else 'MISMATCH: %s' % '; '.join(diffs))
    if t == u['before'].get('export_ts'):
        note += ' · note: the export is the same as before the change'
    u = api_add_check(data, {'edit_id': uid, 'match': match, 'export_ts': t, 'note': note, 'by': body.get('by')}, advance=True)
    return {'match': match, 'export_ts': t, 'nw_export': None, 'note': note, 'diffs': diffs, 'edit': u}


def api_check_export(root, data, uid, body, batch=None):
    """Compare the change's network in the export (newest / given) with the "after" model by content
    and record the result as a check (POST /api/check). The network is found by title, then by number.
    batch (D25, a group): {'blocks': {}, 'checks': []} — each block export parsed once, the check left for one save."""
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    _, _, u = state.find(data, uid)
    if u.get('kind') in ('interface', 'delete_member'):
        return _check_interface(root, data, uid, u, body)
    if u.get('kind') == 'hmi_screen':
        return _check_hmi(root, data, uid, u, body)
    if u.get('kind') == 'tags':
        return _check_tags(root, data, uid, u, body, batch)
    key = (root, u['project'], u['block'], str(body['export_ts']) if body.get('export_ts') else None)
    blocks = batch['blocks'] if batch is not None else {}     # the export check only reads the parsed block
    if key not in blocks:
        blocks[key] = _load(*key)
    t, b = blocks[key]
    if u.get('kind') in ('delete_network', 'texts'):
        match, diffs = (_deleted_match if u['kind'] == 'delete_network' else _texts_match)(b['networks'], u)
        return _export_check(data, uid, u, body, batch, match, diffs, [], t, None)
    n, cand = _find_network(b['networks'], u)
    notes, new, language = [], u.get('kind') == 'new_network', 'FBD' if fbd.is_fbd(u['after']) else 'LAD'
    if new and n:                                     # a new network is found only by its title; its number is a note
        notes.append('the new network is NW %d in the export%s' % (
            n['nw'], '' if n['nw'] == u['nw'] else ' (expected NW %d, after NW %d)' % (u['nw'], u['after_nw'])))
    elif cand and n['nw'] != u['nw']:
        notes.append('the network moved: NW %d → NW %d (by title "%s")' % (u['nw'], n['nw'], n['title']))
    elif not cand and not new and u.get('title'):
        notes.append('title "%s" is not in the export — compared by number NW %d' % (u['title'], u['nw']))
    if len(cand) > 1:
        notes.append('the title occurs %d× in the block, compared NW %d' % (len(cand), n['nw']))
    if n is None:
        match, diffs = False, ['no network titled "%s" in the export' % u['title'] if new
                               else 'network %d is not in the export' % u['nw']]
    elif n['language'] != language or 'elements' not in n:
        match, diffs = False, ['NW %d in the export is %s' % (n['nw'], 'in %s' % (n['language'] or '?') if n['language'] != language
                                                              else 'unreadable (%s)' % n.get('error'))]
    else:
        match, diffs = (fbd.content_match(u['after'], n) if language == 'FBD'
                        else diff.content_match(u['after'], n, ordered=True))     # D24: a rung order TIA did not take
    if n is not None:
        for k, have, what in (('title_after', n['title'], 'title'), ('comment_after', n.get('comment') or '', 'comment')):
            if k in u and _lines(have) != _lines(u[k]):
                match = False
                diffs = diffs + ['%s in the export "%s", the proposal "%s"' % (what, have, u[k])]
    return _export_check(data, uid, u, body, batch, match, diffs, notes, t, n)


def _export_check(data, uid, u, body, batch, match, diffs, notes, t, n):
    """The check record of api_check_export (or left for the batch)."""
    if t == u['before'].get('export_ts'):
        notes.append('note: the export is the same as before the change')
    note = ('export = proposal' if match else 'MISMATCH: %s' % '; '.join(diffs)) + ''.join(' · ' + x for x in notes)
    check = {'edit_id': uid, 'match': match, 'export_ts': t, 'note': note, 'by': body.get('by')}
    if batch is None:
        u = api_add_check(data, check, advance=True)
    else:
        batch['checks'].append(check)
    return {'match': match, 'export_ts': t, 'nw_export': n['nw'] if n else None, 'note': note,
            'diffs': diffs, 'edit': u}


def _deleted_match(networks, u):
    """D26 / P12: the deleted network is not in the export — by its title, an untitled one by the count of networks between
    its titled neighbours."""
    titles = [n['title'] for n in networks]
    if u['title']:
        k = titles.count(u['title'])
        return not k, ['NW "%s" is still in the export (NW %s)' % (u['title'], ', '.join(
            str(n['nw']) for n in networks if n['title'] == u['title']))] if k else []
    g = u['gap']
    try:
        a = titles.index(g['prev']) if g['prev'] else -1
        b = titles.index(g['next'], a + 1) if g['next'] else len(titles)
    except ValueError:
        return False, ['the networks around the deleted one ("%s" … "%s") are not in the export in that order' % (
            g['prev'] or '(start)', g['next'] or '(end)')]
    if b - a - 1 != g['between'] - 1:
        return False, ['%d network(s) between "%s" and "%s" in the export, %d expected after the deletion' % (
            b - a - 1, g['prev'] or '(start)', g['next'] or '(end)', g['between'] - 1)]
    return True, []


def _texts_match(networks, u):
    """P13: every network of the edit has the new title / comment in the export."""
    diffs = []
    for r in u['texts']:
        n = _find_network(networks, dict(r, kind='network'))[0]
        if n is None:
            diffs.append('NW %d ("%s") is not in the export' % (r['nw'], r.get('title_after') or r['title']))
            continue
        for k, have, what in (('title_after', n['title'], 'title'), ('comment_after', n.get('comment') or '', 'comment')):
            if k in r and _lines(have) != _lines(r[k]):
                diffs.append('NW %d %s in the export "%s", the proposal "%s"' % (n['nw'], what, have, r[k]))
    return not diffs, diffs


def _find_network(networks, u):
    """The edit's network in a block -> (network | None, [networks with its title]): by title (after writing a title edit:
    the new title; a new network also by language), the one at the edit's number first; otherwise by number."""
    cand = [n for n in networks if u.get('title') and n['title'] == u['title']]
    if u.get('title_after'):
        cand = [n for n in networks if n['title'] == u['title_after']] or cand
    if u.get('kind') == 'new_network':
        cand = [n for n in cand if n['language'] == u['language']] or cand
    if cand:
        return next((x for x in cand if x['nw'] == u['nw']), cand[0]), cand
    return (networks[u['nw'] - 1] if u.get('kind') != 'new_network' and u['nw'] <= len(networks) else None), cand


def _matcher(m, ordered=False):
    """content_match for the language of a model; ordered: LAD also by the rung order (D24 — the serialization self-check)."""
    return fbd.content_match if fbd.is_fbd(m) else lambda a, b: diff.content_match(a, b, ordered=ordered)


def _write_text(file, bom, text):
    simaticml.write(file, text, bom)                  # P4: binary, the export's own line ends (documents and SimaticML)


def _lines(t):
    """Text as `.s7res` keeps it: lines without their indentation, no empty lines at the ends."""
    return '\n'.join(x.strip() for x in t.splitlines()).strip()


def api_edit_after(data, uid, body, root=None):
    """Save a proposal (editor "Save proposal", update_edit): the "after" model of a network edit, the members/section of an
    interface edit, the note. Only in state Proposal or Disapproved (the new proposal reopens it as Proposal); rule
    errors do not block saving."""
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    with state.LOCK:
        project, s, u = state.find(data, uid)
        if u['state'] not in ('Proposal', state.DISAPPROVED):
            raise state.StateError('the proposal can be changed only in state Proposal or Disapproved (now %s)' % u['state'])
        if u['state'] == state.DISAPPROVED:
            state.change_state(u, 'Proposal', body.get('by') or u.get('author') or 'AI')
        if u.get('kind') == 'hmi_screen':
            if body.get('after') is not None:
                u['after'] = _hmi_after(body['after'], u['screen'])
        elif u.get('kind') == 'interface':
            if body.get('section') is not None:
                u['section'] = _section(body['section'])
            if body.get('members') is not None:
                u['members'] = _members(body['members'], [m['name'] for v in u['before']['interface'].values() for m in v])
        elif u.get('kind', 'network') not in ('network', 'new_network'):
            pass                                      # deletions and texts edits: no "after" model (texts below)
        elif body.get('after') is not None or u.get('kind') == 'network' and not (
                body.get('title_after') is not None or body.get('comment_after') is not None):
            if body.get('after') is None:
                raise state.StateError('after: the network model is required (or title_after / comment_after)', 400)
            after = _after_model(body['after'], 'FBD' if fbd.is_fbd(body['after']) else 'LAD')
            if fbd.is_fbd(after) != fbd.is_fbd(u['after']):
                raise state.StateError('the language of the proposal (LAD/FBD) must stay the same', 400)
            u['after'] = after
        if u.get('kind') == 'network':
            _texts_after(u, body)
        if u.get('kind') == 'tags' and body.get('tags') is not None:
            u['tags'] = tags.new_edit(root, u['project'], u['table'], dict(body, **{u['side']: u['device']}),
                                      u['before']['export_ts'])['tags']
        if u.get('kind') == 'texts' and body.get('texts') is not None:
            u['texts'] = _new_texts(root, u['project'], u['block'], body, u['before']['export_ts'])['texts']
        if u.get('kind') == 'new_network':
            if body.get('title') is not None:
                u['title'] = _text(body['title'], 'title', required=True)
            if body.get('comment') is not None:
                u['comment'] = _text(body['comment'], 'comment', 2000, multiline=True) or ''
        u['edited'] = state.now()
        if body.get('note') is not None:
            u['note'] = str(body['note'])
        state.save(data, project, s)
    return {'edit': u, 'errors': _validate(u['after'], u.get('f'), root, u['project'], _before(u)) if 'after' in u else []}


# ---------- Upload (TIAC_Writer) and Check (TIAC_Reader) ----------

TIA_LOCK = threading.Lock()          # one TIA instance = one Upload / Check at a time
CONNECTION_ERROR = 'TIA is busy or the Writer/Reader cannot be started: '


def _tia(s, project, data=''):
    t = s.get('tia') or next((p.get('tia') for p in state.registry(data) if p['name'] == project), None) or {}
    if not t.get('softwarePath'):
        raise state.StateError('project %s has no TIA settings (tia: {softwarePath, plcName, groupPath?}) — '
                                 'set them in the UI on a change ("TIA settings") or through PUT /api/state/tia' % project)
    return t


def _client(mcp, role, timeout):
    cfg = (mcp or {}).get(role)
    if not cfg:
        raise mcp_client.MCPError('%s is not configured (--mcp-json / --%s-cmd)' % (role, role))
    return mcp_client.Client(cfg[0], cfg[1], timeout, 'TIAC_Writer' if role == 'writer' else 'TIAC_Reader')


def _without_call_names(m):
    """For the serialization check: compare FB/FC calls by instance (without an export the parser does not know the FB name)."""
    m = json.loads(json.dumps(m))
    for p in m['elements']:
        if p.get('call') == 'fc' and not p.get('instance'):
            p['instance'] = '"%s"' % p.get('name')
        if p.get('call') in ('fb', 'fc'):
            p['name'] = None
            p['call'] = 'fb'
    return m


def _res_text(file):
    """(BOM?, text) of the .s7res next to a .s7dcl ('' when there is none)."""
    try:
        with open(file[:-6] + '.s7res', 'rb') as f:
            raw = f.read()
    except FileNotFoundError:
        return False, ''
    return raw.startswith(b'\xef\xbb\xbf'), raw.decode('utf-8-sig')


def _texts_in_res(file, bom, new_value, new, drop=()):
    """D17b / D1: the .s7dcl with new MLC ids and their texts in the .s7res (update_records) -> both written; every new text
    must read back from the .s7res."""
    rbom, res = _res_text(file)
    res = s7dcl_write.update_records(res, new_value, new, drop)
    _write_text(file, bom, new_value)
    _write_text(file[:-6] + '.s7res', rbom or bom, res)
    got = s7dcl.load_s7res(file[:-6] + '.s7res')
    wrong = [i for i, v in new.items() if _lines(s7dcl.text_mlc(got, i)) != _lines(v)]
    if wrong:
        raise s7dcl_write.WriteError('the texts written to the .s7res do not read back (%s)' % ', '.join(wrong))


def _add_members_in_file(file, bom, text, u):
    """Interface edit: member lines into the VAR section of the exported .s7dcl, a comment as `{ S7_MLC := … }` with its
    text in the .s7res (D1); read back, every member must be there."""
    commented = [m['name'] for m in u['members'] if m.get('comment')]
    mlc = dict(zip(commented, s7dcl_write.new_ids(text, _res_text(file)[1], len(commented))))
    new_value = s7dcl_write.add_members(text, u['section'], u['members'], mlc)
    got = (catalog.interface(new_value.replace('\r\n', '\n')) or {'section': {}})['section'].get(SECTIONS[u['section']], [])
    have = {(x['name'].lower(), _norm_type(x['type'])) for x in got}
    missing = [m['name'] for m in u['members'] if (m['name'].lower(), _norm_type(m['type'])) not in have]
    if missing:
        raise s7dcl_write.WriteError('the written interface does not read back with %s' % ', '.join(missing))
    if mlc:
        _texts_in_res(file, bom, new_value, {mlc[m['name']]: m['comment'] for m in u['members'] if m['name'] in mlc})
    else:
        _write_text(file, bom, new_value)
    return '%d member(s) added to section %s%s' % (len(u['members']), u['section'],
                                                     ' (with comments)' if commented else '')


def _insert_in_file(file, bom, text, b, u):
    """New network: inserted after NW after_nw (no title attribute — the title is set after the import through the Writer's
    SetNetworkText); the text is parsed again and the new network must match the proposal."""
    if u['after_nw'] > len(b['networks']):
        raise s7dcl_write.WriteError('NW %d is not in the exported block (it has %d networks)' % (u['after_nw'], len(b['networks'])))
    if u['after_nw'] and u.get('after_title') and b['networks'][u['after_nw'] - 1]['title'] != u['after_title']:
        raise s7dcl_write.WriteError('NW %d in the project is "%s", the proposal follows "%s" — the networks moved, propose again'
                                     % (u['after_nw'], b['networks'][u['after_nw'] - 1]['title'], u['after_title']))
    new_value = s7dcl_write.insert_network(text, u['after_nw'], s7dcl_write.network_text(u['after'], s7dcl_write.templates(text)), u['language'])
    nets = s7dcl.parse_block(new_value.replace('\r\n', '\n'))['networks']
    if len(nets) != len(b['networks']) + 1:
        raise s7dcl_write.WriteError('the block does not have one network more after the insertion')
    back = nets[u['after_nw']]
    m = _matcher(u['after'], ordered=True)(_without_call_names(u['after']), _without_call_names(back))
    if not m[0]:
        raise s7dcl_write.WriteError('the serialized proposal does not match the proposal: %s' % '; '.join(m[1]))
    _write_text(file, bom, new_value)
    return 'new %s network inserted as NW %d (after NW %d)' % (u['language'], u['after_nw'] + 1, u['after_nw'])


def _network_texts(u, file):
    """(network number, title, comment) to set through SetNetworkText after the import, or None."""
    if u.get('kind') == 'new_network':
        return u['after_nw'] + 1, u['title'], u.get('comment') or None
    if 'title_after' in u or 'comment_after' in u:   # the network as _replace_in_file found it
        n = _find_network(s7dcl.load_block(file)['networks'], u)[0]
        if n is None:
            raise s7dcl_write.WriteError('network %d is not in the written block' % u['nw'])
        return n['nw'], u.get('title_after'), u.get('comment_after')
    return None


def _replace_in_file(file, u):
    """Replace the change's network (by title, otherwise by number) in the exported .s7dcl with the "after" model -> description.
    Safeguards: no F-block and no network in another language is overwritten; the replaced text is parsed again and must match the proposal."""
    with open(file, 'rb') as f:
        raw = f.read()
    bom = raw.startswith(b'\xef\xbb\xbf')
    text = raw.decode('utf-8-sig')
    b = s7dcl.load_block(file)
    if b['attributes'].get('S7_Safety') == 'TRUE':
        raise s7dcl_write.WriteError('the block is an F-block (S7_Safety) — Upload is for non-safety blocks only, change it by hand')
    if u.get('kind') in SIMATICML_ONLY:
        raise s7dcl_write.WriteError('%s — not through documents' % SIMATICML_ONLY[u['kind']])
    if u.get('kind') == 'interface':
        return _add_members_in_file(file, bom, text, u)
    if u.get('kind') == 'new_network':
        return _insert_in_file(file, bom, text, b, u)
    n = _find_network(b['networks'], u)[0]
    if n is None:
        raise s7dcl_write.WriteError('network %d ("%s") is not in the exported block' % (u['nw'], u.get('title') or ''))
    language = 'FBD' if fbd.is_fbd(u['after']) else 'LAD'
    if n['language'] != language:
        raise s7dcl_write.WriteError('NW %d is %s in the project, the proposal is %s' % (n['nw'], n['language'] or '?', language))
    match = _matcher(u['after'])
    if match(_without_call_names(u['after']), _without_call_names(u['before']))[0]:   # only the title / comment changes
        _with_texts(file, bom, text, n['nw'], u)
        return 'NW %d "%s": the logic is unchanged, only the network text is set' % (n['nw'], n['title'])
    if 'elements' not in n or not match(_without_call_names(u['before']), _without_call_names(n))[0]:
        raise s7dcl_write.WriteError('NW %d "%s" changed in the project since the proposal (its base export %s) — '
                                     'propose the change again from a fresh snapshot' % (n['nw'], n['title'],
                                                                                         u['before'].get('export_ts')))
    new_value = s7dcl_write.replace_network(text, n['nw'], s7dcl_write.network_text(u['after'], s7dcl_write.templates(text)))
    back = s7dcl.parse_block(new_value.replace('\r\n', '\n'))['networks'][n['nw'] - 1]
    ok, diffs = _matcher(u['after'], ordered=True)(_without_call_names(u['after']), _without_call_names(back))
    if not ok:
        raise s7dcl_write.WriteError('the serialized proposal does not match the proposal: %s' % '; '.join(diffs))
    _with_texts(file, bom, new_value, n['nw'], u)
    return 'NW %d "%s" replaced with the "after" model%s' % (n['nw'], n['title'], '' if n['nw'] == u['nw'] else
                                                                  ' (NW %d in the proposal — the network moved)' % u['nw'])


def _with_texts(file, bom, new_value, nw, u):
    """D17b: title_after / comment_after of a network edit go into the documents themselves (the import sets them, and the
    kept files of a failed attempt carry them); SetNetworkText after the compile stays as before."""
    texts = {k: u[x] for k, x in (('S7_NetworkTitle', 'title_after'), ('S7_NetworkComment', 'comment_after')) if u.get(x)}
    if not texts:
        _write_text(file, bom, new_value)
        return
    new_value, new, old = s7dcl_write.set_network_texts(new_value, nw, texts,
                                                        s7dcl_write.new_ids(new_value, _res_text(file)[1], len(texts)))
    _texts_in_res(file, bom, new_value, new, old)


def _path_from_text(t):
    """ResolveObjectPath answer -> 'Group/Block' (JSON with path/objectPath… or plain text)."""
    try:
        j = json.loads(t)
        if isinstance(j, str):
            t = j
        else:                                         # the real Writer: {"items": [{"path": "Group/Block", …}], "message": …}
            t = next((str(d[k]) for d in _dicts(j) for k in ('path', 'objectPath', 'resolvedPath', 'rootRelativePath')
                      if d.get(k)), t)
    except ValueError:
        pass
    return t.strip().strip('"').replace('\\', '/')


def _step(steps, name, fn):
    """Run one Writer / Reader call and record it in steps, also when it fails."""
    try:
        v = fn()
    except Exception as e:
        steps.append({'step': name, 'ok': False, 'message': str(e)[:1000]})
        raise
    steps.append({'step': name, 'ok': True, 'message': str(v)[:1000]})
    return v


def _pick_portal(inst, wanted=None):
    """The wanted TIA Portal instance, else the only one running; None = the user has to choose."""
    return next((x for x in inst if wanted and str(x['portalId']) == str(wanted)), None) or (inst[0] if len(inst) == 1 else None)


def _connect(k, steps, portal):
    """GetPortals first — Connect without portalId would start TIA Portal when none is running — then Connect {portalId}."""
    inst = portal_instances(_step(steps, 'GetPortals', lambda: k.call('GetPortals', {}))) or []
    if not inst:
        raise SnapshotError('TIA Portal is not running — open the project in TIA Portal first (Upload does not start TIA)')
    chosen = _pick_portal(inst, portal)
    if chosen is None:
        raise SnapshotError('More than one TIA Portal instance is running — choose one in the status bar')
    _step(steps, 'Connect', lambda: k.call('Connect', {'portalId': chosen['portalId']}))
    return chosen['portalId']


def _write(data, uid, write, new_state, by, note=None):
    """Store the Upload/Check record in u['writes'] and on success change the state (if nobody changed it meanwhile);
    note goes into that history entry (D12: 'waiting for Rebuild all'), and the write's F-program notices (answer 1 A:
    failsafe loud, failsafe_quiet one line; without a state change the write record carries them alone)."""
    with state.LOCK:
        project, s, u = state.find(data, uid)
        u.setdefault('writes', []).append(write)
        if new_state and u['state'] != new_state:         # a match of the check already moved it to Checked
            try:
                state.change_state(u, new_state, by)
                if note:
                    u['history'][-1]['note'] = note
                u['history'][-1].update({k: write[k] for k in ('failsafe', 'failsafe_quiet') if write.get(k)})
            except state.StateError as e:
                write['message'] += ' · state unchanged: %s' % e
        state.save(data, project, s)
    return u


def _is_f_edit(root, u):
    if 'f' in u:
        return bool(u['f'])
    try:                                              # older changes: flag from the export; unknown = treated as F
        return _load(root, u['project'], u['block'])[1]['attributes'].get('S7_Safety') == 'TRUE'
    except KeyError:
        return True


def _graph_blocks(root, project, names):
    """Names (of `names`) that are GRAPH blocks — the Reader exports those as SimaticML (.xml), not as documents."""
    xml = catalog._latest(root, project, '.xml')
    res = set()
    for n in names:
        f = xml.get(n + '.xml')
        if f:
            with open(f, encoding='utf-8-sig', errors='replace') as h:
                if '<ProgrammingLanguage>GRAPH</ProgrammingLanguage>' in h.read(200_000):
                    res.add(n)
    return res


SIMATICML_ONLY = {'delete_network': 'deleting a network: written through SimaticML only',
                  'delete_member': 'deleting interface members: written through SimaticML only',
                  'texts': 'network titles / comments of many networks: written through SimaticML only'}


def xml_reason(root, u, tia=None):
    """E4 / E5 / E7: why the edit is written through SimaticML (ExportXmlBlock → edit → ImportXmlBlock) instead of documents
    -> text, else None. ImportFromDocuments loses an OB's event class and number, fails for an FB with GRAPH (also as a
    multi-instance) and for a new network; the TIA setting upload = xml sends every Upload this way."""
    if (u.get('block_kind') or '').upper() == 'OB':
        return 'OB: documents would lose its event class and number'
    try:
        _, iface = block_interface(root, u['project'], u['block'])
    except KeyError:
        iface = {}
    types = {m['name']: m['type'].strip().strip('"') for m in iface.get('Static', [])}
    graph = _graph_blocks(root, u['project'], set(types.values()) | {u['block']})
    hit = ['%s : "%s"' % (k, t) for k, t in types.items() if t in graph]
    if hit or u['block'] in graph:
        return 'block with GRAPH (%s): importing documents fails for it' % (', '.join(hit) or 'the block itself')
    if u.get('kind') == 'new_network':
        return 'new network: importing documents fails for it'
    if u.get('kind') in SIMATICML_ONLY:
        return SIMATICML_ONLY[u['kind']]
    nested = u.get('kind', 'network') == 'network' and s7dcl_write.nested_or(u.get('after') or {})
    if nested:                                        # D15
        return '%s: importing documents fails for it ("Creation of OR gate failed with END_RUNG")' % nested
    if (tia or {}).get('upload') == 'xml':
        return 'TIA settings: every Upload through SimaticML'
    return None


ELEMENTARY = re.compile(r'(?i)^(bool|byte|word|dword|lword|u?s?int|u?d?int|u?lint|l?real|l?time|s5time|date|tod|ltod|'
                        r'time_of_day|dt|ldt|dtl|char|wchar|w?string(\[\d+\])?|variant|void|any|pointer|db_any|hw_\w+|'
                        r'block_\w+|array\b.*)$')


def _call_params(root, project, xml_text=''):
    """-> call_params(name, 'FB'|'FC') for simaticml: TIA's own CallInfo in the export, else the callee's interface from the
    newest snapshot (FC with its Ret_Val); None when the block is unknown."""
    known = simaticml.call_info(xml_text) if xml_text else {}
    blocks = {b['name']: b for b in catalog.catalog(root, project)['blocks']} if project_index(root, project) else {}

    def params(name, kind):
        if (name, kind) in known:
            return known[(name, kind)]
        b = blocks.get(name)
        if not b or b['kind'] != kind:
            return None
        # shortcut: a type that is not elementary is taken as a PLC type / FB ("…"); a struct pin would need its own case
        typ = lambda t: t if ELEMENTARY.match(t) else '"%s"' % t
        res = [(x['name'], sec, typ(x['type'])) for k, sec in (('inputs', 'Input'), ('outputs', 'Output'), ('inout', 'InOut'))
               for x in b['interface'].get(k, [])]
        if kind == 'FC':
            m = re.search(r'^FUNCTION\s+(?:"[^"]+"|\S+)\s*:\s*("?[^"\s]+"?)', s7dcl.read(find_block(root, project, name)[1]), re.M)
            if m and m.group(1).strip('"').lower() != 'void':
                res.append(('Ret_Val', 'Return', typ(m.group(1).strip('"'))))
        return res
    return params


def xml_refused(root, u):
    """What the XML way cannot write of the edit (checked before any write) -> text, else None. A network deletion needs its
    "before" (the graph that must still be in TIA)."""
    if u.get('kind') in ('interface', 'delete_member', 'texts'):
        return None
    known = _call_params(root, u['project'])
    cp = lambda name, kind: known(name, kind) or 'any'        # the export's CallInfo decides at Upload, before the import
    for m in [u['before']] if u.get('kind') == 'delete_network' else \
            ([u['before']] if u.get('kind', 'network') == 'network' else []) + [u['after']]:
        why = simaticml.unsupported(m, cp)
        if why:
            return why
    return None


NO_COMPILE = 'no CompileBlock: compiling is left to Rebuild all'
REBUILD_HINT = 'run Rebuild all in TIA (Compile → Software (rebuild all))'
# W8: a CompileBlock error starts with the SAFETY note (fail-safe users, ~300+ chars), the compiler messages follow it
COMPILE_CUT = 1500


def _upload_guard(s, check=None):
    """A failed Upload that left the project unsafe to save blocks every further Upload (each one starts with SaveProject)
    until the operator confirms TIA is fixed (api_state_tia_fixed). check() (P3, at the start of an Upload) -> what TIA says
    about the marked blocks now, added to the refusal; the mark is never cleared here."""
    if s.get('unsafe_to_save'):
        raise state.StateError('Upload refused, nothing was written: an earlier Upload left the TIA project unsafe to save '
                               '(%s). The operator fixes it in TIA first (%s, or close TIA without saving), then confirms with "TIA '
                               'is fixed" in the TIA settings of a change (POST /api/state/tia/fixed) — that allows Uploads '
                               'again%s' % (s['unsafe_to_save'], REBUILD_HINT, check() if check else ''))


def _unsafe_blocks(s):
    """The blocks of the unsafe mark (unsafe_blocks; a mark from before round 15 only as text)."""
    if s.get('unsafe_blocks'):
        return s['unsafe_blocks']
    m = re.search(r'block\(s\) (.+?) inconsistent after|during the Upload of (.+)$', s.get('unsafe_to_save') or '')
    return [x.strip() for x in (m.group(1) or m.group(2)).split(', ')] if m else []


def _unsafe_check(data, project, s, mcp, timeout, portal):
    """P3: the blocks of the unsafe mark as TIA sees them now (ResolveObjectPath + GetBlockInfo isConsistent, read only)
    -> text for the refusal; kept as unsafe_check (UI, and the confirmation records it). Clearing the mark stays human."""
    try:
        blocks, tia = _unsafe_blocks(s), _tia(s, project, data)
    except state.StateError:                          # no TIA settings: nothing to check with
        return ''
    if not blocks or not TIA_LOCK.acquire(blocking=False):
        return ''
    found, steps, sp = {}, [], tia['softwarePath']
    try:
        with _client(mcp, 'writer', timeout) as k:
            _connect(k, steps, portal)
            for b in blocks:
                try:
                    path = (tia['groupPath'] + '/' + b) if tia.get('groupPath') else _path_from_text(_step(
                        steps, 'ResolveObjectPath', lambda: k.call('ResolveObjectPath', {'softwarePath': sp, 'name': b, 'kind': 'block'})))
                    info = _json_any(_step(steps, 'GetBlockInfo', lambda: k.call('GetBlockInfo', {'softwarePath': sp, 'blockPath': path})))
                    v = next((v for d in _dicts(info) for key, v in d.items() if key.lower() == 'isconsistent'), None)
                    found[b] = v if isinstance(v, bool) else None
                except Exception:
                    found[b] = None
    except Exception as e:
        return ' · the marked block(s) could not be checked in TIA now (%s)' % _reason(e)[:300]
    finally:
        TIA_LOCK.release()
    with state.LOCK:
        s2 = state.load(data, project)
        if s2.get('unsafe_to_save') == s['unsafe_to_save']:
            s2['unsafe_check'] = {'time': state.now(), 'mark': s['unsafe_to_save'], 'blocks': found}
            state.save(data, project, s2)
    bad = [b for b, v in found.items() if v is False]
    unknown = [b for b, v in found.items() if v is None]
    if bad or unknown:
        return ' · CHECKED IN TIA NOW: %s%s' % ('still INCONSISTENT: %s' % ', '.join(bad) if bad else '', (
            '%snot known: %s' % ('; ' if bad else '', ', '.join(unknown))) if unknown else '')
    return (' · CHECKED IN TIA NOW: the marked block(s) %s are consistent. If TIA was fixed (Rebuild all, or closed without '
            'saving), confirm "TIA is fixed" — the editor does not clear the mark by itself' % ', '.join(found))


def _outside_note(u):
    """D26 / P12: a member deletion checks only its own block — the blocks outside (callers, users of the instance DB) are
    not checked -> the warning, else None."""
    if u.get('kind') != 'delete_member' or u.get('section') in ('Temp', 'Constant'):
        return None
    return ('%s: only %s itself was checked for uses of %s — blocks that call it (Input / Output / InOut) or access its '
            'instance DB ("DB_X".%s) are NOT checked and may no longer compile: check the cross-references of the member(s) '
            '(Reader cross_references_for) or compile the software before saving the project' % (
                u['id'], u['block'], ', '.join(m['name'] for m in u['members']), u['members'][0]['name']))


MATH_BOXES = {'ADD', 'SUB', 'MUL', 'DIV', 'MOD', 'NEG', 'ABS', 'INC', 'DEC', 'CALCULATE', 'EXPT', 'SQR', 'SQRT'}


def _not_writable(u):
    """D28: a network shape neither Upload way writes (in operation the generator refused it or the import failed) ->
    the rule as text, else None: a PID_… technology instruction, or a math box on a parallel branch that closes into another
    rung. Only when the edit writes the network (a change of its logic, a new network) — a title / comment change does not."""
    kind = u.get('kind', 'network')
    if kind not in ('network', 'new_network') or not isinstance(u.get('after'), dict):
        return None
    try:
        if kind == 'network' and _matcher(u['after'])(_without_call_names(u['after']), _without_call_names(u['before']))[0]:
            return None
    except Exception:                                 # a model the comparison cannot read: the Upload's own checks decide
        return None
    P = {p['id']: p for p in u['after'].get('elements') or []}
    pid = sorted({p['name'] for p in P.values() if str(p.get('name') or '').upper().startswith('PID_')})
    if pid:
        return ('D28: the network has the technology instruction %s — the editor writes no PID_… box (SimaticML does not '
                'know it, a documents import of it fails); make the change by hand in TIA (TIA steps)' % ', '.join(pid))
    for r in u['after'].get('rungs') or []:
        box = [P[i]['name'] for i in r['path'] if i in P and str(P[i].get('name') or '').upper() in MATH_BOXES]
        if box and r.get('to'):
            return ('D28: math box %s on a parallel branch that closes into another rung — the Upload does not write it '
                    '(the import of this shape failed); move the box onto its own rung or make the change by hand in TIA'
                    % ', '.join(box))
    return None


REORDER_ONLY = 'TIA import does not apply a pure rung reorder — propose the new order as a separate network'


def _reorder_only(u):
    """D24: a LAD network edit whose only change is the order of its rungs / branches (the same graph) -> REORDER_ONLY:
    neither way writes it (documents: "only the texts", SimaticML: the same graph), the export check would be a MISMATCH."""
    if u.get('kind', 'network') != 'network' or 'after' not in u or fbd.is_fbd(u['after']):
        return None
    try:
        a, b = _without_call_names(u['after']), _without_call_names(u['before'])
        return REORDER_ONLY if diff.content_match(a, b)[0] and not diff.content_match(a, b, ordered=True)[0] else None
    except Exception:                                 # a model the comparison cannot read: the Upload's own checks decide
        return None


PREFER_XML = 'preferred: a documents import re-reads every network of the block (D16)'


def _upload_why(root, members, tia, compile):
    """Why the PLC members go through SimaticML -> text, None = documents:
    - xml_reason of any of them (OB, GRAPH, new network, nested OR, TIA setting upload = xml) — SimaticML or nothing;
    - D12: no compile = always SimaticML (the documents way needs a compiled block for the network texts);
    - D16 / D1: otherwise PREFER_XML when SimaticML writes every member (a block whose SimaticML edit is refused before any
      write falls back to documents, api_upload_plc), unless the TIA setting upload = documents."""
    why = next((r for u in members for r in [xml_reason(root, u, tia)] if r), None)
    if not compile:
        return NO_COMPILE + ('; ' + why if why else '')
    if why or tia.get('upload') == 'documents' or any(xml_refused(root, u) for u in members):
        return why
    return PREFER_XML


def api_upload(root, data, uid, mcp, timeout=300, portal=None, compile=True):
    """Approved non-safety change -> TIAC_Writer (api_upload_plc; HMI: _upload_hmi) -> Signed (by TIAC_Writer).
    A group member only through the group Upload: one member alone leaves the block half changed (E8)."""
    _, s, u = state.find(data, uid)
    if u['state'] != 'Approved':
        raise state.StateError('Upload only in state Approved (now %s)' % u['state'])
    if u.get('group'):
        raise state.StateError('%s is member %d of group %s — upload the group (members in order), not one member: '
                               'alone it leaves the block half changed' % (uid, u['group']['order'], u['group']['id']))
    if _adopted_unchanged(u):
        raise state.StateError('Upload refused before any write — NOTHING WAS WRITTEN: %s' % ADOPT_NOTE)
    if _is_f_edit(root, u):
        raise state.StateError('F-block: no Upload — make the change by hand following the TIA steps')
    _upload_guard(s, lambda: _unsafe_check(data, u['project'], s, mcp, timeout, portal))
    if u.get('kind') == 'hmi_screen':
        return _upload_hmi(data, uid, u, mcp, timeout, portal)
    if u.get('kind') == 'tags':
        return _upload_tags(root, data, uid, u, mcp, timeout, portal)
    u = _as_written(u)
    if _reorder_only(u):
        raise state.StateError('Upload refused before any write: %s' % REORDER_ONLY)
    tia = _tia(s, u['project'], data)
    r = api_upload_plc(root, data, [u], mcp, timeout, portal, tia, _upload_why(root, [u], tia, compile), compile)
    return {'ok': r['ok'], 'message': r['message'], 'write': r['write'], 'edit': state.find(data, uid)[2]}


def _reason(e):
    """Text of a failed step + the Writer's errorDetail (inner Openness messages) when its answer carries one."""
    t = str(e)
    m = re.search(r'errorDetail:\s*(?=\[)', t)               # Writer: '<message> errorDetail: ["outer", "inner", ...]'
    if m:
        try:
            d = json.JSONDecoder().raw_decode(t, m.end())[0]
            return t[:m.start()].rstrip() + ' · detail: ' + '; '.join(map(str, d))
        except ValueError:
            pass
    i = t.find('{')
    if i >= 0:
        try:
            j = json.loads(t[i:])
            d = next((v for k, v in j.items() if k.lower() == 'errordetail'), None) if isinstance(j, dict) else None
            if d:
                t += ' · detail: ' + ('; '.join(map(str, d)) if isinstance(d, list) else str(d))
        except ValueError:
            pass
    return t


def _compiled(r, block=None):
    """CompileBlock / CompileSoftware answer -> raise when it reports errors (the Writer also raises, this covers an answer
    without it) or when the Writer's 'still inconsistent after the compile' lists the block (any block when None): its full
    stillInconsistent list when the answer is JSON (the message names only 15), else the message."""
    try:
        j = json.loads(r)
    except (TypeError, ValueError):
        j = None
    field = lambda d, name: next((v for k, v in d.items() if k.lower() == name), None) if isinstance(d, dict) else None
    still, count = field(j, 'stillinconsistent'), field(field(j, 'meta'), 'stillinconsistent')
    i = (r or '').find('still inconsistent after the compile')
    if isinstance(still, list):                       # CompileSoftware: the full list
        names = ' | '.join(map(str, still))
    elif count == 0:                                  # M3: the structured count says none, no text search
        names = ''
    else:                                             # fallback: the message, without CompileBlock's "Other inconsistent blocks"
        names = re.split(r' - something they depend on| Other inconsistent blocks in the PLC', r[i:i + 4000])[0] if i >= 0 else ''
    # a whole name: FB1 is not FB12 (the list holds paths 'Group/FB1', ' (fail-safe)' appended)
    if names and (block is None or re.search(r'(?<!\w)%s(?!\w)' % re.escape(block), names)):
        raise s7dcl_write.WriteError('%s still inconsistent after the compile: %s' % (block or 'the block is', names[:600]))
    if j is None:
        return r
    if isinstance(j, dict) and (str(j.get('state', '')).lower() == 'error' or (j.get('errorCount') or 0) > 0):
        raise s7dcl_write.WriteError('compiling failed: %s' % r[:600])
    return r


def _content_hash(r, name=None):
    """contentHash of an export answer: ExportXmlBlock at the top, ExportBlocksAsDocuments per item (M5: the item of name)."""
    for d in _dicts(_json_any(r)):
        h = next((v for k, v in d.items() if k.lower() == 'contenthash' and v), None)
        if h and (name is None or str(d.get('name', name)) == name):
            return h
    return None


ABSOLUTE_DB = re.compile(r'(?i)%DB\d+\.DB[XBWD]\d+(?:\.\d)?')


def _absolute_db(file):
    """P15: a documents import re-reads every network, and TIA does not parse its own export of an absolute DB access
    ('mismatched input DBW2 expecting DBANY_ABSOLUTE_ADDRESS_IDENTIFIER') -> the first one in the .s7dcl, else None."""
    with open(file, encoding='utf-8-sig', errors='replace') as f:
        m = ABSOLUTE_DB.search(f.read())
    return m.group(0) if m else None


def _group_has_f(root, project, grp):
    """D23 / P1: does the block group grp (subgroups included) hold a fail-safe block in the newest export? Unknown = yes."""
    pre = ('Blocks/%s/' % grp.strip('/')).lower()
    files = [p for k, p in catalog._latest(root, project, '.s7dcl', 'Blocks').items()
             if k.replace(os.sep, '/').lower().startswith(pre)]
    for p in files:
        with open(p, encoding='utf-8-sig', errors='replace') as f:
            if re.search(r'S7_Safety\s*:=\s*"TRUE"', f.read(20_000)):
                return True
    return not files


class NotExported(s7dcl_write.WriteError):
    """TIA exports no inconsistent block, and compiling it did not help: documents would not export it either."""


def _has_f_blocks(root, project):
    """Does the PLC of the newest export have F-blocks (a safety program)? Unknown = yes."""
    try:
        return any(b.get('f') for b in api_catalog(root, project)['blocks'])
    except (KeyError, OSError, ValueError):
        return True


def _tia_gone(k, step, portal_id):
    """D4: after a failed Writer call — is the Writer still running and the TIA Portal instance still there? -> why not, else None."""
    if k.p is None or k.p.poll() is not None:
        return 'the Writer is no longer running'
    try:
        inst = portal_instances(step('GetPortals (is TIA still running?)', lambda: k.call('GetPortals', {}, 60))) or []
    except Exception as e:
        return 'the Writer does not answer (%s)' % str(e)[:200]
    if str(portal_id) not in [str(x['portalId']) for x in inst]:
        return 'the TIA Portal instance %s is gone' % portal_id
    return None


def _set_unsafe(data, project, why, blocks=None):
    with state.LOCK:
        s = state.load(data, project)
        s['unsafe_to_save'] = '%s: %s' % (state.now(), why[:600])
        s['unsafe_blocks'] = list(blocks or [])
        s.pop('unsafe_check', None)
        state.save(data, project, s)


def _written(order, done, bad, gone):
    """D22: what a failed Upload left in TIA, in plain words -> the start of its message."""
    ids = lambda b: ', '.join(u['id'] for u in order if u['block'] == b)
    changed = [b for b, _, _ in done] if gone else list(dict.fromkeys(bad))
    restored = [] if gone else [b for b, _, _ in done if b not in bad]
    if changed:
        return 'WRITTEN PARTIALLY: %s — not back as before in TIA (changed or inconsistent)%s. ' % (
            '; '.join('%s (%s)' % (b, ids(b)) for b in changed), '; restored: ' + ', '.join(restored) if restored else '')
    if restored:
        return 'NOTHING REMAINS WRITTEN: %s imported, then restored from the export before the write. ' % ', '.join(restored)
    return 'NOTHING WAS WRITTEN. '


def api_upload_plc(root, data, members, mcp, timeout, portal, tia, why=None, compile=True):
    """Upload of PLC edits (one edit or the PLC members of a group; all Approved, non-safety): one export, one import and
    one compile per block, the members applied in the order interface → new networks → changes; the blocks in the order of
    their first member (a block with an interface edit before the blocks that call it).
    - why = None: documents — ExportBlocksAsDocuments → edit the .s7dcl → PreviewImport → ImportFromDocuments Override
      {expectedContentHash} (M5); network texts after the compile through SetNetworkText (+ CompileBlock).
    - why = text: SimaticML (E4/E5/E7) — ExportXmlBlock → edit → ImportXmlBlock {expectedContentHash}; OB: GetBlockInfo.
    Safety of the write:
    - P15: before the first write every block is prepared (export — an inconsistent block compiled first —, the edit,
      PreviewImport); one that cannot be → StateError (409), nothing written. A block with an absolute DB access (%DB1.DBW2)
      never goes through documents (TIA does not read them back, nor the restore). P2 (27. 11.): without compile these
      exports are the ones imported; with compile a block after the first import is exported again (its CallInfo after an
      interface change, P2 24. 11.).
    - D4: SaveProject once, right before the first import (TIA settings save = 'no' turns it off), so a TIA crash loses
      nothing; a Writer that dies or a TIA instance that is gone after a failed Writer call → 'TIA PORTAL MAY HAVE CRASHED',
      nothing is restored.
    - D20b / D23 / P1: when CompileBlock fails, CompileBlock of the block's group (only when no F-block is in it; never
      allowFailsafe), then CompileSoftware — only for a PLC without F-blocks (it would compile the safety program).
    - D12: compile=False — no compile after the import; the edits go Signed with the note 'waiting for Rebuild all'.
    - E8 / D10b: when anything fails after the first import, every block already imported gets its export from before the
      write back and is compiled the same way; a block that is not consistent afterwards → 'BLOCK INCONSISTENT — DO NOT SAVE
      THE PROJECT', and the project is marked unsafe to save (_upload_guard).
    - D22: a failure says NOTHING WAS WRITTEN / NOTHING REMAINS WRITTEN (imported, then restored) / WRITTEN PARTIALLY.
    -> {ok, message, write, edits}"""
    project = members[0]['project']
    order = sorted(members, key=lambda u: (UPLOAD_ORDER.get(u.get('kind', 'network'), 2), (u.get('group') or {}).get('order', 0)))
    cannot = ['%s: %s' % (u['id'], r) for u in order for r in [_not_writable(u)] if r]
    if cannot:                                        # D28: before the first write
        raise state.StateError('Upload refused before any write — NOTHING WAS WRITTEN. %s' % '; '.join(cannot))
    if why:
        refused = ['%s: %s' % (u['id'], r) for u in order for r in [xml_refused(root, u)] if r]
        if refused:                                   # before the first write
            raise state.StateError('Upload through SimaticML (%s) refused, nothing was written — %s; make the change by hand '
                                   '(TIA steps)' % (why, '; '.join(refused)))
    if not TIA_LOCK.acquire(blocking=False):
        raise state.StateError('another Upload / Check is running — wait until it ends')
    try:                                              # an Upload that ended meanwhile may have marked the project unsafe
        _upload_guard(state.load(data, project))
    except Exception:
        TIA_LOCK.release()
        raise
    save, software = tia.get('save') != 'no', compile and not _has_f_blocks(root, project)
    steps, work, done, restore, bad, previews = [], tempfile.mkdtemp(prefix='tiac_upload_'), [], [], [], []
    saved, gone, fallback, xml_blocks, fsafe = False, None, [], [], []
    sp = tia['softwarePath']

    def step(name, fn):
        return _step(steps, name, fn)

    def fcall(k, label, tool, arg, *t):
        """A compile call; answer 1 (A): a compile that covered the safety program is collected for the top of the
        message (fsafe) — never a refusal."""
        where = '%s%s %s' % (label, tool, arg.get('path') or arg.get('softwarePath'))
        try:
            r = k.call(tool, arg, *t)
        except Exception as e:
            fsafe.extend(x for x in [_failsafe_note(where, str(e))] if x and x not in fsafe)
            raise
        fsafe.extend(x for x in [_failsafe_note(where, r)] if x and x not in fsafe)
        return r

    def consistent(k, sp, bpath, label=''):
        """CompileBlock; when it fails, CompileBlock of its group (D23 / P1: a block that compiles only with the blocks of its
        group) when the group holds no F-block, then CompileSoftware (D20b) if allowed; raises when the block stays
        inconsistent. Never allowFailsafe. Openness V21 has no 'rebuild all' (round W7): what this does not fix needs Rebuild
        all by hand."""
        block, grp = bpath.rsplit('/', 1)[-1], bpath.rsplit('/', 1)[0] if '/' in bpath else ''
        dead = lambda: k.p is None or k.p.poll() is not None
        try:
            step(label + 'CompileBlock', lambda: _compiled(fcall(k, label, 'CompileBlock', {'softwarePath': sp, 'path': bpath}), block))
            return
        except Exception as e:
            if dead():
                raise
            first, errors = e, ['CompileBlock: ' + _reason(e)[:COMPILE_CUT]]
        if grp and not _group_has_f(root, project, grp):
            try:
                step(label + 'CompileBlock (group %s)' % grp,
                     lambda: _compiled(fcall(k, label, 'CompileBlock', {'softwarePath': sp, 'path': grp}), block))
                return
            except Exception as e:
                if dead():
                    raise
                errors.append('then CompileBlock of the group %s: %s' % (grp, _reason(e)[:COMPILE_CUT]))
        if not software:
            if len(errors) == 1:
                raise first
            raise s7dcl_write.WriteError(' · '.join(errors))
        try:
            step(label + 'CompileSoftware', lambda: _compiled(fcall(k, label, 'CompileSoftware', {'softwarePath': sp},
                                                                    max(timeout, OPEN_TIMEOUT)), block))
        except Exception as e:
            raise s7dcl_write.WriteError(' · '.join(errors + ['then CompileSoftware: ' + _reason(e)[:COMPILE_CUT]]))

    def exported(k, bpath, name, export, find):
        """export = (step, fn); TIA exports no inconsistent block (ExportXmlBlock refuses it, a documents export skips it):
        compile it (consistent(), before any write of it) and export again -> (answer, find())."""
        try:
            r = step(*export)
        except Exception as e:
            if 'inconsistent' not in str(e).lower():
                raise
            r = None
        if find():
            return r, find()
        try:
            consistent(k, sp, bpath)
        except Exception as e:
            raise NotExported('%s is inconsistent and does not compile (%s) — TIA exports no inconsistent block; compile it '
                              'or its group in TIA, or %s' % (name, _reason(e), REBUILD_HINT))
        r = step(*export)
        if not find():
            raise NotExported('the Writer did not export %s — compile the block in TIA' % name)
        return r, find()

    def prepare(k, block, base, where=None):
        """Everything before the import of one block, nothing of it written -> {xml, bpath, file, mine, imp, back, ob, info0,
        fallback, preview}; raises when the block cannot be written. where = (groupPath, blockPath) already resolved."""
        mine = sorted((u for u in order if u['block'] == block), key=_insert_key)   # D11
        if where:
            grp, bpath = where
        else:
            grp = tia.get('groupPath')
            if not grp:
                fpath = _path_from_text(step('ResolveObjectPath', lambda: k.call(
                    'ResolveObjectPath', {'softwarePath': sp, 'name': block, 'kind': 'block'})))
                grp = fpath.rsplit('/', 1)[0] if '/' in fpath else ''
            bpath = (grp + '/' if grp else '') + block
        p = {'grp': grp, 'bpath': bpath, 'mine': mine, 'xml': bool(why), 'ob': None, 'info0': None, 'fallback': None,
             'preview': None}
        if p['xml']:
            folder = os.path.join(work, base, 'export', block)
            file = os.path.join(folder, block + '.xml')
            try:
                r, _ = exported(k, bpath, block + '.xml', ('ExportXmlBlock', lambda: k.call('ExportXmlBlock', {
                    'softwarePath': sp, 'blockPath': bpath, 'exportPath': folder, 'preservePath': False})),
                    lambda: file if os.path.exists(file) else None)
                with open(file, 'rb') as f:
                    raw = f.read()
                bom, text = raw.startswith(b'\xef\xbb\xbf'), raw.decode('utf-8-sig')
                new, notes = step('Edit the SimaticML', lambda: simaticml.edit_block(
                    text, mine, lambda nets, u: _find_network(nets, u)[0], _call_params(root, project, text)))
                steps[-1]['message'] = ('%s: %s' % (block, '; '.join(notes)))[:1000]
                out = os.path.join(work, base, 'import', block + '.xml')
                os.makedirs(os.path.dirname(out), exist_ok=True)
                _write_text(out, bom, new)
                p['imp'] = ('ImportXmlBlock', {'softwarePath': sp, 'groupPath': grp, 'importPath': out})
                h = _content_hash(r)
                if h:
                    p['imp'][1]['expectedContentHash'] = h
                # the Writer returns no hash after an import: the restore cannot pass expectedContentHash
                p['back'] = ('ImportXmlBlock', {'softwarePath': sp, 'groupPath': grp, 'importPath': file})
                p['ob'], p['file'] = simaticml.ob_attributes(text), file
                if p['ob']:
                    p['info0'] = step('GetBlockInfo before', lambda: k.call('GetBlockInfo', {'softwarePath': sp, 'blockPath': bpath}))
            except Exception as e:
                if why != PREFER_XML or isinstance(e, NotExported):
                    raise
                p['xml'] = False                      # refused before any write of this block: documents (D16 preference)
                p['fallback'] = '%s (SimaticML: %s)' % (block, _reason(e)[:300])
        if not p['xml']:
            folder = os.path.join(work, base, 'documents' if why else 'export', block)
            find = lambda: next(iter(glob.glob(os.path.join(folder, '**', block + '.s7dcl'), recursive=True)), None)
            r, file = exported(k, bpath, block + '.s7dcl', ('ExportBlocksAsDocuments', lambda: k.call('ExportBlocksAsDocuments', {
                'softwarePath': sp, 'exportPath': folder, 'regexName': '^%s$' % re.escape(block), 'preservePath': False})), find)
            src = os.path.dirname(file)
            via = ('it was refused: ' + p['fallback']) if p['fallback'] else (
                'TIA setting "every Upload through SimaticML" — it refuses before any write what it cannot write')
            absolute = _absolute_db(file)
            if absolute:                              # P15: the import and its restore would both fail on it
                raise s7dcl_write.WriteError(
                    '%s has an absolute DB access (%s) — TIA does not import its own documents of it back ("expecting '
                    'DBANY_ABSOLUTE_ADDRESS_IDENTIFIER"), so it does not go through documents; upload it through SimaticML '
                    '(%s) or make the change by hand' % (block, absolute, via))
            repeated = s7dcl_write.repeated_ids(_res_text(file)[1])
            if repeated:                              # D1: TIA would refuse its own export ("corrupted data")
                raise s7dcl_write.WriteError(
                    '%s.s7res repeats the MLC id(s) %s — TIA does not import these documents back (corrupted data); upload '
                    'this block through SimaticML (%s)' % (block, ', '.join(repeated[:5]), via))
            orig = os.path.join(work, base, 'restore', block)
            shutil.copytree(src, orig)
            for u in mine:
                step({'interface': 'Add interface members in .s7dcl', 'new_network': 'Insert the network in .s7dcl'}.get(
                    u.get('kind'), 'Replace the network in .s7dcl'), lambda: _replace_in_file(file, u))
            p['preview'] = step('PreviewImport', lambda: k.call('PreviewImport', {
                'softwarePath': sp, 'importPath': src, 'kind': 'block', 'groupPath': grp}))
            args = {'softwarePath': sp, 'groupPath': grp, 'importPath': src, 'fileNameWithoutExtension': block,
                    'importOption': 'Override'}
            p['back'] = ('ImportFromDocuments', dict(args, importPath=orig))      # no hash: the block changed by then
            h = _content_hash(r, block)
            p['imp'] = ('ImportFromDocuments', dict(args, expectedContentHash=h) if h else args)     # M5
            p['file'] = file
        return p
    try:
        outside, xref_notes = _outside_uses(mcp, timeout, root, data, project, tia, order)
        if outside:                                   # answer 7: before the Writer is even started
            raise state.StateError('Upload refused before any write — NOTHING WAS WRITTEN. %s' % ' · '.join(outside))
        blocks = list(dict.fromkeys(u['block'] for u in order))
        try:
            with _client(mcp, 'writer', timeout) as k:
                pid = _connect(k, steps, portal)
                pre, cur = {}, blocks[0]
                try:                                  # P15: every block, before the first write
                    for cur in blocks:
                        pre[cur] = prepare(k, cur, '')
                except Exception as e:
                    if k.p is None or k.p.poll() is not None:
                        raise                         # the Writer died: recorded below as a stopped Upload
                    raise state.StateError('Upload refused before any write — NOTHING WAS WRITTEN. %s cannot be written: %s'
                                           % (cur, _reason(e)[:3 * COMPILE_CUT + 500]))
                try:
                    for block in blocks:
                        p = pre.pop(block)
                        if done and compile:          # an earlier import may change it (CallInfo, consistency): export again
                            p = prepare(k, block, 'again', (p['grp'], p['bpath']))
                        elif done:                    # P2: its export from before the first import; the block may be
                            p['imp'][1].pop('expectedContentHash', None)   # inconsistent now and the check would refuse it
                        bpath, file = p['bpath'], p['file']
                        if p['fallback']:
                            fallback.append(p['fallback'])
                        if p['preview']:
                            previews.append(p['preview'])
                        if p['xml']:
                            xml_blocks.append(block)
                        if save and not saved:                    # D4: nothing of before the Upload is lost if TIA goes down
                            step('SaveProject', lambda: k.call('SaveProject', {}))
                            saved = True
                        done.append((block, bpath, p['back']))    # from now on the block may be changed: restore on failure
                        try:
                            step(p['imp'][0], lambda: k.call(*p['imp']))
                        except Exception as e:
                            if 'state_changed' in str(e):         # refused before the write: someone else's change stays
                                done.pop()
                            raise
                        if compile:
                            consistent(k, sp, bpath)
                        if p['ob']:
                            info = step('GetBlockInfo', lambda: k.call('GetBlockInfo', {'softwarePath': sp, 'blockPath': bpath}))
                            wrong = simaticml.ob_mismatch(p['ob'], info) or simaticml.info_changed(p['info0'], info)
                            if wrong:
                                steps[-1].update(ok=False, message=('OB changed: ' + wrong)[:1000])
                                raise simaticml.XmlError('OB %s after the import: %s' % (block, wrong))
                        for u in p['mine'] if not p['xml'] else []:
                            texts = _network_texts(u, file)
                            if texts:                             # title / comment: the Writer edits the texts of the imported block
                                arg = {'softwarePath': sp, 'blockPath': bpath, 'network': texts[0], 'dryRun': False}
                                arg.update({k_: v for k_, v in (('title', texts[1]), ('comment', texts[2])) if v is not None})
                                step('SetNetworkText', lambda: k.call('SetNetworkText', arg))
                                consistent(k, sp, bpath)
                    ok, message = True, 'written %s(%s, group %s)' % (
                        'through SimaticML (%s; ' % why if xml_blocks else 'to the project (', sp, tia.get('groupPath') or '/')
                    if fallback:
                        message += ' · through documents: %s' % '; '.join(fallback)
                    if not compile:
                        message += (' · NOT COMPILED: %s wait for Rebuild all — %s; the Check can export the block only '
                                    'after it' % (', '.join(blocks), REBUILD_HINT))
                    message += ''.join(' · ' + x for x in xref_notes)
                    message += ' — save the project in TIA to keep the change%s' % (
                        ' (it was saved right before the import, without the change)' if saved else '')
                except Exception as e:
                    ok, message = False, 'Upload stopped: %s' % _reason(e)
                    if fallback:
                        message += ' · through documents: %s' % '; '.join(fallback)
                    if steps and steps[-1]['step'] == 'SaveProject' and not steps[-1]['ok']:
                        message += ' — to upload without saving first, untick "save the project before Upload" in the TIA settings'
                    gone = done and _tia_gone(k, step, pid)          # D4: a failure after the first import — is TIA still there?
                    for block, bpath, back in reversed(done if not gone else []):   # E8: back to the export from before the write
                        try:
                            step('Restore: ' + back[0], lambda: k.call(*back))
                        except Exception as e2:
                            restore.append('%s NOT RESTORED (%s) — its export from before the write is kept below'
                                           % (block, _reason(e2)[:300]))
                            bad.append(block)
                            continue
                        hashless = (' — WITHOUT a content-hash check (no hash of the block after the import), so a change '
                                    'made in TIA meanwhile was overwritten') if back[0] == 'ImportXmlBlock' else ''
                        if back[0] == 'ImportXmlBlock':
                            steps[-1]['message'] = ('UNPROTECTED (no expectedContentHash): ' + steps[-1]['message'])[:1000]
                        if not compile:
                            restore.append('%s restored from the export before the write (not compiled: %s)%s'
                                           % (block, REBUILD_HINT, hashless))
                            continue
                        try:
                            consistent(k, sp, bpath, 'Restore: ')
                            restore.append('%s restored from the export before the write%s' % (block, hashless))
                        except Exception as e3:
                            restore.append('%s restored from the export before the write, but it does not compile (%s)%s'
                                           % (block, _reason(e3)[:COMPILE_CUT], hashless))
                            bad.append(block)
        except state.StateError:                      # P15: refused before any write (409)
            raise
        except mcp_client.MCPError as e:
            ok, message = False, CONNECTION_ERROR + _reason(e)
        except SnapshotError as e:
            ok, message = False, str(e)
        except Exception as e:
            ok, message = False, 'Upload stopped: %s' % _reason(e)
        if restore:
            message += ' · ' + '; '.join(restore)
        elif done and not ok and not gone:
            message += ' · the block(s) %s may be changed and were not restored — check them in TIA' % ', '.join(b[0] for b in done)
            bad += [b[0] for b in done]
        if not ok:                                    # D22
            message = _written(order, done, bad, gone) + message
        unsafe = None
        if gone:                                      # D4
            unsafe = 'TIA Portal may have crashed during the Upload of %s' % ', '.join(b[0] for b in done)
            message = ('TIA PORTAL MAY HAVE CRASHED (%s) — nothing was restored. %s Check TIA before anything else (%s); '
                       'the edits stay Approved. %s' % (gone, 'The project was saved right before the first import '
                       '(SaveProject): reopen it, nothing of before the Upload is lost.' if saved else 'The project was '
                       'NOT saved before the import (TIA settings): unsaved changes may be lost.', ', '.join(b[0] for b in done),
                       message))
        elif bad:                                     # D10b / D20b
            unsafe = 'block(s) %s inconsistent after a failed Upload' % ', '.join(bad)
            message = ('BLOCK INCONSISTENT: %s — DO NOT SAVE THE PROJECT; %s%s%s. %s' % (
                ', '.join(bad), REBUILD_HINT, ' or close TIA without saving (the project was saved right before the import)'
                if saved else '', '' if software or not compile else ' (the editor runs no CompileSoftware: this PLC has '
                'F-blocks, compiling the safety program stays with you)', message))
        if not ok and os.path.isdir(work) and os.listdir(work):   # E7: keep the files of a failed attempt
            keep = os.path.join(data, state.check_name(project), 'upload-failed',
                                '%s-%s' % (order[0]['id'], state.now().replace(':', '').replace('-', '')))
            try:                                      # D8: a copy that fails (path too long, disk) must not skip the record
                shutil.copytree(work, keep, dirs_exist_ok=True)
                message += ' · the files of this attempt are kept in %s' % keep
            except OSError as e:
                message += ' · the files of this attempt could not be kept (%s)' % e
        loud, quiet = [t for x, t in fsafe if x], [t for x, t in fsafe if not x]
        if loud:                                      # answer 1 (A): at the very top, also above D22 / BLOCK INCONSISTENT
            message = '%s — %s' % (' · '.join(loud), message)
        write = {'time': state.now(), 'tool': 'TIAC_Writer', 'steps': steps, 'ok': ok, 'message': message}
        write.update({k: v for k, v in (('failsafe', loud), ('failsafe_quiet', quiet)) if v})
        if why and (xml_blocks or not fallback):
            write['via'] = 'SimaticML'
        if previews:
            write['preview'] = '\n'.join(previews)[:4000]
        if len(order) > 1:
            write['edits'] = [u['id'] for u in order]
        for u in order:                               # D8: whatever was written is recorded, also on a failure
            _write(data, u['id'], write, 'Signed' if ok else None, 'TIAC_Writer',
                   None if compile else 'not compiled — waiting for Rebuild all')
        if unsafe:
            _set_unsafe(data, project, unsafe, bad if not gone else [b[0] for b in done])
    finally:
        shutil.rmtree(work, ignore_errors=True)
        TIA_LOCK.release()
    return {'ok': ok, 'message': message, 'write': write, 'edits': [u['id'] for u in order]}


def api_check(root, data, uid, mcp, timeout=300):
    """Signed change -> TIAC_Reader export_to_folder (block into a new export root folder) -> export check
    -> on a match Checked (by TIAC_Reader); on a mismatch it stays Signed and the check is recorded as a mismatch."""
    project, s, u = state.find(data, uid)
    if u['state'] != 'Signed' and not (u['state'] == 'Approved' and _adopted_unchanged(u)):
        raise state.StateError('Check only in state Signed, or Approved for an edit adopted from TIA unchanged (now %s)'
                               % u['state'])
    ppath = next((p.get('project_path') for p in state.registry(data) if p['name'] == project), None)
    if u.get('kind') == 'hmi_screen':                 # the screens of the HMI into a new folder of the export root
        tool, arg, index = 'export_hmi_to_folder', {'hmiName': u['hmi'], 'include': ['screens'], 'pathPrefixes': ['Screens']}, \
            lambda: set(hmi.exports(root, project))
    elif u.get('kind') == 'tags':                     # P14: only the edit's tag table
        tool, arg = ('export_hmi_to_folder', {'hmiName': u['device'], 'include': ['tags'], 'pathPrefixes': ['Tags/' + u['table']]}) \
            if u['side'] == 'hmi' else ('export_to_folder', {'plcName': u['device'], 'include': ['tagTables'],
                                                             'pathPrefixes': ['%s/Tags/%s' % (u['device'], u['table'])]})
        index = lambda: {t for t, _ in tags.tables(root, project, u['side']).values()}
    else:
        tia = _tia(s, project, data)
        try:                                          # PLC and group from the existing export of the block
            t0, fpath, _ = find_block(root, project, u['block'])
            parts = os.path.relpath(fpath, os.path.join(root, project, t0))[:-len('.s7dcl')].replace('\\', '/').split('/')
        except KeyError:
            parts = [tia.get('plcName') or tia['softwarePath'], 'Blocks', u['block']]
        if tia.get('groupPath'):
            parts = parts[:2] + [x for x in tia['groupPath'].split('/') if x] + [u['block']]
        tool, arg, index = 'export_to_folder', {'pathPrefixes': ['/'.join(parts)], 'include': ['blocks'], 'formats': ['documents'],
                                                'plcName': tia.get('plcName') or parts[0]}, lambda: set(project_index(root, project))
    if ppath:
        arg['projectPath'] = ppath
    if not TIA_LOCK.acquire(blocking=False):
        raise state.StateError('another Upload / Check is running — wait until it ends')
    steps, k_res = [], None
    try:
        before = index()
        try:
            with _client(mcp, 'reader', timeout) as k:
                texts = _reader_export(k, arg, steps, tool=tool)
            new_items = index() - before
            ts = [x for x in re.findall(r'\d{8}-\d{6}', ' '.join(texts)) if x in new_items] or sorted(new_items)
            if not ts:
                raise s7dcl_write.WriteError("no Reader export found in the editor's export root (%s\\%s) — response: %s"
                                              % (root, project, texts[-1][:300] if texts else ''))
            k_res = api_check_export(root, data, uid, {'export_ts': ts[-1], 'by': 'TIAC_Reader'})
            steps.append({'step': 'Export check %s' % ts[-1], 'ok': k_res['match'], 'message': k_res['note']})
            ok, message = k_res['match'], ('export = proposal' if k_res['match'] else k_res['note'])
        except mcp_client.MCPError as e:
            ok, message = False, CONNECTION_ERROR + str(e)
        except (SnapshotError, s7dcl_write.WriteError, s7dcl.SourceParseError, KeyError, OSError) as e:
            ok, message = False, 'Check stopped: %s' % str(e).strip("'")
        write = {'time': state.now(), 'tool': 'TIAC_Reader', 'steps': steps, 'ok': ok, 'message': message}
        u = _write(data, uid, write, 'Checked' if ok else None, 'TIAC_Reader')
    finally:
        TIA_LOCK.release()
    return {'ok': ok, 'match': bool(k_res and k_res['match']), 'export_ts': k_res and k_res['export_ts'],
            'message': write['message'], 'write': write, 'edit': u}


# ---------- projects, TIA status, snapshots (jobs) ----------

STATUS_TIMEOUT = 30                  # one tool call of the status check (s)
OPEN_TIMEOUT = 1800                  # OpenTiaProject may start TIA Portal and open a large project


def _json_any(t):
    try:
        return json.loads(t)
    except (ValueError, TypeError):
        return None


def _dicts(x):
    """All dicts in a JSON value, depth first, the value itself first."""
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from _dicts(v)
    elif isinstance(x, list):
        for v in x:
            yield from _dicts(v)


def _project_of(d):
    """{name, path} of a project from a dict with projectPath/path/projectName/name… (tolerant: the shape is not fixed)."""
    if isinstance(d.get('attributes'), list):           # the real Writer GetProject: attributes [{name: Path, value: …}]
        d = dict(d, **{a['name'].lower(): a.get('value') for a in d['attributes']
                       if isinstance(a, dict) and isinstance(a.get('name'), str)})
    path = next((d[k] for k in ('projectPath', 'path', 'fullPath', 'filePath') if isinstance(d.get(k), str) and d[k]), '')
    name = next((d[k] for k in ('projectName', 'name', 'project') if isinstance(d.get(k), str) and d[k]), '')
    if not name and path:
        name = os.path.splitext(os.path.basename(path.replace('\\', '/')))[0]
    return {'name': name, 'path': path}


def portal_instances(t):
    """GetPortals answer -> [{portalId, project, path, attached}]; None when the answer is not JSON.
    The top-level portalId (the attached instance) is not an instance of its own."""
    j = _json_any(t)
    if j is None:
        return None
    res = []
    for d in _dicts(list(j.values()) if isinstance(j, dict) else j):
        if d.get('portalId') not in (None, '') and not any(r['portalId'] == d['portalId'] for r in res):
            pr = _project_of(next((x for x in _dicts(d) if _project_of(x)['path']), d))
            res.append({'portalId': d['portalId'], 'project': pr['name'], 'path': pr['path'],
                        'attached': bool(d.get('isConnected') or d.get('connected') or d.get('attached'))})
    return res


def project_info(t):
    """GetProject / OpenTiaProject answer -> {name, path} of the first open project (empty when not found)."""
    for d in _dicts(_json_any(t)):
        pr = _project_of(d)
        if pr['path']:
            return pr
    return {'name': '', 'path': ''}


_TREE_LINE = re.compile(r'^(\W*)(?:(PlcSoftware|HmiSoftware): )?(.+?) \[([^\]]+)\]\s*$')


def plc_list(t):
    """GetProjectTree / GetDevices / OpenTiaProject answer -> [{softwarePath, plcName}].
    Writer V21 GetProjectTree is a text tree ({"tree": "..."}): 'PlcSoftware: X [PLC Program]' under 'CPU [DeviceItem]',
    and the Writer resolves softwarePath by that DeviceItem name (verified on a real project 2026-10-14).
    shortcut: device user groups are not prefixed ('Group/CPU') — add when a grouped PLC shows up.
    Other shapes: any dict with a softwarePath (or a softwarePaths list), filtered by a kind/type field saying 'plc'."""
    res, j = [], _json_any(t)

    def add(sp, name, kind=''):
        if isinstance(sp, str) and sp and not any(r['softwarePath'] == sp for r in res):
            res.append({'softwarePath': sp, 'plcName': str(name or sp.split('/')[-1]), 'kind': str(kind or '')})
    for d in _dicts(j):
        items = []                                    # (indent, name) of the [DeviceItem] lines above the current one
        for line in (d['tree'] if isinstance(d.get('tree'), str) else '').splitlines():
            m = _TREE_LINE.match(line)
            if m and m.group(4) == 'DeviceItem':
                items = [x for x in items if x[0] < len(m.group(1))] + [(len(m.group(1)), m.group(3))]
            elif m and m.group(2) == 'PlcSoftware':
                add(next((n for i, n in reversed(items) if i < len(m.group(1))), m.group(3)), m.group(3), 'plc')
        add(d.get('softwarePath'), d.get('plcName') or d.get('name'), d.get('kind') or d.get('type'))
    for d in _dicts(j):                               # plain lists last: entries with a kind win
        for sp in d.get('softwarePaths') or []:
            add(sp, None)
    plc = [r for r in res if 'plc' in r['kind'].lower()]
    return [{'softwarePath': r['softwarePath'], 'plcName': r['plcName']} for r in (plc or res)]


def reader_export_root(mcp):
    """The Reader's own export root from its command (--export-root X) or env TIA_MCP_EXPORT_ROOT; None when unknown."""
    cfg = (mcp or {}).get('reader')
    if not cfg:
        return None
    cmd, env = cfg[0], cfg[1] or {}
    for i, x in enumerate(cmd[:-1]):
        if x == '--export-root':
            return cmd[i + 1]
    return env.get('TIA_MCP_EXPORT_ROOT')


def api_tia_status(mcp, portal_id=None, timeout=STATUS_TIMEOUT):
    """Writer GetPortals: no instance -> not running (no Connect: without portalId it would start TIA); one (or the
    chosen one) -> Connect {portalId} + GetProject -> attached; more -> choose. Reader get_project_status when attached."""
    res = {'tia': 'unknown', 'project': None, 'project_path': None, 'portalId': None, 'instances': [],
           'writer': 'configured' if (mcp or {}).get('writer') else 'missing',
           'reader': 'configured' if (mcp or {}).get('reader') else 'missing',
           'reader_export_root': reader_export_root(mcp), 'ai': 'no client', 'checked': True, 'time': state.now()}
    if res['writer'] == 'missing':
        return res
    try:
        with _client(mcp, 'writer', timeout) as w:
            inst = portal_instances(w.call('GetPortals', {}))
            if inst is None:
                raise mcp_client.MCPError('GetPortals answer is not JSON')
            res['instances'] = inst
            if not inst:
                res['tia'] = 'not running'
                return res
            chosen = _pick_portal(inst, portal_id)
            if chosen is None:
                res['tia'] = 'choose'
                return res
            res.update(tia='running', project=chosen['project'], project_path=chosen['path'], portalId=chosen['portalId'])
            w.call('Connect', {'portalId': chosen['portalId']})
            pr = project_info(w.call('GetProject', {'portalId': chosen['portalId']}))
            res.update(tia='attached', project=pr['name'] or chosen['project'], project_path=pr['path'] or chosen['path'])
    except mcp_client.MCPError as e:
        res['writer'] = 'error: %s' % str(e)[:300]
        return res
    if res['reader'] == 'configured' and res['tia'] == 'attached':
        try:
            with _client(mcp, 'reader', timeout) as r:
                r.call('get_project_status', {'projectPath': res['project_path']} if res['project_path'] else {})
        except mcp_client.MCPError as e:
            res['reader'] = 'error: %s' % str(e)[:300]
    return res


def refresh_status(h, portal_id=None):
    """Recompute the TIA status (holding TIA_LOCK: no job and no other refresh starts a Writer meanwhile) and keep it
    as the cached one; while TIA is busy the cached one is returned."""
    if not TIA_LOCK.acquire(blocking=False):
        return dict(h.tia_status, busy=True)
    try:
        chosen = portal_id or h.tia_status.get('chosen')
        st = dict(api_tia_status(h.mcp, chosen), chosen=chosen, autoconnect=h.tia_status.get('autoconnect'))
        h.tia_status.update(st)                       # one call, always the same keys: readers never see it half done
    finally:
        TIA_LOCK.release()
    return st


def sync_registry(root, data):
    """Projects found in the default export root are added to the registry (source exports)."""
    if not data:
        return
    known = {p['name'] for p in state.registry(data)}
    for name, exp in export_index(root).items():
        if name not in known:
            state.register(data, name, source='exports', export_root=root, last_snapshot=max(exp))


def api_projects(root, data, jobs):
    if data:
        items = state.registry(data)
    else:                                             # without --data: the default export root only
        items = [{'name': n, 'source': 'exports', 'export_root': root} for n in export_index(root)]
    for p in items:
        idx = project_index(p.get('export_root') or root, p['name'])
        counts = {}
        if data:
            try:
                for u in state.load(data, p['name'])['edits']:
                    counts[u['state']] = counts.get(u['state'], 0) + 1
            except (state.StateError, OSError, ValueError):
                pass
        job = next((j for j in reversed(list(jobs.values())) if j.get('project') == p['name']), None)
        p.update(exports=len(idx), latest_export=max(idx) if idx else None, edits=counts, job=job)
    running = [j for j in list(jobs.values()) if j['state'] == 'running']
    return {'projects': items, 'default_export_root': root, 'running_job': running[-1] if running else None}


def api_project_add_exports(data, body):
    """Export folder on disk: a project folder (<project>\\<YYYYMMDD-HHMMSS>\\…) or an export root with project folders."""
    raw = str(body.get('path') or '').strip().strip('"')
    path = os.path.abspath(raw) if raw else ''
    if not path or not os.path.isdir(path):
        raise state.StateError('the export folder does not exist: %s' % (raw or '(empty)'), 400)
    idx = project_index(os.path.dirname(path), os.path.basename(path))
    found = [(os.path.dirname(path), os.path.basename(path), max(idx))] if idx else \
        [(path, n, max(e)) for n, e in export_index(path).items()]
    if not found:
        raise state.StateError('no Reader export in %s (expected <project>\\<YYYYMMDD-HHMMSS>\\<PLC>\\…\\*.s7dcl)' % path, 400)
    return {'projects': [state.register(data, n, source='exports', export_root=r, last_snapshot=ts) for r, n, ts in found]}


def api_project_delete(data, name):
    """Remove from the registry only — export folders and changes (state.json) stay on disk."""
    with state.LOCK:
        items = state.registry(data)
        rest = [p for p in items if p['name'] != name]
        if len(rest) == len(items):
            raise KeyError('project %s is not registered' % name)
        state.save_registry(data, rest)
    return {'removed': name}


# ---------- AI clients (mcp_server.py registers here) ----------

AI_TIMEOUT = 60                      # a client without a heartbeat for this long is forgotten (s)


def ai_status(h):
    """-> {ai: "no client" | "connected: <name>[, <name>…]", ai_clients: [...]}; drops clients without a heartbeat."""
    now = time.time()
    for k in [k for k, c in list(h.ai_clients.items()) if now - c['seen'] > h.ai_timeout]:
        h.ai_clients.pop(k, None)
    cl = sorted(h.ai_clients.values(), key=lambda c: c['since'])
    return {'ai': 'connected: ' + ', '.join(c['name'] for c in cl) if cl else 'no client',
            'ai_clients': [{k: c[k] for k in ('id', 'name', 'version', 'since', 'last_seen')} for c in cl]}


def api_ai_heartbeat(h, body):
    """POST /api/ai/clients {id, name, version?} — register a client or refresh its heartbeat."""
    if not isinstance(body, dict) or not re.fullmatch(r'[\w-]{1,64}', str(body.get('id') or '')):
        raise state.StateError('ai client: {id: [A-Za-z0-9_-]{1,64}, name, version?}', 400)
    c = h.ai_clients.get(body['id']) or {'id': body['id'], 'since': state.now()}
    c.update(name=str(body.get('name') or 'unknown client')[:80], version=str(body.get('version') or '')[:40],
             last_seen=state.now(), seen=time.time())
    h.ai_clients[c['id']] = c
    return ai_status(h)


class SnapshotError(Exception):
    pass


JOBS_KEPT = 50                       # finished jobs kept in memory (GET /api/jobs, changelog)


def start_job(jobs, kind, project, fn):
    """Background job under TIA_LOCK (one Upload / Check / snapshot at a time) -> job record (GET /api/jobs/<id>)."""
    if not TIA_LOCK.acquire(blocking=False):
        raise state.StateError('another Upload / Check / snapshot is running — wait until it ends')
    for k in [k for k, j in list(jobs.items()) if j['state'] != 'running'][:-JOBS_KEPT]:
        jobs.pop(k, None)
    job = {'id': 'J%03d' % (max((int(k[1:]) for k in list(jobs)), default=0) + 1), 'kind': kind, 'project': project, 'state': 'running', 'steps': [],
           'exported': 0, 'chunks': 0, 'error': None, 'started': state.now(), 'finished': None}
    jobs[job['id']] = job

    def run():
        try:
            job['result'] = fn(job)
            job['state'] = 'done'
        except Exception as e:                        # the thread must always end the job and free the lock
            job['state'] = 'error'
            job['error'] = (CONNECTION_ERROR if isinstance(e, mcp_client.MCPError) else '') + str(e)[:2000]
        finally:
            job['finished'] = state.now()
            TIA_LOCK.release()
    threading.Thread(target=run, daemon=True).start()
    return job


def _reader_export(r, arg, steps, chunk=None, tool='export_to_folder'):
    """Reader export_to_folder (or export_hmi_to_folder) in chunks (complete: false -> continue with runId +
    offset=nextOffset) -> the answers; chunk(answer as a dict) is called after each one."""
    texts = []
    while True:
        t = _step(steps, '%s #%d' % (tool, len(texts) + 1), lambda: r.call(tool, arg))
        texts.append(t)
        j = _json_any(t)
        j = j if isinstance(j, dict) else {}
        if isinstance(j.get('payload'), str):             # the real Reader: {"success": true, "payload": "<JSON text>"}
            j = _json_any(j['payload']) or {}
        if chunk:
            chunk(j)
        if j.get('complete', True) is not False:
            return texts
        if j.get('nextOffset') is None or len(texts) > 10000:
            raise SnapshotError('the Reader export is not complete and gives no nextOffset: %s' % t[:300])
        arg.update(runId=j.get('runId'), offset=j['nextOffset'])


def _export_folder(j):
    """Reader answer -> (export root, project folder, ts) from the first string with a …\\<project>\\<YYYYMMDD-HHMMSS> part."""
    for d in _dicts(j):
        for v in d.values():
            if isinstance(v, str):
                parts = re.split(r'[\\/]', v)
                for i in range(len(parts) - 1, 1, -1):
                    if TS.match(parts[i]):
                        return os.sep.join(parts[:i - 1]), parts[i - 1], parts[i]
    return None


def _same(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _inside(path, root):
    """Is path the root or below it? (different drives = no)"""
    a, b = (os.path.normcase(os.path.abspath(x)) for x in (path, root))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:
        return False


def is_fake(mcp):
    """Writer or Reader command runs tests/fake_mcp.py -> the editor is a demo instance."""
    return any(os.path.basename(str(x)) == 'fake_mcp.py' for cfg in (mcp or {}).values() if cfg for x in cfg[0])


DEMO_REFUSED = 'demo instance: start the editor without fake Writer/Reader for real projects'


def snapshot(job, root, data, mcp, timeout, name=None, source='tia', path=None, portal=None, software_path=None,
             close=False):
    """TIA project -> Reader export of the whole PLC (chunked) -> registry. name None = a new project named by the Reader folder."""
    reg = next((p for p in state.registry(data) if p['name'] == name), None) if name else None
    if reg:
        source, path = reg.get('source') or source, path or reg.get('project_path')
        software_path = software_path or (reg.get('tia') or {}).get('softwarePath')
    steps = job['steps']

    def step(label, fn):
        return _step(steps, label, fn)
    if isinstance(portal, str):
        portal = int(portal) if portal.isdigit() else (portal or None)   # the Writer's portalId is a process id (integer)
    with _client(mcp, 'writer', timeout) as w:
        plcs, tree = [], ''
        if source == 'ap21':
            if not path:
                raise SnapshotError('project %s has no .ap21 path' % name)
            t = step('OpenTiaProject', lambda: w.call(
                'OpenTiaProject', dict({'path': path}, **({'portalId': portal} if portal else {})), max(timeout, OPEN_TIMEOUT)))
            portal = next((d['portalId'] for d in _dicts(_json_any(t)) if d.get('portalId') not in (None, '')), portal)
            plcs, tree = plc_list(t), t
        else:
            if not portal:
                inst = portal_instances(step('GetPortals', lambda: w.call('GetPortals', {})))
                if not inst:
                    raise SnapshotError('TIA Portal is not running — open the project in TIA Portal first '
                                        '(the editor does not start TIA for an open project)')
                if _pick_portal(inst) is None:
                    job['portal_choices'] = inst
                    raise SnapshotError('%d TIA Portal instances are running — choose one in the status bar' % len(inst))
                portal = inst[0]['portalId']
            step('Connect', lambda: w.call('Connect', {'portalId': portal}))
        pid = {'portalId': portal} if portal else {}
        pr = project_info(step('GetProject', lambda: w.call('GetProject', pid)))
        job['tia_project'] = pr['name']
        ppath = path or pr['path']
        if not plcs:
            t = step('GetProjectTree', lambda: w.call('GetProjectTree', pid))
            tree, plcs = tree + t, plc_list(t)            # each answer parsed alone: concatenated JSON is not JSON
        if not plcs:
            t = step('GetDevices', lambda: w.call('GetDevices', pid))
            tree, plcs = tree + t, plc_list(t)
        if software_path:
            plc = next((x for x in plcs if x['softwarePath'] == software_path),
                       {'softwarePath': software_path, 'plcName': software_path.split('/')[-1]})
        elif len(plcs) == 1:
            plc = plcs[0]
        else:
            job['plc_choices'] = plcs
            raise SnapshotError('the project has %d PLCs — choose one' % len(plcs) if plcs else
                                'no PLC software found (GetProjectTree / GetDevices) — give the softwarePath')
        job['plc'] = plc
        target = (reg or {}).get('export_root')
        before = set(project_index(target, name)) if target else set()
        with _client(mcp, 'reader', timeout) as r:
            arg = {'include': ['blocks', 'types', 'tagTables'], 'formats': ['documents'], 'plcName': plc['plcName'],
                   'timeBudgetSeconds': 120}
            if ppath:                                 # several TIA instances: the Reader must know which project
                arg['projectPath'] = ppath
            folders = []

            def chunk(j):                             # progress of the job while it runs
                job['chunks'] += 1
                job['exported'] += next((j[k] for k in ('processedItems', 'exported', 'exportedCount', 'count')
                                         if isinstance(j.get(k), int)), 0)
                folders.append(_export_folder(j))
            t = _reader_export(r, arg, steps, chunk)[-1]
            folder = next((f for f in folders if f), None)
            if folder is None:                        # no folder in the answer -> a new timestamp in the project's root
                new = sorted(set(project_index(target, name)) - before) if target else []
                if not new:
                    raise SnapshotError('the Reader answer names no export folder and none appeared in the project — '
                                        'the Reader writes to its own --export-root (%s): %s'
                                        % (reader_export_root(mcp) or 'unknown', t[:300]))
                folder = (target, name, new[-1])
            # shortcut: "is there an HMI" = the project tree mentions HMI/Unified — use a typed device list when the
            # Writer gives one; the HMI dump goes into the same snapshot folder (runId = its timestamp)
            if re.search(r'hmi|unified', tree, re.I):
                try:
                    _reader_export(r, dict({'runId': folder[2], 'offset': 0, 'timeBudgetSeconds': 120},
                                           **({'projectPath': ppath} if ppath else {})), steps,
                                   lambda j: job.update(hmi_chunks=job.get('hmi_chunks', 0) + 1), 'export_hmi_to_folder')
                except (mcp_client.MCPError, SnapshotError) as e:   # the PLC snapshot stands; the HMI is a warning
                    job.setdefault('warnings', []).append('HMI export failed (the PLC snapshot is complete): %s' % str(e)[:500])
        rroot, pname, ts = folder
        if reg and not (_same(rroot, reg['export_root']) and pname == name):
            raise SnapshotError(('the Reader exported to %s, but project %s reads %s — the Reader writes to its own '
                                 '--export-root and names the folder after the TIA project; make them match, or add the '
                                 'project from the Reader folder') % (os.path.join(rroot, pname, ts), name,
                                                                       os.path.join(reg['export_root'], name)))
        if not reg and any(p['name'] == pname and not _same(p['export_root'], rroot) for p in state.registry(data)):
            raise SnapshotError('project %s is already registered with another export root — remove it first or take '
                                'the snapshot from its card' % pname)
        p = state.register(data, pname, source=source, export_root=rroot, last_snapshot=ts,
                           project_path=path or pr['path'] or None,
                           tia={'softwarePath': plc['softwarePath'], 'plcName': plc['plcName']})
        job['project'] = pname
        if close:
            step('CloseProject', lambda: w.call('CloseProject', pid))
    return {'project': p, 'export_ts': ts, 'export_folder': os.path.join(rroot, pname, ts)}


def api_snapshot(h, name, body, source=None):
    """POST /api/projects/<name>/snapshot, or a new project from TIA (name None, source tia | ap21) -> job."""
    body = body if isinstance(body, dict) else {}
    if not h.data:
        raise state.StateError('the server runs without --data', 503)
    if name and not any(p['name'] == name for p in state.registry(h.data)):
        raise KeyError('project %s is not registered' % name)
    path = str(body.get('path') or '').strip().strip('"') or None
    if source == 'ap21' and not (path and re.search(r'\.(ap|als)\d+$', path, re.I)):
        raise state.StateError('give the full path of a .apXX project or .alsXX session file', 400)
    portal = body.get('portalId') or (h.tia_status.get('portalId') if h.tia_status.get('tia') == 'attached' else None)
    return start_job(h.jobs, 'snapshot', name, lambda job: snapshot(
        job, h.root, h.data, h.mcp, h.mcp_timeout, name, source or 'tia', path, portal,
        str(body.get('softwarePath') or '') or None, bool(body.get('close'))))


# ---------- changelog (D3): one timeline from state.json, export folders and jobs — no storage of its own ----------

def _ts_time(ts):
    return '%s-%s-%sT%s:%s:%s' % (ts[:4], ts[4:6], ts[6:8], ts[9:11], ts[11:13], ts[13:15])


def _full_export(root, project, ts):
    """A snapshot exports blocks + tag tables, a Check only one block: a Tags folder marks a full export."""
    return bool(glob.glob(os.path.join(glob.escape(os.path.join(root, project, ts)), '*', 'Tags')))


def _cell(s):
    return str(s if s is not None else '').replace('\r', ' ').replace('\n', ' ').replace('|', '\\|')


def changelog_markdown(project, items):
    """Markdown: one table per day; every edit row carries block + number + network title, the way TIA shows it."""
    out, day = ['# Changelog — %s' % project], None
    if not items:
        out += ['', 'Nothing recorded yet.']
    for x in items:
        if x['time'][:10] != day:
            day = x['time'][:10]
            out += ['', '## %s' % day, '', '| Time | Event | Block · network | By | Details |', '|---|---|---|---|---|']
        what = '%s %s' % (x['edit'], x['kind']) if x.get('edit') else x['kind']
        where = x.get('where') or ''
        out.append('| %s | %s | %s | %s | %s |' % tuple(_cell(v) for v in (x['time'][11:19], what, where, x['by'], x['summary'])))
    return '\n'.join(out) + '\n'


def api_changelog(root, data, project, jobs=None, since=None, until=None, edit_state=None, block=None):
    """-> {project, items: [{time, kind, edit?, block, nw, title, by, summary, …}]} oldest first.
    kind: proposed | state | upload | write | check | snapshot. state/block filter the edit items (snapshots are dropped then)."""
    exp = project_index(root, project)
    edits = state.load(data, project)['edits'] if data else []
    if not exp and not edits:
        raise KeyError('unknown project')
    items, checked = [], {}                          # checked: export ts -> edit whose Check (Reader) made it

    def add(time_, kind, summary, u=None, by=''):
        x = {'time': time_ or '', 'kind': kind, 'block': '', 'nw': None, 'title': '', 'by': by or '', 'summary': summary}
        if u:
            x.update(edit=u['id'], block=u['block'], nw=u['nw'], title=u.get('title') or '', block_kind=u.get('block_kind'),
                     edit_kind=u.get('kind') or 'network', where=procedure.header(u),
                     block_number=u.get('block_number'), state=u['state'])
        items.append(x)
    for u in edits:
        hist = u.get('history') or []
        add(u.get('time'), 'proposed', u.get('note') or 'proposal', u, u.get('author'))
        for i, h in enumerate(hist):
            if i:                                     # the first entry is the proposal itself
                add(h.get('time'), 'state', '%s → %s' % (hist[i - 1]['state'], h['state']) +
                    (' ' + h['version'] if h.get('version') else '') + (': ' + h['reason'] if h.get('reason') else ''), u, h.get('by'))
                if h.get('version'):
                    items[-1]['version'] = h['version']
        reader_ts = set()
        for w in u.get('writes') or []:
            steps = w.get('steps') or []
            ts = [k['step'][len('Export check '):] for k in steps if k.get('step', '').startswith('Export check ')]
            if ts:                                    # a Check that ran: the check item below says the same
                reader_ts.update(ts)
                checked.update({t: u['id'] for t in ts})
                continue
            add(w.get('time'), 'upload' if w.get('tool') == 'TIAC_Writer' else 'write',
                '%s %s' % ('✓' if w.get('ok') else '✗', w.get('message') or ''), u, w.get('tool'))
        for k in u.get('checks') or []:
            add(k.get('time'), 'check', '%s · export %s%s' % ('match' if k.get('match') else 'MISMATCH', k.get('export_ts') or '?',
                                                             ' · ' + k['note'] if k.get('note') else ''),
                u, 'TIAC_Reader' if k.get('export_ts') in reader_ts else 'export check')
    for x in (state.load(data, project).get('deleted') or []) if data else []:
        add(x.get('time'), 'deleted', 'deleted %s %s%s' % (
            x['kind'], x['id'], ' (%s, %s)' % (x.get('where'), x.get('state')) if x['kind'] == 'edit'
            else ' (%s%s)' % ('edits ' + ', '.join(x.get('edits') or []), ' · ' + x['name'] if x.get('name') else '')), by=x.get('by'))
        items[-1].update(edit=x['id'], block=x.get('block') or '', nw=x.get('nw'))
    snap_jobs = [j for j in list((jobs or {}).values()) if j.get('kind') == 'snapshot' and j.get('project') == project]
    by_job = {j['result']['export_ts']: j for j in snap_jobs if j.get('result')}
    for ts in sorted(exp):
        if _full_export(root, project, ts):
            summary = 'snapshot: full export, %d blocks' % len(exp[ts])
        else:
            summary = 'partial export: %s' % ', '.join(sorted(exp[ts])[:5]) + (' …' if len(exp[ts]) > 5 else '')
        j = by_job.get(ts)
        if j:
            summary += ' (job %s)' % j['id']
        elif ts in checked:
            summary += ' (Check %s)' % checked[ts]
        add(_ts_time(ts), 'snapshot', summary, by='TIAC_Reader' if j or ts in checked else '')
    for j in snap_jobs:
        if j.get('state') == 'error':
            add(j.get('finished') or j.get('started'), 'snapshot', 'snapshot failed (job %s): %s' % (j['id'], j.get('error')),
                by='TIAC_Reader')

    def when(x):
        x = str(x or '')
        return _ts_time(x) if TS.match(x) else x
    since, until = when(since), when(until)
    items = [x for x in items if (not since or x['time'] >= since) and (not until or x['time'][:len(until)] <= until)
             and (not edit_state or x.get('state') == edit_state) and (not block or x.get('block') == block)]
    # shortcut: times have one-second resolution, so ties follow the usual causal order (a write, then the state it set;
    # an export, then its check); a user's click within the same second as a tool may sort wrong — add a sequence if it matters
    rank = {'proposed': 0, 'upload': 2, 'write': 2, 'snapshot': 4, 'check': 5, 'deleted': 7}
    items.sort(key=lambda x: (x['time'], rank.get(x['kind']) if x['kind'] != 'state' else
                              1 if x['by'] not in ('TIAC_Writer', 'TIAC_Reader') else 3 if x['by'] == 'TIAC_Writer' else 6))
    return {'project': project, 'items': items}


# ---------- versions (D3): snapshots of the project and their comparison ----------

def _project_at(exp, full, ts):
    """{block: ts of its copy} — the project as it was at export ts: the newest full export up to ts plus the partial
    exports after it (a block missing from a full export was removed)."""
    res = {}
    for t in sorted(exp):
        if t > ts:
            break
        if full[t]:
            res = {}
        res.update({b: t for b in exp[t]})
    return res


def api_snapshots(root, project):
    exp = project_index(root, project)
    if not exp:
        raise KeyError('unknown project')
    res = []
    for ts in sorted(exp, reverse=True):
        x = {'ts': ts, 'time': _ts_time(ts), 'block_count': len(exp[ts]), 'full': _full_export(root, project, ts)}
        if not x['full']:
            x['blocks'] = sorted(exp[ts])
        res.append(x)
    return {'project': project, 'snapshots': res}


def _wording(diffs):
    """content_match speaks of proposal / export; here it is the older / newer snapshot."""
    return [d.replace('missing in export', 'removed').replace('extra in export', 'added')
            .replace('proposal ', 'before ').replace('export ', 'after ') for d in diffs]


def _same_network(a, b):
    """-> (same, [differences]) by content (diff / fbd content_match), other languages by text."""
    la, lb = a.get('language') or 'LAD', b.get('language') or 'LAD'
    if la != lb:
        return False, ['language %s → %s' % (la, lb)]
    if la in ('LAD', 'FBD') and all('elements' in x and (la == 'FBD' or 'rungs' in x) for x in (a, b)):
        same, d = _matcher(a)(a, b)
    else:
        t = [textwrap.dedent(x.get('text') or '').strip() for x in (a, b)]
        same, d = t[0] == t[1], ['the network text differs']
    return same, ([] if same else _wording(d))


def _pair(xa, xb):
    """Networks of two versions of a block: by a title unique in both, then by equal content, then by number."""
    left, right, pairs = list(xa), list(xb), []
    ta, tb = [n['title'] for n in xa], [n['title'] for n in xb]

    def take(cond):
        for m in list(right):
            n = next((n for n in left if cond(n, m)), None)
            if n is not None:
                pairs.append((n, m))
                left.remove(n)
                right.remove(m)
    take(lambda n, m: m['title'] and n['title'] == m['title'] and ta.count(m['title']) == 1 and tb.count(m['title']) == 1)
    take(lambda n, m: _same_network(n, m)[0])
    take(lambda n, m: n['nw'] == m['nw'])
    pairs += [(n, None) for n in left] + [(None, m) for m in right]
    return sorted(pairs, key=lambda p: (p[1] or p[0])['nw'] + (0.5 if p[1] is None else 0))


def _matches(edits, block, n):
    """Edits of this block whose "after" model is this network (same title or number, same content)."""
    return [u['id'] for u in edits if u.get('block') == block and 'after' in u
            and (u.get('title') and u['title'] == n['title'] or u.get('nw') == n['nw'])
            and _same_network(dict(u['after'], language='FBD' if fbd.is_fbd(u['after']) else 'LAD'), n)[0]]


def _compare_block(root, project, name, ta, tb, edits):
    _, x = _load(root, project, name, ta)
    _, y = _load(root, project, name, tb)
    res, notes = [], []
    for na, nb in _pair(x['networks'], y['networks']):
        z = {'nw_from': na and na['nw'], 'nw_to': nb and nb['nw'], 'title': (nb or na)['title'],
             'language': (nb or na)['language'], 'notes': [], 'diffs': [], 'matches': []}
        if na is None:
            z['status'] = 'added'
        elif nb is None:
            z['status'] = 'removed'
        else:
            same, z['diffs'] = _same_network(na, nb)
            if na['title'] != nb['title']:
                z['notes'].append('title "%s" → "%s"' % (na['title'], nb['title']))
            if na.get('comment') != nb.get('comment'):
                z['notes'].append('comment changed')
            if na['nw'] != nb['nw']:
                z['notes'].append('the network moved: NW %d → NW %d' % (na['nw'], nb['nw']))
            z['status'] = 'changed' if not same or na['title'] != nb['title'] or na.get('comment') != nb.get('comment') \
                else 'moved' if na['nw'] != nb['nw'] else None
        if z['status'] is None:
            continue
        if nb is not None and z['status'] != 'moved':
            z['matches'] = _matches(edits, name, nb)
        res.append(z)
    va, vb = x.get('variables') or {}, y.get('variables') or {}
    iface = ['+ %s : %s' % (k, vb[k]) for k in vb if k not in va] + ['− %s : %s' % (k, va[k]) for k in va if k not in vb] + \
            ['%s : %s → %s' % (k, va[k], vb[k]) for k in va if k in vb and va[k] != vb[k]]
    if iface:
        notes.append('interface: ' + ', '.join(iface))
    if x['attributes'] != y['attributes']:
        notes.append('block attributes changed')
    if not res and not notes:
        notes.append('the export text differs outside the networks')
    return {'kind': y['kind'], 'number': y['number'], 'networks': res, 'notes': notes}


def _same_files(x, y):
    """Byte-equal files (both missing = equal)."""
    if not (os.path.exists(x) and os.path.exists(y)):
        return os.path.exists(x) == os.path.exists(y)
    with open(x, 'rb') as f, open(y, 'rb') as g:
        return f.read() == g.read()


def api_compare(root, data, project, a, b, block=None):
    """Two snapshots (export timestamps) -> changed blocks; per block the networks added / removed / changed / moved."""
    exp = project_index(root, project)
    if not exp:
        raise KeyError('unknown project')
    for t in (a, b):
        if t not in exp:
            raise KeyError('project %s has no export %s' % (project, t))
    full = {t: _full_export(root, project, t) for t in exp}
    A, B = _project_at(exp, full, a), _project_at(exp, full, b)
    names = sorted(set(A) | set(B))
    if block:
        if block not in names:
            raise KeyError('block %s is in neither snapshot' % block)
        names = [block]
    try:
        edits = state.load(data, project)['edits'] if data else []
    except (state.StateError, OSError, ValueError):
        edits = []
    blocks = []
    for name in names:
        ta, tb = A.get(name), B.get(name)
        if ta == tb or ta and tb and all(_same_files(exp[ta][name][:-6] + e, exp[tb][name][:-6] + e) for e in ('.s7dcl', '.s7res')):
            continue
        z = {'block': name, 'from_ts': ta, 'to_ts': tb, 'status': 'added' if not ta else 'removed' if not tb else 'changed'}
        try:
            if ta and tb:
                z.update(_compare_block(root, project, name, ta, tb, edits))
            else:
                k = _load(root, project, name, ta or tb)[1]
                z.update(kind=k['kind'], number=k['number'], networks=[], notes=[])
        except (s7dcl.SourceParseError, KeyError, OSError) as e:
            z.update(networks=[], notes=['cannot be read: %s' % e])
        blocks.append(z)
    return {'project': project, 'from': a, 'to': b, 'blocks': blocks}


def _export_path(root, project, ref, block, roots=()):
    """A .s7dcl path (only inside the export roots), or a snapshot timestamp of the project (+ block)."""
    if ref.lower().endswith('.s7dcl'):
        real = os.path.realpath(ref)
        if not any(os.path.commonpath([real, os.path.realpath(r)]) == os.path.realpath(r) for r in roots if r
                   and os.path.splitdrive(real)[0].lower() == os.path.splitdrive(os.path.realpath(r))[0].lower()):
            raise KeyError('file not found: %s' % ref)       # outside the export roots: same answer as a missing file
        if not os.path.isfile(real):
            raise KeyError('file not found: %s' % ref)
        return real
    if not (project and block):
        raise KeyError('a snapshot timestamp needs project and block')
    return find_block(root, project, block, ref)[1]


def api_compare_exports(root, project, a, b, block=None, detail='', data=None):
    """Two exports of a block (.s7dcl paths or snapshot timestamps) -> networks same / changed / added / removed.
    detail = "1:1,3:4" -> unified diff of those network pairs (A number : B number)."""
    try:
        pairs = [tuple(int(x) for x in p.split(':')) for p in detail.split(',') if p.strip()]
        if any(len(p) != 2 for p in pairs):
            raise ValueError
    except ValueError:
        raise ValueError('detail is a list like 1:1,3:4')
    try:
        roots = [root] + [p['export_root'] for p in state.registry(data)] if data is not None else [root]
        return netdiff.compare(_export_path(root, project, a, block, roots), _export_path(root, project, b, block, roots), pairs)
    except s7dcl.SourceParseError as e:
        raise ValueError('cannot be read: %s' % e)


# ---------- groups of edits (E5): one change made of several edits, written and checked together ----------

# members first declare, then insert, then change; deletions last (a network change may drop the last use of a member)
UPLOAD_ORDER = {'interface': 0, 'new_network': 1, 'network': 2, 'texts': 2, 'delete_network': 3, 'delete_member': 4}


def _insert_key(u):
    """D11: the edits of one block in the Upload order (UPLOAD_ORDER, then group order), but the new networks from the
    highest after_nw down — all after_nw count the networks of the same export, and an insertion then never moves the place
    of one still to come; two at the same place in reverse group order, so they end up in group order."""
    g = (u.get('group') or {}).get('order', 0)
    if u.get('kind') == 'new_network':
        return UPLOAD_ORDER['new_network'], -u['after_nw'], -g
    return UPLOAD_ORDER.get(u.get('kind', 'network'), 2), 0, g


def _group_members(data, gid):
    """-> (project, state, [edits of the group in order]); KeyError when missing."""
    for p in state.projects(data):
        s = state.load(data, p)
        m = sorted((u for u in s['edits'] if (u.get('group') or {}).get('id') == gid), key=lambda u: u['group']['order'])
        if m:
            return p, s, m
    raise KeyError('group %s does not exist' % gid)


def _group_view(project, gid, members):
    low = min(state.rank(u['state']) for u in members)
    no = any(u['state'] == state.DISAPPROVED for u in members)
    nok = not no and state.STATES[low] == 'Tested' and any(u['state'] == state.TESTED_NOK for u in members)
    rev = all(u['state'] == state.REVERTED for u in members)          # P8: every member reverted
    g = {'id': gid, 'project': project, 'name': members[0]['group'].get('name') or '', 'task': members[0]['group'].get('task'),
         'card': members[0]['group'].get('card') or '', 'card_title': members[0]['group'].get('card_title') or '',
         'state': state.REVERTED if rev else state.DISAPPROVED if no else state.TESTED_NOK if nok else state.STATES[low],
         'f': any(u.get('f') for u in members), 'blocks': sorted({u['block'] for u in members}),
         'members': [{'id': u['id'], 'order': u['group']['order'], 'kind': u.get('kind', 'network'), 'block': u['block'],
                      'where': procedure.header(u), 'state': u['state'], 'f': bool(u.get('f')), 'note': u.get('note') or '',
                      'uploaded': u.get('uploaded'), 'tested': u.get('tested'), 'tested_nok': u.get('tested_nok'),
                      'reverted': u.get('reverted')}
                     for u in members]}
    g['texts'] = [dict(r, block=u['block'], edit=u['id']) for u in members for r in _text_rows(u)]     # P13: one table
    g['tags'] = [dict(r, table='%s %s/%s' % (u['side'].upper(), u['device'], u['table']), edit=u['id'])
                 for u in members if u.get('kind') == 'tags' for r in u['tags']]                       # P14: one table
    g['next'] = state.STATES[low + 1] if low + 1 < len(state.STATES) and not no and not nok else None
    g['previous'] = None if rev else 'Proposal' if no else 'Uploaded' if nok else state.STATES[low - 1] if low > 0 else None
    if g['f']:
        g['f_note'] = 'one F-signature change — write all members, then compile the safety program'
    return g


def api_group_create(data, body):
    """POST /api/groups {edit_ids: [...] in order, name?} -> the group (G001…, unique across projects)."""
    ids = body.get('edit_ids') if isinstance(body, dict) else None
    if not isinstance(ids, list) or len(ids) < 2 or not all(isinstance(x, str) for x in ids) or len(set(ids)) != len(ids):
        raise state.StateError('edit_ids: at least two different edit ids, in the order they are made', 400)
    with state.LOCK:
        found = [state.find(data, x) for x in ids]
        project = found[0][0]
        if any(f[0] != project for f in found):
            raise state.StateError('the edits of a group must be in one project', 400)
        taken = [f[2]['id'] + ' (' + f[2]['group']['id'] + ')' for f in found if f[2].get('group')]
        if taken:
            raise state.StateError('already in a group: %s' % ', '.join(taken))
        n = 0
        for p in state.projects(data):
            sp = state.load(data, p)
            for u in sp['edits'] + [x for x in sp.get('deleted') or [] if x.get('kind') == 'group']:
                m = re.fullmatch(r'G(\d+)', (u.get('group') or {}).get('id') or u.get('id') or '')
                if m:
                    n = max(n, int(m.group(1)))
        gid = 'G%03d' % (n + 1)
        s = found[0][1]
        by_id = {u['id']: u for u in s['edits']}
        name = _limited(body, 'name')
        task = _task_of(body)
        extra = dict(_card_of(body), **({'task': task} if task else {}), **({'name': name} if name else {}))
        for i, x in enumerate(ids, 1):
            by_id[x]['group'] = dict({'id': gid, 'order': i}, **extra)
        state.save(data, project, s)
    return api_group(data, gid)


def _card_of(body):
    """{card?, card_title?} -> the non-empty fields only. A card is a Deck card id or link (`#123`, URL); data only."""
    return {k: _limited(body, k) for k in ('card', 'card_title') if str(body.get(k) or '').strip()}


def api_groups(data, project=None, card=None, edit_state=None):
    """GET /api/groups?project=&card=&state=: groups with their members (filter by project, card id, group state)."""
    res = []
    for p in ([project] if project else state.projects(data)):
        s = state.load(data, state.check_name(p))
        for gid in sorted({u['group']['id'] for u in s['edits'] if u.get('group')}):
            m = sorted((u for u in s['edits'] if (u.get('group') or {}).get('id') == gid), key=lambda u: u['group']['order'])
            g = _group_view(p, gid, m)
            if (not card or g['card'] == card) and (not edit_state or g['state'] == edit_state):
                res.append(g)
    return {'groups': res}


def api_group_update(data, gid, body):
    """POST /api/groups/<gid> {name?, card?, card_title?}: only the given fields change; an empty value clears the field."""
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    with state.LOCK:
        project, s, members = _group_members(data, gid)
        for k in ('name', 'card', 'card_title'):
            if k in body:
                v = _limited(body, k)
                for u in members:
                    if v or k != 'name':             # an emptied card stays '' (a missing one would be derived from the name)
                        u['group'][k] = v
                    else:
                        u['group'].pop(k, None)
        state.save(data, project, s)
    return api_group(data, gid)


GROUP_LIMITS = {'task': 200, 'goal': 1000, 'name': 200, 'card': 200, 'card_title': 200}


def _limited(body, k):
    """D27: a group / task text, stripped; too long = 400 (it was cut silently before: nothing needs the limit but sanity)."""
    v = str(body.get(k) or '').strip()
    if len(v) > GROUP_LIMITS[k]:
        raise state.StateError('%s: at most %d characters (this one has %d) — shorten it, nothing is cut' % (k, GROUP_LIMITS[k], len(v)), 400)
    return v


def _task_of(body):
    """{task: 'TASK021', goal?: '...'} -> {'id', 'goal'} (a collapsible parent of groups in the edit tree) or None."""
    t = _limited(body, 'task')
    return {'id': t, 'goal': _limited(body, 'goal')} if t else None


def api_group_task(data, gid, body):
    """POST /api/groups/<gid>/task {task, goal?} sets the task of the group; an empty task removes it."""
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    with state.LOCK:
        project, s, members = _group_members(data, gid)
        task = _task_of(body)
        for u in members:
            if task:
                u['group']['task'] = task
            else:
                u['group'].pop('task', None)
        state.save(data, project, s)
    return api_group(data, gid)


def api_group(data, gid):
    project, s, members = _group_members(data, gid)
    g = _group_view(project, gid, members)
    g['versions'] = state.next_versions(s) if g['next'] == 'Uploaded' else None
    return g


DELETABLE = ('Proposal', 'Approved', state.DISAPPROVED)      # Signed and later = already in the TIA project (force needed)


def _drop_edits(s, ids, by):
    """Remove edits from the project state, keeping a tombstone (ids are never reused; the changelog lists them).
    Only the editor's state changes, never TIA."""
    for u in [u for u in s['edits'] if u['id'] in ids]:
        s['edits'].remove(u)
        s.setdefault('deleted', []).append(dict({'id': u['id'], 'kind': 'edit', 'time': state.now(), 'by': by or 'user',
                                                 'block': u['block'], 'nw': u.get('nw'), 'where': procedure.header(u),
                                                 'state': u['state'], 'note': u.get('note') or ''},
                                                **({'forced': True} if u['state'] not in DELETABLE else {})))


def _regroup(s, gids, by):
    """After edits left their groups: renumber the rest; a group left with at most one edit is dissolved (tombstone)."""
    for gid in gids:
        rest = sorted((x for x in s['edits'] if (x.get('group') or {}).get('id') == gid), key=lambda x: x['group']['order'])
        for i, x in enumerate(rest, 1):
            x['group']['order'] = i
        if len(rest) <= 1:
            for x in rest:
                del x['group']
            s.setdefault('deleted', []).append({'id': gid, 'kind': 'group', 'time': state.now(), 'by': by or 'user',
                                                'edits': [x['id'] for x in rest]})


def _need_force(items, force):
    bad = ['%s (%s)' % (u['id'], u['state']) for u in items if u['state'] not in DELETABLE]
    if bad and not force:
        raise state.StateError('%s already written to TIA (only the editor state would be deleted, TIA is not touched) — '
                               'needs an explicit confirmation (force=1)' % ', '.join(bad))


def api_edit_delete(data, uid, by=None, force=False):
    """DELETE /api/edits/<id>[?force=1]: an edit not yet written (Proposal, Approved, Disapproved); a written one only with
    force. A group member leaves its group (the rest is renumbered; a single remaining edit is no longer a group)."""
    with state.LOCK:
        project, s, u = state.find(data, uid)
        _need_force([u], force)
        _drop_edits(s, {uid}, by)
        _regroup(s, [u['group']['id']] if u.get('group') else [], by)
        state.save(data, project, s)
    return {'project': project, 'deleted': [uid]}


def api_group_delete(data, gid, with_edits=False, by=None, force=False):
    """DELETE /api/groups/<id>[?edits=1][&force=1]: ungroup (the edits stay); edits=1 deletes the edits too (written ones
    only with force)."""
    with state.LOCK:
        project, s, members = _group_members(data, gid)
        ids = [u['id'] for u in members]
        if with_edits:
            _need_force(members, force)
            _drop_edits(s, set(ids), by)
        name = members[0]['group'].get('name') or ''
        for u in members:
            u.pop('group', None)
        s.setdefault('deleted', []).append({'id': gid, 'kind': 'group', 'time': state.now(), 'by': by or 'user',
                                            'edits': ids, 'name': name})
        state.save(data, project, s)
    return {'project': project, 'group': gid, 'deleted': ids if with_edits else []}


def api_cleanup(data, body):
    """POST /api/cleanup {project?, states?, group?, card?, older_than_days?, all?, dry_run (default true), force?, by?}:
    delete many edits. A filter is required (all=true = every edit); older_than_days = the edit reached its current state
    (the last history entry) at least that many days ago. dry_run lists what would go; a real run needs force for written states
    and first copies state.json to <data>/backups/state-<project>-<time>.json. TIA is not touched."""
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    states = body.get('states')
    if states is not None and (not isinstance(states, list) or not set(states) <= set(state.ALL_STATES)):
        raise state.StateError('states: a list from %s' % state.ALL_STATES, 400)
    days = body.get('older_than_days')
    if days is not None and (not isinstance(days, (int, float)) or isinstance(days, bool) or not 0 <= days <= 36500):
        raise state.StateError('older_than_days: a number of days 0…36500', 400)
    if not any(body.get(k) for k in ('project', 'states', 'group', 'card')) and days is None and body.get('all') is not True:
        raise state.StateError('give a filter (project, states, group, card, older_than_days) or all=true', 400)
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec='seconds') if days is not None else None
    dry, force, by = body.get('dry_run', True) is not False, body.get('force') is True, body.get('by') or 'user'
    with state.LOCK:
        found = {}
        for p in ([state.check_name(body['project'])] if body.get('project') else state.projects(data)):
            s = state.load(data, p)
            hit = [u for u in s['edits'] if (not states or u['state'] in states)
                   and (not body.get('group') or (u.get('group') or {}).get('id') == body['group'])
                   and (not body.get('card') or (u.get('group') or {}).get('card') == body['card'])
                   and (cutoff is None or ((u.get('history') or [{}])[-1].get('time') or u.get('time') or '') <= cutoff)]
            if hit:
                found[p] = (s, hit)
        written = [u['id'] for _, h in found.values() for u in h if u['state'] not in DELETABLE]
        out = {'dry_run': dry, 'count': sum(len(h) for _, h in found.values()), 'needs_force': written,
               'edits': [{'id': u['id'], 'project': p, 'state': u['state'], 'where': procedure.header(u),
                          'group': (u.get('group') or {}).get('id')} for p, (_, h) in found.items() for u in h]}
        if dry:
            return out
        if written and not force:
            raise state.StateError('%d edit(s) already written to TIA (%s) — only the editor state would be deleted; '
                                   'needs force=true' % (len(written), ', '.join(written[:10])))
        backups = []
        for p, (s, hit) in found.items():
            dst = os.path.join(data, 'backups', 'state-%s-%s.json' % (p, datetime.now().strftime('%Y%m%d-%H%M%S-%f')))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(state._file(data, p), dst)
            backups.append(dst)
            gids = sorted({u['group']['id'] for u in hit if u.get('group')})
            _drop_edits(s, {u['id'] for u in hit}, by)
            _regroup(s, gids, by)                      # also writes the tombstone of a group that lost all its edits
            state.save(data, p, s)
        return dict(out, backups=backups)


def retention(data, days):
    """--tested-retention-days (D6): delete Tested edits that were tested at least `days` days ago, as a cleanup does
    (backup of state.json, tombstones — ids are never reused)."""
    return api_cleanup(data, {'states': ['Tested'], 'older_than_days': days, 'dry_run': False, 'force': True,
                              'by': 'retention (%g days)' % days})


def _retention_loop(data, days, every=3600):
    while True:
        try:
            r = retention(data, days)
            if r['count']:
                print('retention: deleted %d Tested edit(s): %s' % (r['count'], ', '.join(x['id'] for x in r['edits'])), flush=True)
        except Exception as e:                        # a broken state.json must not stop the server; try again later
            print('retention failed: %s' % e, flush=True)
        time.sleep(every)


def api_group_state(data, gid, body):
    """Move every member to the state (members already there stay); only when every one of them can move, else 409."""
    if not isinstance(body, dict):
        raise state.StateError('the body must be a JSON object', 400)
    target = body.get('state')
    with state.LOCK:
        project, s, members = _group_members(data, gid)
        version = state.version_for(s, target, body.get('version'))       # one version for every member moved together
        why, codes = [], set()
        for u in members:
            if u['state'] == target:
                continue
            try:
                _adopt_signed_by_check(u, target)
                state.change_state(json.loads(json.dumps(u)), target, body.get('by'), body.get('reason'), version)  # a trial
            except state.StateError as e:
                why.append('%s: %s' % (u['id'], e))
                codes.add(e.code)
        if why:
            raise state.StateError('the group cannot move to %s — %s' % (target, '; '.join(why)),
                                   400 if target not in state.ALL_STATES or codes == {400} else 409)
        moved = [u for u in members if u['state'] != target]
        for u in moved:
            state.change_state(u, target, body.get('by'), body.get('reason'), version)
        _keep_version(s, moved)
        _follow_reverts(s, moved, body.get('by'))
        state.save(data, project, s)
    return api_group(data, gid)


def api_group_procedure(data, gid, root=None):
    """TIA steps of the members in order, each under its own heading."""
    project, _, members = _group_members(data, gid)
    g = _group_view(project, gid, members)
    parts, md = [], '## TIA steps — group %s%s\n' % (gid, ' · ' + g['name'] if g['name'] else '')
    if g['f']:
        md += '\n⚠ F-block: %s.\n' % g['f_note']
    compile_step = None
    for u in members:
        p = api_procedure(data, u['id'], root)
        steps = p['steps']
        if g['f']:                                    # one F-signature change: compile once, after the last member
            compile_step = next((k for k in steps if k.startswith('Compile the safety program')), compile_step)
            steps = [k for k in steps if not k.startswith('Compile the safety program')]
        parts.append({'edit': u['id'], 'header': p['header'], 'steps': steps})
    if compile_step:
        parts.append({'edit': None, 'header': 'After the last member', 'steps': [compile_step]})
    for i, x in enumerate(parts, 1):
        md += '\n### %d. %s%s\n' % (i, x['edit'] + ' — ' if x['edit'] else '', x['header']) + \
            ''.join('%d. %s\n' % (k, t) for k, t in enumerate(x['steps'], 1))
    if procedure.N in md:
        md += '\n%s = not verified in the TIA V21 help, check it in the editor.\n' % procedure.N
    return {'group': gid, 'f': g['f'], 'f_note': g.get('f_note'), 'parts': parts, 'markdown': md}


def api_group_check(root_of, data, gid):
    """Export check of every member (newest export of each block) -> {match: all matched, results}."""
    _, _, members = _group_members(data, gid)
    res, batch = [], {'blocks': {}, 'checks': []}
    try:
        for u in members:
            k = api_check_export(root_of(u['id']), data, u['id'], {}, batch)
            res.append({'edit': u['id'], 'match': k['match'], 'export_ts': k['export_ts'], 'note': k['note']})
    finally:                                          # a member that fails (no export of its block) keeps the earlier checks
        _record_checks(data, batch['checks'], True)
    return {'group': gid, 'match': all(x['match'] for x in res), 'results': res, 'view': api_group(data, gid)}


def api_group_upload(root_of, data, gid, mcp, timeout=300, portal=None, compile=True):
    """Upload of a group (every member Approved, none F). D8: what the Upload cannot do for ANY member (an HMI change the
    Writer has no tool for, what the SimaticML way does not write) is refused before the first write. Then the PLC members
    in one api_upload_plc (one import and one compile per block: interface → new networks → changes; through SimaticML for
    all of them when one needs it — xml_reason — or without compile, D12), then the HMI members one by one, only when the PLC
    part succeeded. Nothing raises after the first write: every written member is recorded (Signed) by its Upload."""
    project, s, members = _group_members(data, gid)
    root = root_of(members[0]['id'])
    if any(_is_f_edit(root, u) for u in members):     # no 'f' key = unknown: from the export, else F
        raise state.StateError('F-block in the group: no Upload — make the changes by hand following the TIA steps, '
                               'then compile the safety program once')
    not_ready = ['%s (%s)' % (u['id'], u['state']) for u in members if u['state'] != 'Approved']
    if not_ready:
        raise state.StateError('Upload of a group only when every member is Approved: %s' % ', '.join(not_ready))
    _upload_guard(s, lambda: _unsafe_check(data, project, s, mcp, timeout, portal))
    plc = [_as_written(u) for u in members if u.get('kind') not in NO_BLOCK]
    hmis = [u for u in members if u.get('kind') == 'hmi_screen']
    # P14: tags first (PLCRuleSet §2: variables before the code), a tags edit that deletes after the code (it may free them)
    first = [u for u in members if u.get('kind') == 'tags' and not any(r.get('delete') for r in u['tags'])]
    last = [u for u in members if u.get('kind') == 'tags' and u not in first]
    tia = _tia(s, project, data) if plc else {}
    why = _upload_why(root, plc, tia, compile) if plc else None
    refused = []
    for u in hmis:
        try:
            hmi_writes(u)
        except state.StateError as e:
            refused.append('%s: %s' % (u['id'], e))
    refused += ['%s: SimaticML (%s): %s' % (u['id'], why, r) for u in plc for r in [why and xml_refused(root, u)] if r]
    refused += ['%s: %s' % (u['id'], r) for u in plc for r in [_reorder_only(u)] if r]
    refused += ['%s: %s' % (u['id'], ADOPT_NOTE) for u in plc if _adopted_unchanged(u)]
    if first and plc and not refused:                 # answer 7 before the tags are written (api_upload_plc reads it again)
        refused += _outside_uses(mcp, timeout, root, data, project, tia, plc)[0]
    if hmis and not refused:                          # D5: the Writer's dry runs, before the PLC part writes anything
        refused += [r for r in [_hmi_dry_runs(mcp, timeout, portal, hmis)] if r]
    if refused:
        raise state.StateError('Upload of group %s refused before any write — %s. NOTHING WAS WRITTEN; make these members by '
                               'hand (TIA steps), then "Written by hand → Signed"' % (gid, ' · '.join(refused)))
    res, ok, via = [], True, None
    stopped = 'NOTHING WAS WRITTEN for this member: the Upload stopped before it'

    def one(u):                                       # an HMI screen or a tags member, alone
        try:
            return (_upload_tags(root, data, u['id'], u, mcp, timeout, portal) if u.get('kind') == 'tags'
                    else _upload_hmi(data, u['id'], u, mcp, timeout, portal))
        except state.StateError as e:                 # e.g. another Upload took the lock: nothing written for this member
            return {'ok': False, 'message': 'NOTHING WAS WRITTEN for this member: %s' % e}
    for u in first:
        r = one(u) if ok else {'ok': False, 'message': stopped}
        res.append({'edit': u['id'], 'ok': r['ok'], 'message': r['message']})
        ok = r['ok']
    if plc and ok:
        try:
            r = api_upload_plc(root, data, plc, mcp, timeout, portal, tia, why, compile)
            res += [{'edit': x, 'ok': r['ok'], 'message': r['message']} for x in r['edits']]
            ok, via = r['ok'], r['write'].get('via')
        except state.StateError as e:                 # refused before its first write (P15, D28) — but tags are written
            if not first:
                raise
            res += [{'edit': u['id'], 'ok': False, 'message': 'NOTHING WAS WRITTEN for this member: %s' % e} for u in plc]
            ok = False
    elif plc:
        res += [{'edit': u['id'], 'ok': False, 'message': stopped} for u in plc]
    for u in last + hmis:                             # D22: said for every member, not only for the one that failed
        r = one(u) if ok else {'ok': False, 'message': stopped}
        res.append({'edit': u['id'], 'ok': r['ok'], 'message': r['message']})
        ok = r['ok']
    ok = len(res) == len(members) and all(x['ok'] for x in res)
    return dict({'group': gid, 'ok': ok, 'results': res, 'view': api_group(data, gid)}, **({'via': via} if via else {}))


# ---------- answer 1 (A): a compile that covered the safety program is said loudly, never refused ----------

F_NOTICE = re.compile(r'(F-PROGRAM (?:MAY HAVE BEEN )?COMPILED|F-signature unchanged|F-program presumably not compiled)\b[^\n]*')
F_END = '(Safety Administration).'                  # W9: the "maybe" notice ends with this sentence


def _failsafe_note(where, text):
    """A CompileBlock / CompileSoftware answer (or error text) -> (loud, 'F-PROGRAM COMPILED - … (where)') from the Writer's
    W9 notice: its `failsafe` field {compiled: true | false | "maybe", message, signatureBefore?, signatureAfter?, usedBy},
    or an error text starting with the notice (an error carries no field). Loud = compiled is not false / the text says
    F-PROGRAM; quiet = 'F-signature unchanged' / 'F-program presumably not compiled' (one line in the history).
    No notice (a PLC without a safety program) -> None."""
    for d in _dicts(_json_any(text)):
        f = next((v for k, v in d.items() if k.lower() == 'failsafe' and isinstance(v, dict)), None)
        if f is not None:
            loud = f.get('compiled') not in (False, 'false')
            m = str(f.get('message') or '') or ('F-PROGRAM %s - F-signature: %s -> %s' % (
                'COMPILED' if f.get('compiled') is True else 'MAY HAVE BEEN COMPILED', f.get('signatureBefore') or '?',
                f.get('signatureAfter') or '?') if loud else 'F-signature unchanged (%s)' % (f.get('signatureAfter') or '?'))
            used = [str(x) for x in f.get('usedBy') or []]
            return loud, '%s%s (%s)' % (m.rstrip('.'), ' — used by fail-safe: %s' % ', '.join(used[:10]) if used else '',
                                        where)
    m = F_NOTICE.search(str(text or ''))
    if not m:
        return None
    s = m.group(0)
    i = s.find(F_END)
    s = s[:i + len(F_END)] if i >= 0 else s[:s.find('. ') + 1] if '. ' in s else s
    return m.group(1).startswith('F-PROGRAM'), '%s (%s)' % (' '.join(s[:400].split()).rstrip('.'), where)


# ---------- answer 7: a member deletion checks the cross-references (Reader) before the Upload writes anything ----------

PARAMETERS = ('Input', 'Output', 'InOut')


def _xref(k, steps, obj, tia, ppath):
    """Reader cross_references_for obj -> the result dict; raises when the answer is an error, unreadable, incomplete
    or truncated (a missing reference would not prove that nothing uses the member)."""
    arg = {'objectPath': obj, 'maxLocations': 100000, 'plcName': tia.get('plcName') or tia['softwarePath']}
    if ppath:
        arg['projectPath'] = ppath
    t = _step(steps, 'cross_references_for %s' % obj, lambda: k.call('cross_references_for', arg))
    j = _json_any(t)
    if isinstance(j, dict) and 'payload' in j:        # the real Reader: {"success": …, "payload": "<JSON text>", "error"}
        if j.get('success') is False:
            raise ValueError('%s: %s' % (obj, j.get('error') or t[:300]))
        j = _json_any(j['payload']) if isinstance(j['payload'], str) else j['payload']
    if isinstance(j, dict) and j.get('file') and not j.get('elements'):     # a large answer: the full result in a file
        with open(j['file'], encoding='utf-8-sig') as f:
            j = json.load(f)
    if not isinstance(j, dict) or not isinstance(j.get('elements'), list):
        raise ValueError('%s: unreadable answer %s' % (obj, t[:300]))
    if j.get('incomplete') or j.get('truncated'):
        raise ValueError('%s: incomplete answer (%s)' % (obj, j.get('warning') or j.get('note') or 'truncated'))
    return j


def _member_users(x, names, block):
    """Uses of the members `names` (or of anything nested in them) in an instance DB's cross-references, outside the FB
    block itself -> ['DB.member: user (type) @ location']. Only the known non-uses are skipped (a declaration, the DB-level
    instance entry, what the member itself uses or is typed by); an unknown reference type or a user without locations
    counts as a use (fail-safe)."""
    want, res = {n.lower() for n in names}, []
    for el in x['elements']:
        segs = [s.strip('"').split('[')[0].lower() for s in (el.get('name') or '').split('.')]
        if not want & set(segs[1:]):
            continue
        for us in el.get('usedBy') or []:
            locs = [l for l in us.get('locations') or [{}] if l.get('referenceType') not in ('Uses', 'InstanceType')
                    and l.get('access') not in ('Declaration', 'InstanceDB')]
            if locs and us.get('name') != block:
                res.append('%s: %s (%s) @ %s' % (el['name'], us.get('name'), us.get('typeName') or '?',
                                                 locs[0].get('referenceLocation') or '?'))
    return res


def _multi_instances(root, project, fb):
    """Blocks of the newest export that declare FB fb as a multi-instance, an array of them or a parameter instance (the
    Reader's cross-references miss them); an unreadable catalog raises (the deletion is refused)."""
    blocks = catalog.catalog(root, project)['blocks']
    return sorted({b['name'] for b in blocks for v in (b.get('interface') or {}).values() for m in v
                   if re.split(r'\s+of\s+', str(m.get('type') or ''), flags=re.I)[-1].strip().strip('"') == fb})


def _outside_uses(mcp, timeout, root, data, project, tia, members):
    """Answer 7: every delete_member edit (not Temp / Constant, not an OB) -> (refusals, notes). FB: its instance DBs and
    their users (cross_references_for of the FB: calledVia), then each instance DB's members; a parameter (Input / Output /
    InOut) of a called FB is refused (every call of it changes); a multi-instance in the newest export is refused (not in
    the cross-references); an FC parameter is refused (the Reader lists no FC callers). The Reader missing, failing or
    answering incomplete = refused (the safe side), with the round-17 explanation."""
    dels = [u for u in members if u.get('kind') == 'delete_member' and u.get('section') not in ('Temp', 'Constant')
            and (u.get('block_kind') or '').upper() != 'OB']
    if not dels:
        return [], []
    refused, notes, steps = [], [], []
    ppath = next((p.get('project_path') for p in state.registry(data) if p['name'] == project), None)
    try:
        with _client(mcp, 'reader', timeout) as k:
            for u in dels:
                names = [m['name'] for m in u['members']]
                bk = (u.get('block_kind') or '?').upper()
                if bk != 'FB':                        # FC: no callers in the Reader; unknown kind: not checkable either
                    refused.append('%s: %s is an %s — the Reader lists no callers of an %s, so deleting its %s member(s) %s '
                                   'cannot be checked; delete them by hand in TIA and update the calls' % (
                                       u['id'], u['block'], bk, bk, u['section'], ', '.join(names)))
                    continue
                multi = _multi_instances(root, project, u['block'])
                if multi:
                    refused.append('%s: %s is a multi-instance in %s — the cross-references do not cover those uses; '
                                   'delete %s by hand in TIA' % (u['id'], u['block'], ', '.join(multi), ', '.join(names)))
                    continue
                fb, found = _xref(k, steps, u['block'], tia, ppath), []
                idbs = []
                if not isinstance(fb.get('calledVia'), list) or not all(
                        isinstance(c, dict) and c.get('instanceDb') for c in fb['calledVia']):
                    raise ValueError('%s: the answer has no readable calledVia (the users of its instance DBs) — the Reader '
                                     'did not take it for an FB, or it is too old' % u['block'])
                for c in fb['calledVia']:
                    users = [str(x) for x in c.get('usedBy') or []]
                    if any(x.startswith('error:') for x in users):
                        raise ValueError('the users of the instance DB %s are unreadable (%s)' % (c.get('instanceDb'), users))
                    callers = [x for x in users if x.split(' @ ')[0] != u['block']]
                    if u['section'] in PARAMETERS and callers:
                        found.append('%s is called through %s by %s (a deleted %s parameter changes every call)' % (
                            u['block'], c.get('instanceDb'), ', '.join(callers[:5]), u['section']))
                    idbs.append(c.get('instanceDb'))
                    found += _member_users(_xref(k, steps, c.get('instanceDb'), tia, ppath), names, u['block'])
                if found:
                    refused.append('%s: %s still used outside %s — %s' % (u['id'], ', '.join(names), u['block'],
                                                                          '; '.join(found[:10])))
                else:
                    notes.append('%s: cross-references checked (Reader): no use of %s outside %s (instance DB(s): %s)' % (
                        u['id'], ', '.join(names), u['block'], ', '.join(idbs) or 'none'))
    except Exception as e:
        return ['%s: the cross-references could not be read (%s), so the deletion is refused — %s' % (
            u['id'], _reason(e)[:500], _outside_note(u)) for u in dels], []
    return refused, notes


# ---------- P8: revert an uploaded edit, adopt a manual change from TIA (new proposals linked to the original) ----------

REVERTIBLE = ('Uploaded', 'Tested', state.TESTED_NOK)
ADOPTABLE = ('Signed', 'Checked') + REVERTIBLE
ADOPTED = ('already in TIA (adopted): the fresh export %s, taken after the approval, has the network as approved — it was '
           'written by hand in TIA, no Upload needed')
ADOPT_NOTE = ('adopted from TIA unchanged — the network is already in TIA as approved, nothing to write: Check (a fresh '
              'export taken after the approval) moves it Approved → Signed → Checked')


def _matching_ts(u):
    """The export that showed u's "after" in TIA (its latest matching check), else its base export."""
    return next((k['export_ts'] for k in reversed(u.get('checks') or []) if k.get('match') and k.get('export_ts')),
                u['before'].get('export_ts'))


def _reverse(u):
    """The fields of the revert of edit u: before = u's "after", after = u's "before" (new network -> its deletion,
    deleted network -> a new one at its place, added members -> their deletion and back, texts swapped)."""
    ts, kind = _matching_ts(u), u.get('kind', 'network')
    keep = {k: u[k] for k in ('block', 'block_kind', 'block_number', 'f', 'language') if k in u}
    model = lambda m: {k: v for k, v in m.items() if k != 'export_ts'}
    if kind == 'network':
        r = dict(keep, kind='network', nw=u['nw'], title=u.get('title_after') or u['title'],
                 comment_before=u.get('comment_after', u.get('comment_before') or ''),
                 before=dict(u['after'], export_ts=ts), after=model(u['before']))
        r.update({k: u.get(old) or '' for k, old in (('title_after', 'title'), ('comment_after', 'comment_before')) if k in u})
    elif kind == 'new_network':
        r = dict(keep, kind='delete_network', nw=u['nw'], title=u['title'], comment_before=u.get('comment') or '',
                 before=dict(u['after'], export_ts=ts), gap=None)        # a new network has a title: the check uses it
    elif kind == 'delete_network':
        if not u['title']:
            raise state.StateError('%s deleted an untitled network — a new network needs a title (the check finds it by '
                                   'its title): propose it as a new network by hand' % u['id'], 400)
        g = u.get('gap') or {}
        r = dict(keep, kind='new_network', nw=u['nw'], after_nw=u['nw'] - 1, title=u['title'],
                 after_title=(g.get('prev') or '') if g.get('between') == 1 else '', comment=u.get('comment_before') or '',
                 after=model(u['before']), before={'export_ts': ts})
    elif kind == 'interface':
        iface = {k: [dict(m) for m in v] for k, v in u['before']['interface'].items()}
        iface.setdefault(u['section'], []).extend(dict(m) for m in u['members'])
        r = dict(keep, kind='delete_member', nw=None, title='', section=u['section'],
                 members=[dict(m) for m in u['members']], before={'interface': iface, 'export_ts': ts})
    elif kind == 'delete_member':
        gone = {m['name'] for m in u['members']}
        iface = {k: [m for m in v if not (k == u['section'] and m['name'] in gone)] for k, v in u['before']['interface'].items()}
        r = dict(keep, kind='interface', nw=None, title='', section=u['section'], before={'interface': iface, 'export_ts': ts},
                 members=[{k: m[k] for k in ('name', 'type', 'comment', 'initial') if m.get(k)} for m in u['members']])
    elif kind == 'texts':
        rows = []
        for x in u['texts']:
            y = {'nw': x['nw'], 'title': x.get('title_after', x['title']),
                 'comment_before': x.get('comment_after', x['comment_before'])}
            y.update({k: x.get(old) or '' for k, old in (('title_after', 'title'), ('comment_after', 'comment_before'))
                      if k in x})
            rows.append(y)
        r = dict(keep, kind='texts', nw=None, title='', texts=rows, before={'export_ts': ts})
    elif kind == 'tags':                              # a deleted tag cannot come back, renames need a fresh export as "before"
        raise state.StateError('%s: a tags edit has no Revert — propose the old names / comments as a new tags edit from a '
                               'fresh export (a deleted tag is created by hand in TIA)' % u['id'], 400)
    else:
        raise state.StateError('%s: an HMI screen edit has no Revert — propose the old screen as a new HMI edit' % u['id'], 400)
    rows = r.get('texts') or [r]
    if any(k in x and not x[k] for x in rows for k in ('title_after', 'comment_after')):
        r['note_cleared'] = True                      # the Upload writes no empty title / comment
    return r


def _pending(s, key, ids):
    """Edits that already revert / adopt one of ids and are not written yet -> ['U012 (Proposal)']."""
    return ['%s (%s)' % (x['id'], x['state']) for x in s['edits'] if x.get(key) in ids
            and state.rank(x['state']) < state.STATES.index('Signed')]


def _follow_up(data, project, s, origin, made, by, key, link):
    """Store the new edits made (revert / adopt) linked both ways: the new one has key = the original's id, the original
    lists it under link and gets a history entry (same state) naming it."""
    n, when = int(state.new_id(data)[1:]), state.now()
    for i, (x, r) in enumerate(zip(origin, made)):
        r.update(id='U%03d' % (n + i), project=project, author=by, time=when, state='Proposal', checks=[], **{key: x['id']},
                 history=[{'state': 'Proposal', 'time': when, 'by': by, 'reason': '%s %s' % (key.replace('_', ' '), x['id'])}])
        x.setdefault(link, []).append(r['id'])
        x.setdefault('history', []).append({'state': x['state'], 'time': when, 'by': by, 'edit': r['id'],
                                            'reason': '%s proposed: %s' % (link[:-1], r['id'])})
        s['edits'].append(r)
    state.save(data, project, s)


def api_edit_revert(data, uid, body):
    """POST /api/edits/<id>/revert {by?, round?, note?} (P8 a): a new Proposal per edit that writes back its "before" —
    a group member reverts the whole group as a new group in reverse order. It goes the normal way (Proposal, editable →
    Approved by a person → Upload → Signed → Checked → Uploaded); when it is Uploaded the original becomes Reverted."""
    body = body if isinstance(body, dict) else {}
    by = str(body.get('by') or 'editor')[:80]
    with state.LOCK:
        project, s, u = state.find(data, uid)
        gid = (u.get('group') or {}).get('id')
        members = sorted((x for x in s['edits'] if gid and (x.get('group') or {}).get('id') == gid),
                         key=lambda x: x['group']['order']) or [u]
        bad = ['%s (%s)' % (x['id'], x['state']) for x in members if x['state'] not in REVERTIBLE]
        if bad:
            raise state.StateError('Revert only of an edit in Uploaded, Tested or Tested NOK%s — not %s' % (
                ' (the whole group %s)' % gid if gid else '', ', '.join(bad)))
        busy = _pending(s, 'revert_of', {x['id'] for x in members})
        if busy:
            raise state.StateError('already being reverted by %s — continue with it, or delete it first' % ', '.join(busy))
        origin = list(reversed(members))
        made = [_reverse(x) for x in origin]
        for x, r in zip(origin, made):
            r.update(round=str(body.get('round') or x.get('round') or '—'), note=(
                'Revert of %s (%s, uploaded %s)%s%s' % (x['id'], procedure.header(x), (x.get('uploaded') or {}).get('version') or '?',
                ' — an empty title / comment is not written by the Upload: clear it by hand' if r.pop('note_cleared', None) else '',
                ' · ' + str(body['note']) if body.get('note') else '')))
        _follow_up(data, project, s, origin, made, by, 'revert_of', 'reverts')
        if len(made) > 1:
            g = members[0]['group']
            api_group_create(data, dict({'edit_ids': [r['id'] for r in made], 'name': ('revert of %s %s' % (
                gid, g.get('name') or '')).strip()[:200]}, **{k: g[k] for k in ('card', 'card_title') if g.get(k)}))
    return {'project': project, 'edits': [state.find(data, r['id'])[2] for r in made]}


def api_edit_adopt(root, data, uid, body):
    """POST /api/edits/<id>/adopt {export_ts?, by?, round?, note?} (P8 b): the edit's network in the export (newest or
    given) differs from its "after" (a change by hand in TIA) -> a new network Proposal: before = the edit's "after",
    after = the network in TIA (editable). Unchanged after the approval nothing is written: Check with a fresh export moves it
    Approved → Signed (reason "already in TIA (adopted)") → Checked; changed, it is uploaded as usual, its Upload checking
    TIA against the network adopted (adopt_tia), not against "before"."""
    body = body if isinstance(body, dict) else {}
    by = str(body.get('by') or 'editor')[:80]
    project, s, u = state.find(data, uid)
    if u['state'] not in ADOPTABLE or u.get('kind', 'network') not in ('network', 'new_network'):
        raise state.StateError('Adopt from TIA only for a network edit (or a new network) written to TIA (Signed … Tested '
                               'NOK), not %s %s' % (u.get('kind', 'network'), u['state']))
    t, b = _load(root, project, u['block'], str(body['export_ts']) if body.get('export_ts') else None)
    n = _find_network(b['networks'], u)[0]
    language = 'FBD' if fbd.is_fbd(u['after']) else 'LAD'
    if n is None or n['language'] != language or 'elements' not in n:
        raise state.StateError('the network of %s is not a readable %s network in the export %s' % (uid, language, t))
    if (fbd.content_match(u['after'], n) if language == 'FBD' else diff.content_match(u['after'], n, ordered=True))[0]:
        raise state.StateError('NW %d in the export %s is the "after" of %s — nothing to adopt (take a fresh snapshot after '
                               'the change in TIA)' % (n['nw'], t, uid))
    net = api_network(root, project, u['block'], n['nw'], t)
    tia = _after_model(dict(_model(net), language=language), language)
    r = {k: u[k] for k in ('block', 'block_kind', 'block_number') if k in u}
    r.update(kind='network', nw=n['nw'], title=n['title'], comment_before=n['comment'] or '', language=net['language'],
             f=bool(u.get('f') or net['f']), before=dict(u['after'], export_ts=t), after=tia,
             adopt_tia=json.loads(json.dumps(tia)), round=str(body.get('round') or u.get('round') or '—'),
             note='Adopted from TIA for %s (%s): NW %d of the export %s%s' % (
                 uid, procedure.header(u), n['nw'], t, ' · ' + str(body['note']) if body.get('note') else ''))
    with state.LOCK:
        project, s, u = state.find(data, uid)
        busy = _pending(s, 'adopt_of', {uid})
        if busy:
            raise state.StateError('already adopted by %s — continue with it, or delete it first' % ', '.join(busy))
        _follow_up(data, project, s, [u], [r], by, 'adopt_of', 'adopts')
    return state.find(data, r['id'])[2]


def _adopted_unchanged(u):
    """P8 b: an adopt edit whose "after" is still the network TIA had when it was adopted (no title / comment change)."""
    if not u.get('adopt_tia') or 'title_after' in u or 'comment_after' in u:
        return False
    try:
        return _matcher(u['after'], ordered=True)(_without_call_names(u['after']), _without_call_names(u['adopt_tia']))[0]
    except Exception:
        return False


def _adopt_fresh(u, ts):
    """An unchanged adopt edit's matching check moves it Approved → Signed only with an export taken after the approval."""
    approved = next((h['time'] for h in reversed(u.get('history') or []) if h['state'] == 'Approved'), None)
    return bool(_adopted_unchanged(u) and approved and TS.match(str(ts or '')) and _ts_time(ts) > approved)


def _adopt_signed_by_check(u, target):
    """PLCRuleSet §2: nothing is written for an adopt edit unchanged, so its Signed is only the export check's (evidence: a
    fresh export after the approval, reason in the history) — never a state set through the API / MCP set_state."""
    if target == 'Signed' and u['state'] != 'Signed' and _adopted_unchanged(u):
        raise state.StateError('%s is %s — Signed only by the check of a fresh export taken after the approval (Check in '
                               'TIA / run_check), not set by hand' % (u['id'], ADOPT_NOTE.split(' — ')[0]))


def _as_written(u):
    """The edit as the Upload sees it: an adopt edit changed after the approval is written over the network TIA had when
    it was adopted (its "before" is the original edit's "after", which TIA no longer has)."""
    return dict(u, before=dict(u['adopt_tia'], export_ts=u['before'].get('export_ts'))) if u.get('adopt_tia') else u


def _follow_reverts(s, moved, by):
    """P8 a: a revert edit that went Uploaded marks its original Reverted; one that steps back below Uploaded undoes it."""
    for r in moved:
        o = r.get('revert_of') and next((x for x in s['edits'] if x['id'] == r['revert_of']), None)
        if not o:
            continue
        if r['state'] == 'Uploaded' and r.get('uploaded'):
            state.mark_reverted(o, r, by)
        elif state.rank(r['state']) < state.STATES.index('Uploaded'):
            state.unmark_reverted(o, r, by)


# ---------- HTTP routes ----------

def _portal(h):
    """The attached TIA Portal instance of the status bar, if any."""
    return h.tia_status.get('portalId') if h.tia_status.get('tia') == 'attached' else None


def _demo_guard(h, uid):
    """Upload / Check of a real project through fake servers is refused."""
    if h.demo and not _inside(h.root_of(uid), h.root):
        raise state.StateError(DEMO_REFUSED)


def _index_html(h):
    with open(os.path.join(WEB, 'index.html'), 'rb') as f:
        return f.read(), 200, 'text/html'


def _add_project(h):
    b = h._body() if isinstance(h._body(), dict) else {}
    if b.get('source') == 'exports':
        path = str(b.get('path') or '').strip().strip('"')
        if h.demo and path and not b.get('force') and not _inside(path, h.root):
            raise state.StateError(DEMO_REFUSED)
        return api_project_add_exports(h.data, b), 201
    if b.get('source') in ('tia', 'ap21'):
        return {'job': api_snapshot(h, None, b, b['source'])}, 202
    raise state.StateError('source must be exports | tia | ap21', 400)


def _compile_opt(h):
    """D12: an Upload body {compile: false} leaves compiling to Rebuild all."""
    b = h._body()
    return not (isinstance(b, dict) and b.get('compile') is False)


def _group_upload(h, gid):
    _demo_guard(h, _group_members(h.data, gid)[2][0]['id'])
    return api_group_upload(h.root_of, h.data, gid, h.mcp, h.mcp_timeout, _portal(h), _compile_opt(h))


def _changelog(h, name):
    r = api_changelog(h.root_for(name), h.data, name, h.jobs, *(h.q.get(k) for k in ('since', 'until', 'state', 'block')))
    return (changelog_markdown(name, r['items']), 200, 'text/markdown') if h.q.get('format') == 'md' else r


def _tia_status(h):
    """GET = the cached status; POST {portalId?} checks TIA again (it starts the Writer)."""
    b = h._body() if h.command == 'POST' else None
    st = refresh_status(h, b.get('portalId') if isinstance(b, dict) else None) if h.command == 'POST' else dict(h.tia_status)
    return dict(st, demo=h.demo, **ai_status(h))


def _project(h):
    """(export root, project) of the routes with ?project="""
    return h.root_for(h.q.get('project')), h.q.get('project', '')


def _ai_client_gone(h, cid):
    h.ai_clients.pop(cid, None)
    return ai_status(h)


E, G, P = r'/api/edits/([\w-]+)', r'/api/groups/([\w-]+)', r'/api/projects/([^/]+)'
# (methods, path, handler(h, *path groups) -> body | (body, status[, content type]))
ROUTES = [
    ('GET', r'/(?:index\.html)?', _index_html),
    ('GET', r'/api/exports', lambda h: api_exports(h.root, h.data)),
    ('GET', r'/api/blocks', lambda h: api_blocks(*_project(h), h.q.get('ts'))),
    ('GET', r'/api/block', lambda h: api_block(*_project(h), h.q.get('block', ''), h.q.get('ts'))),
    ('GET', r'/api/network', lambda h: api_network(*_project(h), h.q.get('block', ''), int(h.q.get('nw', '1')), h.q.get('ts'),
                                                   int(h.q.get('width', '0')))),
    ('GET', r'/api/catalog', lambda h: api_catalog(*_project(h))),
    ('GET', r'/api/hmi/screens', lambda h: hmi.api_screens(*_project(h), h.q.get('export_ts'), h.q.get('hmi'))),
    ('GET', r'/api/hmi/presets', lambda h: hmi.list_presets()),
    ('POST', r'/api/hmi/preset', lambda h: api_hmi_preset(h.root_for(h.body_project()), h._body())),
    ('GET', r'/api/hmi/screen', lambda h: hmi.api_screen(*_project(h), h.q.get('screen', ''), h.q.get('export_ts'),
                                                         h.q.get('hmi'))),
    ('POST', r'/api/layout', lambda h: api_layout(h.root_for(h.body_project()), h._body())),
    ('GET', r'/api/state', lambda h: api_state(h.data, h.q.get('project'))),
    ('PUT', r'/api/state/tia', lambda h: api_state_tia(_project(h)[0], h.data, _project(h)[1], h._body())),
    ('POST', r'/api/state/tia/fixed', lambda h: api_state_tia_fixed(h.data, _project(h)[1], h._body())),
    ('POST', r'/api/edits', lambda h: (api_edit_create(h.root_for(h.body_project()), h.data, h._body()), 201)),
    ('GET', E, lambda h, uid: api_edit_detail(h.data, uid, int(h.q.get('width', '0')), h.root_of(uid))),
    ('DELETE', E, lambda h, uid: api_edit_delete(h.data, uid, h.q.get('by'), h.q.get('force') in ('1', 'true'))),
    ('POST', E + '/state', lambda h, uid: api_edit_state(h.data, uid, h._body())),
    ('GET', E + '/procedure', lambda h, uid: api_procedure(h.data, uid, h.root_of(uid))),
    ('POST PUT', E + '/after', lambda h, uid: api_edit_after(h.data, uid, h._body(), h.root_of(uid))),
    ('POST', E + '/check-export', lambda h, uid: api_check_export(h.root_of(uid), h.data, uid, h._body())),
    ('POST', E + '/revert', lambda h, uid: (api_edit_revert(h.data, uid, h._body()), 201)),
    ('POST', E + '/adopt', lambda h, uid: (api_edit_adopt(h.root_of(uid), h.data, uid, h._body()), 201)),
    ('POST', G + '/revert', lambda h, gid: (api_edit_revert(h.data, _group_members(h.data, gid)[2][0]['id'], h._body()), 201)),
    ('POST', E + '/upload', lambda h, uid: _demo_guard(h, uid) or api_upload(
        h.root_of(uid), h.data, uid, h.mcp, h.mcp_timeout, _portal(h), _compile_opt(h))),
    ('POST', E + '/check', lambda h, uid: _demo_guard(h, uid) or api_check(h.root_of(uid), h.data, uid, h.mcp, h.mcp_timeout)),
    ('POST', r'/api/check', lambda h: api_add_check(h.data, h._body())),
    ('POST', r'/api/groups', lambda h: (api_group_create(h.data, h._body()), 201)),
    ('GET', r'/api/groups', lambda h: api_groups(h.data, h.q.get('project'), h.q.get('card'), h.q.get('state'))),
    ('POST', r'/api/cleanup', lambda h: api_cleanup(h.data, h._body())),
    ('GET', G, lambda h, gid: api_group(h.data, gid)),
    ('POST', G, lambda h, gid: api_group_update(h.data, gid, h._body())),
    ('DELETE', G, lambda h, gid: api_group_delete(h.data, gid, h.q.get('edits') in ('1', 'true'), h.q.get('by'),
                                                  h.q.get('force') in ('1', 'true'))),
    ('POST', G + '/state', lambda h, gid: api_group_state(h.data, gid, h._body())),
    ('POST', G + '/task', lambda h, gid: api_group_task(h.data, gid, h._body())),
    ('GET', G + '/procedure', lambda h, gid: api_group_procedure(h.data, gid, h.root_for(_group_members(h.data, gid)[0]))),
    ('POST', G + '/check-export', lambda h, gid: api_group_check(h.root_of, h.data, gid)),
    ('POST', G + '/upload', _group_upload),
    ('GET', r'/api/projects', lambda h: api_projects(h.root, h.data, h.jobs)),
    ('POST', r'/api/projects', _add_project),
    ('DELETE', P, lambda h, name: api_project_delete(h.data, name)),
    ('POST', P + '/snapshot', lambda h, name: ({'job': api_snapshot(h, name, h._body())}, 202)),
    ('GET', P + '/changelog', _changelog),
    ('GET', P + '/snapshots', lambda h, name: api_snapshots(h.root_for(name), name)),
    ('GET', P + '/compare', lambda h, name: api_compare(h.root_for(name), h.data, name, h.q.get('from', ''), h.q.get('to', ''),
                                                        h.q.get('block'))),
    ('GET', r'/api/compare-exports', lambda h: api_compare_exports(
        h.root_for(h.q.get('project')), h.q.get('project'), h.q.get('a', ''), h.q.get('b', ''),
        h.q.get('block'), h.q.get('detail', ''), h.data)),
    ('GET', r'/api/jobs', lambda h: {'jobs': list(h.jobs.values())}),
    ('GET', r'/api/jobs/([\w-]+)', lambda h, jid: h.jobs[jid]),
    ('GET POST', r'/api/tia/status', _tia_status),
    ('GET', r'/api/ai/clients', ai_status),
    ('POST', r'/api/ai/clients', lambda h: api_ai_heartbeat(h, h._body())),
    ('DELETE', r'/api/ai/clients/([\w-]+)', _ai_client_gone),
]


class Handler(BaseHTTPRequestHandler):
    root = ''
    data = ''
    mcp = None                       # {'writer': (command, env) | None, 'reader': …}
    mcp_timeout = 300
    jobs = {}
    tia_status = {}
    ai_clients = {}
    ai_timeout = AI_TIMEOUT
    demo = False                     # fake Writer/Reader: only projects under the default export root

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200, content_type='application/json'):
        b = obj if isinstance(obj, bytes) else (obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', content_type + '; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        if self._b is None:                           # read once (the route may look at the project first)
            n = int(self.headers.get('Content-Length') or 0)
            if not 0 <= n <= 5_000_000:
                raise ValueError('Content-Length must be 0…5000000')
            self._b = [json.loads(self.rfile.read(n).decode('utf-8') or 'null')]
        return self._b[0]

    def body_project(self):
        b = self._body()
        return b.get('project') if isinstance(b, dict) else ''

    def root_for(self, project):
        """Export root of the project (registry or --export-root)."""
        return project_root(self.root, self.data, str(project or ''))

    def root_of(self, uid):
        return self.root_for(state.find(self.data, uid)[0])

    def _handle(self, method):
        u = urlparse(self.path)
        self.q, self._b = {k: v[0] for k, v in parse_qs(u.query).items()}, None
        origin = self.headers.get('Origin')
        if method != 'GET' and origin and urlparse(origin).hostname not in ('localhost', '127.0.0.1'):
            self._json({'error': 'cross-origin request refused'}, 403)   # another web page must not drive TIA
            return
        if self.headers.get('Host') not in ('localhost:%d' % self.server.server_port, '127.0.0.1:%d' % self.server.server_port):
            self._json({'error': 'host refused — open the editor at http://localhost:%d/' % self.server.server_port}, 403)
            return                                    # DNS rebinding: a foreign name pointing at 127.0.0.1
        try:
            r = {'error': 'not found'}, 404
            for methods, path, fn in ROUTES:
                m = re.fullmatch(path, u.path)
                if m and method in methods.split():
                    r = fn(self, *map(unquote, m.groups()))
                    break
            self._json(*(r if isinstance(r, tuple) else (r,)))
        except state.StateError as e:
            self._json({'error': str(e)}, e.code)
        except KeyError as e:
            self._json({'error': str(e).strip("'")}, 404)
        except (ValueError, TypeError, s7dcl.SourceParseError) as e:
            self._json({'error': str(e)}, 400)
        except OSError as e:
            self._json({'error': str(e)}, 500)

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')

    def do_PUT(self):
        self._handle('PUT')

    def do_DELETE(self):
        self._handle('DELETE')


def create_server(port, root, data, host='127.0.0.1', mcp=None, mcp_timeout=300, autoconnect=False, ai_timeout=AI_TIMEOUT,
                  demo=False):
    """autoconnect: check the TIA status once in the background at start (and the home page checks it when opened).
    demo: fake Writer/Reader — projects outside the default export root are refused (add, Upload, Check)."""
    h = type('H', (Handler,), {'root': root, 'data': data, 'mcp': mcp, 'mcp_timeout': mcp_timeout, 'jobs': {},
                               'ai_clients': {}, 'ai_timeout': ai_timeout, 'demo': demo,
                               'tia_status': {'tia': 'unknown', 'checked': False, 'autoconnect': autoconnect}})
    sync_registry(root, data)
    srv = ThreadingHTTPServer((host, port), h)
    if autoconnect:
        threading.Thread(target=refresh_status, args=(h,), daemon=True).start()
    return srv


def mcp_config(mcp_json, writer_cmd=None, reader_cmd=None):
    """Writer / Reader commands: from .mcp.json (first key found of WRITER_KEYS / READER_KEYS), overridden by --writer-cmd / --reader-cmd."""
    def first(keys):
        return next((c for k in keys if (c := mcp_client.from_mcp_json(mcp_json, k))), None)
    return {'writer': (mcp_client.command_from_text(writer_cmd), None) if writer_cmd else first(WRITER_KEYS),
            'reader': (mcp_client.command_from_text(reader_cmd), None) if reader_cmd else first(READER_KEYS)}


# .mcp.json server keys, newest name first (the tools are being renamed TIAC_* -> BTIA_*; both keep working)
WRITER_KEYS = ('BTIA_Writer', 'TIAC_Writer')
READER_KEYS = ('BTIA_Reader', 'tia-portal')


def main():
    ap = argparse.ArgumentParser(description='TIAC_Editor server')
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--export-root', required=True)
    ap.add_argument('--data', required=True, help='folder with the change data: <data>\\<project>\\state.json')
    ap.add_argument('--mcp-json', default=r'.mcp.json',
                    help='where to take the TIAC_Writer and tia-portal (Reader) commands from; the file is only read')
    ap.add_argument('--writer-cmd', help='Writer command instead of .mcp.json (e.g. "python tests\\fake_mcp.py writer")')
    ap.add_argument('--reader-cmd', help='Reader command instead of .mcp.json')
    ap.add_argument('--mcp-timeout', type=int, default=300, help='timeout of one tool call (s)')
    ap.add_argument('--no-autoconnect', action='store_true',
                    help='do not check TIA Portal at start and when the home page opens (only the Refresh button does)')
    ap.add_argument('--ai-timeout', type=float, default=AI_TIMEOUT,
                    help='forget an AI client (mcp_server.py) after this many seconds without a heartbeat')
    ap.add_argument('--tested-retention-days', type=float, default=0,
                    help='delete Tested edits this many days after Tested, at start and every hour (default 0 = off)')
    ap.add_argument('--demo', action='store_true',
                    help='demo instance (also implied by a fake Writer/Reader): a banner on every page, real projects refused')
    a = ap.parse_args()
    mcp = mcp_config(a.mcp_json, a.writer_cmd, a.reader_cmd)
    demo = a.demo or is_fake(mcp)
    srv = create_server(a.port, a.export_root, a.data, mcp=mcp, mcp_timeout=a.mcp_timeout,
                        autoconnect=not a.no_autoconnect, ai_timeout=a.ai_timeout, demo=demo)
    if a.tested_retention_days > 0:
        threading.Thread(target=_retention_loop, args=(a.data, a.tested_retention_days), daemon=True).start()
    print('BetterTIA Editor at http://localhost:%d  (export root %s, data %s%s)' % (a.port, a.export_root, a.data,
                                                                              ', DEMO — fake TIA' if demo else ''), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    sys.exit(main())

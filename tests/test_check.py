"""M4: check "export after the write = proposal" — content comparison, finding the network by title, CLI, Signed."""
import contextlib
import http.client
import io
import json
import os
import re
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from tests.common import SAMPLES, PROJECT, TS0, TS1
import check
import model
import diff
import fbd
import mcp_server
import server
import state

EXTRA = os.path.join('PLC_1', 'Blocks', 'Conveyor')


def _read(ts, suffix):
    with open(os.path.join(SAMPLES, PROJECT, ts, EXTRA, 'FB_Conveyor' + suffix), encoding='utf-8') as f:
        return f.read()


class TestContentMatch(unittest.TestCase):
    def nw(self, n, ts=TS0):
        _, b = server._load(SAMPLES, PROJECT, 'FB_Conveyor', ts)
        return b['networks'][n - 1]

    def test_ids_and_node_names_do_not_matter(self):
        a = self.nw(2)
        b = json.loads(re.sub(r'"p(\d+)"', r'"q\1"', json.dumps(a)).replace('wire#w1', 'wire#w7').replace('"w1"', '"w7"'))
        self.assertEqual(diff.content_match(a, b), (True, []))

    def test_topology(self):
        a = self.nw(1)
        b = json.loads(json.dumps(a))
        b['rungs'][0]['path'] = ['p1', 'wire#w1', 'p3', 'p4']               # p2 parallel to p1 instead of in series
        b['rungs'].append({'from': 'powerrail', 'path': ['p2'], 'to': 'w1'})
        match, r = diff.content_match(a, b)
        self.assertFalse(match)
        self.assertIn('the wiring differs', r[0])

    def test_box_pins(self):
        a = self.nw(4)
        b = json.loads(json.dumps(a))
        b['elements'][1]['inputs'][1]['operand'] = '#Other'
        match, r = diff.content_match(a, b)
        self.assertEqual(r, ['different pins FB_Belt "DB_Belt1": Direction #Direction → #Other'])

    def test_branch_without_element_in_main_path(self):
        m = model.delete({'elements': self.nw(2)['elements'], 'rungs': self.nw(2)['rungs']}, 'p1')
        ch = model.validate(m)
        self.assertEqual([c['id'] for c in ch], ['p5', 'p6'])                # both bypassed branches
        self.assertTrue(all('Branch without an element in the main path' in c['error'] for c in ch))

    def test_rung_order(self):
        """D24: the order of the rungs counts only in the ordered comparison (the export check)."""
        a = self.nw(7)
        b = json.loads(json.dumps(a))
        b['rungs'] = b['rungs'][3:] + b['rungs'][:3]                       # the last rung drawn (and run) first
        self.assertEqual(diff.content_match(a, b), (True, []))
        match, r = diff.content_match(a, b, ordered=True)
        self.assertFalse(match)
        self.assertIn('the order of the rungs / branches differs', r[0])
        self.assertEqual(diff.content_match(a, json.loads(json.dumps(a)), ordered=True), (True, []))
        c = json.loads(json.dumps(self.nw(2)))
        c['rungs'][1:] = c['rungs'][:0:-1]                                  # OR branches swapped
        self.assertFalse(diff.content_match(self.nw(2), c, ordered=True)[0])

    def test_member_quotes(self):
        """P10: `."T"` and `.T` are the same member; a name that needs its quotes keeps them."""
        a, b = self.nw(1), json.loads(json.dumps(self.nw(1)))
        a['elements'][0]['operand'], b['elements'][0]['operand'] = '"DB_Seq".Step3."T"', '"DB_Seq".Step3.T'
        self.assertEqual(diff.content_match(a, b, ordered=True), (True, []))
        b['elements'][0]['operand'] = '"DB_Seq".Step3.U'
        self.assertFalse(diff.content_match(a, b)[0])
        self.assertEqual(diff.operand(' #"Step"."1Abs".x '), '#Step."1Abs".x')
        _, f = server._load(SAMPLES, PROJECT, 'FB_Safety', TS0)
        f = f['networks'][0]
        g = json.loads(json.dumps(f))
        v = next(v for p in g['elements'] for v in p['inputs'] if v['operand'].startswith('#'))
        v['operand'] = '#"%s"' % v['operand'][1:]
        self.assertEqual(fbd.content_match(f, g), (True, []))


class TestExportCheck(unittest.TestCase):
    """Export root in temp: at first only the original export, "new exports" are added during the test."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.data = tempfile.mkdtemp()
        shutil.copytree(os.path.join(SAMPLES, PROJECT, TS0), os.path.join(self.root, PROJECT, TS0))
        self.srv = server.create_server(0, self.root, self.data)
        self.url = 'http://127.0.0.1:%d' % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.data, ignore_errors=True)

    def req(self, method, fpath, body=None):
        c = http.client.HTTPConnection('127.0.0.1', self.srv.server_address[1], timeout=20)
        c.request(method, fpath, body=json.dumps(body).encode() if body is not None else None,
                  headers={'Content-Type': 'application/json'})
        r = c.getresponse()
        t = json.loads(r.read())
        c.close()
        return r.status, t

    def export(self, ts, s7dcl, s7res):
        d = os.path.join(self.root, PROJECT, ts, EXTRA)
        os.makedirs(d)
        for suffix, text in (('.s7dcl', s7dcl), ('.s7res', s7res)):
            with open(os.path.join(d, 'FB_Conveyor' + suffix), 'w', encoding='utf-8') as f:
                f.write(text)

    def cli(self, *arg):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = check.main(['--server', self.url] + list(arg))
        return code, out.getvalue()

    def test_scenario(self):
        _, net = self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=1' % PROJECT)
        _, r = self.req('POST', '/api/layout', {'project': PROJECT, 'after': {'elements': net['elements'], 'rungs': net['rungs']},
                                                   'ops': [{'type': 'insert', 'place': {'r': 0, 'k': 3}, 'element': 'NO'},
                                                           {'type': 'change', 'id': 'n1', 'values': {'operand': '"Fuse_OK"'}}]})
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'Round 1', 'block': 'FB_Conveyor', 'nw': 1,
                                                 'after': r['after']})
        uid = u['id']
        self.req('POST', '/api/edits/%s/state' % uid, {'state': 'Approved'})
        self.req('POST', '/api/edits/%s/state' % uid, {'state': 'Signed'})          # written by hand (Signed is free)
        # 1) the same export as before the edit -> mismatch, contact missing
        code, txt = self.cli('--edit', uid)
        self.assertEqual(code, 1)
        self.assertIn('missing in export: contact "Fuse_OK"', txt)
        self.assertIn('the same as before the change', txt)
        # 2) export with a different operand -> mismatch with a note
        s7dcl, s7res = _read(TS1, '.s7dcl'), _read(TS1, '.s7res')
        self.export('20261012-150000', s7dcl.replace('"Fuse_OK"', '"Fuse_XX"'), s7res)
        code, txt = self.cli('--edit', uid)
        self.assertEqual(code, 1)
        self.assertIn('different operand: proposal contact "Fuse_OK", export contact "Fuse_XX"', txt)
        self.assertEqual(self.req('POST', '/api/edits/%s/state' % uid, {'state': 'Checked'})[0], 409)
        # 3) export with the write, but the network moved (new network before NW1, calls FC) -> match + note
        new_value = ('    {\n        S7_Language := "LAD";\n        S7_NetworkTitle := "MLC_0"\n    }\n    NETWORK\n'
                '        RUNG wire#powerrail\n            Contact( #Start )\n            "FC_Branches"(  )\n'
                '        END_RUNG\n    END_NETWORK\n')
        i = s7dcl.index('    {\n        S7_Language := "LAD";\n        S7_NetworkTitle := "MLC_1"')
        self.export('20261012-160000', s7dcl[:i] + new_value + s7dcl[i:],
                    s7res.replace('MultiLingualTexts:\n', 'MultiLingualTexts:\n  - id: MLC_0\n    en-US: New network\n', 1))
        s, k = self.req('POST', '/api/edits/%s/check-export' % uid, {})
        self.assertEqual((s, k['match'], k['export_ts'], k['nw_export']), (200, True, '20261012-160000', 2))
        self.assertIn('the network moved: NW 1 → NW 2', k['note'])
        _, n1 = self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=1' % PROJECT)
        self.assertEqual((n1['elements'][1]['call'], n1['elements'][1]['name']), ('fc', 'FC_Branches'))   # FC from an older export
        # 4) given export with the write (sample TS1) -> match, exit 0
        self.export(TS1, s7dcl, s7res)
        code, txt = self.cli('--edit', uid, '--export-ts', TS1)
        self.assertEqual(code, 0, txt)
        self.assertTrue(txt.startswith('MATCH'))
        # the first match (3) moved Signed -> Checked by itself; a later mismatch locks the way forward, not the state
        s, u = self.req('GET', '/api/edits/%s' % uid)
        u = u['edit']
        self.assertEqual((s, u['state'], u['history'][-1]['by']), (200, 'Checked', 'export check'))
        self.assertEqual([k['match'] for k in u['checks']], [False, False, True, True])
        # errors: nonexistent export / edit -> exit 2
        self.assertEqual(self.cli('--edit', uid, '--export-ts', '20991231-000000')[0], 2)
        self.assertEqual(self.cli('--edit', 'U999')[0], 2)

    def test_rung_order_not_written(self):
        """D24: an edit that only moves a rung, the export still has the old order (the Upload writes no reorder) -> MISMATCH."""
        _, net = self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=7' % PROJECT)
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'block': 'FB_Conveyor', 'nw': 7, 'after': {
            'elements': net['elements'], 'rungs': net['rungs'][3:] + net['rungs'][:3]}})
        for st in ('Approved', 'Signed'):
            self.req('POST', '/api/edits/%s/state' % u['id'], {'state': st})
        s, k = self.req('POST', '/api/edits/%s/check-export' % u['id'], {})
        self.assertEqual((s, k['match'], k['edit']['state']), (200, False, 'Signed'))
        self.assertIn('the order of the rungs / branches differs', k['note'])

    def test_group_check_parses_and_saves_once(self):
        """D25: a group check (MCP run_check group) parses each block export once and records every check with one save."""
        ids = [self.req('POST', '/api/edits', {'project': PROJECT, 'block': 'FB_Conveyor', 'nw': n, 'after': {
            'elements': net['elements'], 'rungs': net['rungs']}})[1]['id']
            for n in (1, 2, 3, 7) for net in [self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=%d' % (PROJECT, n))[1]]]
        gid = server.api_group_create(self.data, {'edit_ids': ids, 'name': 'four'})['id']
        for st in ('Approved', 'Signed'):
            self.req('POST', '/api/groups/%s/state' % gid, {'state': st})
        with mock.patch('server._load', wraps=server._load) as load, mock.patch('state.save', wraps=state.save) as save:
            r = json.loads(mcp_server.call_tool(mcp_server.Editor(self.url), 'run_check', {'group': gid})['content'][0]['text'])
        self.assertEqual((r['match'], len(r['results'])), (True, 4))
        self.assertEqual((load.call_count, save.call_count), (1, 1))
        _, g = self.req('GET', '/api/groups/%s' % gid)
        self.assertEqual({m['state'] for m in g['members']}, {'Checked'})
        self.assertTrue(mcp_server.call_tool(mcp_server.Editor(self.url), 'run_check', {})['isError'])

    def test_group_check_keeps_checks_before_a_failure(self):
        """D25: a member that fails (here: its check raises) does not lose the checks of the members before it."""
        ids = [self.req('POST', '/api/edits', {'project': PROJECT, 'block': 'FB_Conveyor', 'nw': n, 'after': {
            'elements': net['elements'], 'rungs': net['rungs']}})[1]['id']
            for n in (1, 2) for net in [self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=%d' % (PROJECT, n))[1]]]
        gid = server.api_group_create(self.data, {'edit_ids': ids, 'name': 'two'})['id']
        real = server.api_check_export

        def second_fails(root, data, uid, body, batch=None):
            if uid == ids[1]:
                raise state.StateError('no export of the block')
            return real(root, data, uid, body, batch)
        with mock.patch('server.api_check_export', side_effect=second_fails), self.assertRaises(state.StateError):
            server.api_group_check(lambda uid: self.root, self.data, gid)
        self.assertEqual([len(state.find(self.data, x)[2].get('checks', [])) for x in ids], [1, 0])


if __name__ == '__main__':
    unittest.main()

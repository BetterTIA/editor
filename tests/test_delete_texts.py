"""Round 17: deleting a network / interface members (D26, P12), the texts of many networks (P13), D28 and D21 — API,
TIA steps, Upload through SimaticML (fake Writer) and the export check."""
import copy
import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest

from tests.common import ROOT, SAMPLES, PROJECT, TS0
import mcp_server
import server
import simaticml

FAKE = os.path.join(ROOT, 'tests', 'fake_mcp.py')
TS3 = '20261012-160000'


class TestDeleteAndTexts(unittest.TestCase):
    def setUp(self):
        self.root, self.data, self.tia = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        shutil.copytree(os.path.join(SAMPLES, PROJECT, TS0), os.path.join(self.root, PROJECT, TS0))
        py = sys.executable
        mcp = {'writer': ([py, FAKE, 'writer', '--state', self.tia], None),
               'reader': ([py, FAKE, 'reader', '--state', self.tia, '--export-root', self.root, '--project', PROJECT], None)}
        self.srv = server.create_server(0, self.root, self.data, mcp=mcp, mcp_timeout=30)
        self.url = 'http://127.0.0.1:%d' % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        for d in (self.root, self.data, self.tia):
            shutil.rmtree(d, ignore_errors=True)

    def req(self, method, fpath, body=None):
        c = http.client.HTTPConnection('127.0.0.1', self.srv.server_address[1], timeout=60)
        c.request(method, fpath, body=json.dumps(body).encode() if body is not None else None,
                  headers={'Content-Type': 'application/json'})
        r = c.getresponse()
        t = json.loads(r.read())
        c.close()
        return r.status, t

    def propose(self, kind, **kw):
        return self.req('POST', '/api/edits', dict({'project': PROJECT, 'round': 'K17', 'kind': kind, 'block': 'FB_Conveyor'}, **kw))

    def tia_xml(self):
        with open(os.path.join(self.tia, 'Conveyor', 'FB_Conveyor.xml'), encoding='utf-8-sig') as f:
            return f.read()

    def export(self, nets=(), members=()):
        """A newer export TS3 of FB_Conveyor without the networks (titles in .s7res, MLC ids) and the members."""
        src = os.path.join(self.root, PROJECT, TS0, 'PLC_1', 'Blocks', 'Conveyor')
        dst = os.path.join(self.root, PROJECT, TS3, 'PLC_1', 'Blocks', 'Conveyor')
        os.makedirs(dst)
        shutil.copy(os.path.join(src, 'FB_Conveyor.s7res'), dst)
        with open(os.path.join(src, 'FB_Conveyor.s7dcl'), encoding='utf-8') as f:
            t = f.read()
        for mlc in nets:
            t = re.sub(r'    \{\n        S7_Language := "LAD";\n        S7_NetworkTitle := "%s"\n    \}\n    NETWORK\n.*?END_NETWORK\n' % mlc,
                       '', t, count=1, flags=re.S)
        if None in nets:                                       # the last network (untitled)
            t = t.replace('    { S7_Language := "LAD" }\n    NETWORK\n        RUNG wire#powerrail\n        END_RUNG\n    END_NETWORK\n', '')
        for m in members:
            t = re.sub(r'\n        %s : \w+;' % m, '', t, count=1)
        with open(os.path.join(dst, 'FB_Conveyor.s7dcl'), 'w', encoding='utf-8', newline='\n') as f:
            f.write(t)

    def test_delete_network_and_member(self):
        s, r = self.propose('delete_member', names=['Speed'])
        self.assertEqual(s, 400)
        self.assertIn('#Speed in NW 5', r['error'])
        s, d = self.propose('delete_network', nw=5)
        self.assertEqual(s, 201, d)
        self.assertEqual((d['nw'], d['title'], d['gap']['between']), (5, 'Mode and speed comparison', 1))
        _, x = self.req('GET', '/api/edits/' + d['id'])
        self.assertEqual(set(x['diff'].values()), {'deleted'})
        self.assertTrue(any('NW 6 → NW 5' in w for w in x['warnings']), x['warnings'])
        self.assertTrue(x['upload_via'].startswith('SimaticML (deleting a network'), x['upload_via'])
        _, p = self.req('GET', '/api/edits/%s/procedure' % d['id'])
        self.assertTrue(p['header'].endswith('NW 5: Mode and speed comparison (deleted)'), p['header'])
        s, m = self.propose('delete_member', names=['Speed'])          # NW 5 is deleted by a pending edit
        self.assertEqual(s, 201, m)
        self.assertEqual((m['section'], m['members'][0]['type']), ('Input', 'Real'))
        _, x = self.req('GET', '/api/edits/' + m['id'])
        self.assertEqual([y['name'] for y in x['interface']['after']['Input']], ['Start', 'Stop', 'Direction'])
        self.assertTrue([y for y in x['interface']['before']['Input'] if y['name'] == 'Speed'][0]['removed'])
        self.assertTrue(any('the Upload reads the cross-references' in w for w in x['warnings']), x['warnings'])
        for bad in ({'names': []}, {'names': ['Nope']}, {'names': ['Start', 'Motor']}, {'names': ['a b']}):
            self.assertEqual(self.propose('delete_member', **bad)[0], 400, bad)
        self.assertEqual(self.propose('delete_network', nw=9)[0], 404)
        # Upload as one group: the network first, then the member (UPLOAD_ORDER), one import
        self.req('PUT', '/api/state/tia?project=' + PROJECT, {'softwarePath': 'PLC_1', 'plcName': 'PLC_1'})
        s, g = self.req('POST', '/api/groups', {'edit_ids': [m['id'], d['id']], 'name': 'drop speed'})
        self.assertEqual(s, 201, g)
        self.req('POST', '/api/groups/%s/state' % g['id'], {'state': 'Approved'})
        s, r = self.req('POST', '/api/groups/%s/upload' % g['id'], {})
        self.assertTrue(r.get('ok'), r)
        self.assertIn('%s: cross-references checked (Reader): no use of Speed outside FB_Conveyor' % m['id'], str(r))
        x = self.tia_xml()
        self.assertNotIn('Mode and speed comparison', x)
        self.assertNotIn('<Member Name="Speed"', x)
        self.assertEqual(len(simaticml.networks(x)), 7)
        # the export check: a fresh export without NW 5 and #Speed
        self.export(nets=['MLC_5'], members=['Speed'])
        for u in (d, m):
            s, k = self.req('POST', '/api/edits/%s/check-export' % u['id'], {'export_ts': TS3})
            self.assertTrue(k['match'], k)
            s, k = self.req('POST', '/api/edits/%s/check-export' % u['id'], {'export_ts': TS0})
            self.assertFalse(k['match'], k)

    def test_delete_untitled_network_check(self):
        s, d = self.propose('delete_network', nw=8)
        self.assertEqual(s, 201, d)
        self.assertEqual(d['gap'], {'prev': 'Faults and acknowledge', 'next': None, 'between': 1})
        self.export(nets=[None])
        self.assertTrue(self.req('POST', '/api/edits/%s/check-export' % d['id'], {'export_ts': TS3})[1]['match'])
        k = self.req('POST', '/api/edits/%s/check-export' % d['id'], {'export_ts': TS0})[1]
        self.assertFalse(k['match'])
        self.assertIn('1 network(s) between', k['note'])

    def test_texts(self):
        s, u = self.propose('texts', texts=[{'nw': 3, 'title_after': 'Startup delay'},
                                            {'nw': 8, 'title_after': 'Spare', 'comment_after': 'reserved'}])
        self.assertEqual(s, 201, u)
        _, x = self.req('GET', '/api/edits/' + u['id'])
        self.assertEqual([(r['nw'], r['title'], r.get('title_after')) for r in x['texts_table']],
                         [(3, 'Startup', 'Startup delay'), (8, '', 'Spare')])
        _, p = self.req('GET', '/api/edits/%s/procedure' % u['id'])
        self.assertIn('NW 8: change the network comment to “reserved” (the comment line below the title).', p['steps'])
        for bad in ([{'nw': 3, 'title_after': 'Motor latch'}], [{'nw': 9, 'title_after': 'x'}], [{'nw': 3}],
                    [{'nw': 3, 'title_after': 'a'}, {'nw': 3, 'title_after': 'b'}], []):
            self.assertEqual(self.propose('texts', texts=bad)[0], 400, bad)
        s, r = self.req('POST', '/api/edits/%s/after' % u['id'], {'texts': [{'nw': 3, 'title_after': 'Startup timer'}]})
        self.assertEqual((s, r['edit']['texts'][0]['title_after'], len(r['edit']['texts'])), (200, 'Startup timer', 1), r)
        self.req('PUT', '/api/state/tia?project=' + PROJECT, {'softwarePath': 'PLC_1', 'plcName': 'PLC_1'})
        self.req('POST', '/api/edits/%s/state' % u['id'], {'state': 'Approved'})
        s, r = self.req('POST', '/api/edits/%s/upload' % u['id'], {})
        self.assertTrue(r.get('ok'), r)
        nets = simaticml.networks(self.tia_xml())
        self.assertEqual(nets[2]['title'], 'Startup timer')
        self.assertEqual(len(nets), 8)
        k = self.req('POST', '/api/edits/%s/check-export' % u['id'], {'export_ts': TS0})[1]
        self.assertFalse(k['match'])
        self.assertIn('NW 3 title in the export "Startup"', k['note'])
        e = mcp_server.Editor(self.url)
        r = mcp_server.call_tool(e, 'propose_edit', {'project': PROJECT, 'round': 'K17', 'block': 'FB_Conveyor', 'kind': 'texts',
                                                     'texts': [{'nw': 1, 'comment_after': 'ready to run'}]})
        self.assertFalse(r.get('isError'), r)
        r = mcp_server.call_tool(e, 'propose_edit', {'project': PROJECT, 'round': 'K17', 'block': 'FB_Conveyor',
                                                     'kind': 'delete_network', 'nw': 8})
        self.assertFalse(r.get('isError'), r)

    def _network(self, nw):
        return self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=%d' % (PROJECT, nw))[1]

    def test_d28_pid_and_d21_branch(self):
        net = self._network(7)
        after = {'elements': copy.deepcopy(net['elements']), 'rungs': copy.deepcopy(net['rungs'])}
        after['elements'][0]['operand'] = '#Ready'
        box = {'id': 'n9', 'type': 'box', 'call': 'instruction', 'name': 'PID_Temp', 'instance': '"PID_Temp_1"', 'template': None,
               'power': ['EN', 'ENO'], 'inputs': [{'pin': 'Setpoint', 'operand': '#Speed'}], 'outputs': []}
        s, u = self.propose('network', nw=7, after=dict(after, elements=after['elements'] + [box],
                                                         rungs=after['rungs'] + [{'from': 'powerrail', 'path': ['n9'], 'to': None}]))
        self.assertEqual(s, 201, u)
        _, x = self.req('GET', '/api/edits/' + u['id'])
        self.assertIn('PID_Temp', x.get('upload_note') or '', x)
        self.req('PUT', '/api/state/tia?project=' + PROJECT, {'softwarePath': 'PLC_1', 'plcName': 'PLC_1'})
        self.req('POST', '/api/edits/%s/state' % u['id'], {'state': 'Approved'})
        s, r = self.req('POST', '/api/edits/%s/upload' % u['id'], {})
        self.assertEqual(s, 409, r)
        self.assertIn('NOTHING WAS WRITTEN', r['error'])
        self.assertFalse(os.path.exists(os.path.join(self.tia, 'calls.jsonl')))   # not even a Connect
        # D21: a network with a parallel branch, the branch deleted
        for nw in range(1, 9):
            net = self._network(nw)
            br = [r for r in net['rungs'] if r['from'] != 'powerrail' or r.get('to')]
            if br:
                break
        gone = set(br[0]['path'])
        after = {'elements': [p for p in net['elements'] if p['id'] not in gone],
                 'rungs': [r for r in net['rungs'] if r is not br[0] and r['from'] != br[0].get('to')]}
        s, v = self.propose('network', nw=nw, after=after)
        if s != 201:
            self.skipTest('no sample network with a deletable branch: %s' % v)
        _, x = self.req('GET', '/api/edits/' + v['id'])
        self.assertTrue(any(w.startswith('Parallel branch deleted') or 'parallel branch' in w for w in x['warnings']), x['warnings'])



class TestMemberUse(unittest.TestCase):
    def test_a_pending_network_edit_frees_the_member(self):
        """D26 / P12: a member is deletable once a pending edit of its only network no longer uses it; another stays refused."""
        data = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, data, True)
        net = server.api_network(SAMPLES, PROJECT, 'FB_Conveyor', 5)
        after = {'elements': copy.deepcopy(net['elements']), 'rungs': copy.deepcopy(net['rungs'])}
        after['elements'][1]['in1'] = '#Startup_Time'
        body = {'project': PROJECT, 'round': 'K17', 'block': 'FB_Conveyor'}
        server.api_edit_create(SAMPLES, data, dict(body, nw=5, after=after))
        m = server.api_edit_create(SAMPLES, data, dict(body, kind='delete_member', names=['Speed']))
        self.assertEqual(m['section'], 'Input')
        with self.assertRaises(server.state.StateError) as e:
            server.api_edit_create(SAMPLES, data, dict(body, kind='delete_member', names=['Moving']))
        self.assertIn('#Moving in NW 5', str(e.exception))


if __name__ == '__main__':
    unittest.main()

"""M5: Upload (TIAC_Writer) and Check (TIAC_Reader) through the API with fake MCP servers — without TIA.

The export root and the "TIA project" of the fake servers are in temp: the Writer exports the block from the sample (or
from --state after an import), the import writes to --state; the Reader exports from --state to a new folder in the
server's export root."""
import contextlib
import glob
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

from tests.common import ROOT, SAMPLES, PROJECT, TS0
import check
import s7dcl
import server

FAKE = os.path.join(ROOT, 'tests', 'fake_mcp.py')
# these tests follow the documents way (the default prefers SimaticML where it writes the change, round 11)
TIA = {'softwarePath': 'PLC_1', 'plcName': 'PLC_1', 'upload': 'documents'}


class TestUploadCheck(unittest.TestCase):
    def setUp(self):
        self.root, self.data, self.tia = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        shutil.copytree(os.path.join(SAMPLES, PROJECT, TS0), os.path.join(self.root, PROJECT, TS0))
        self.start()

    def start(self, *writer_extra):
        py = sys.executable
        mcp = {'writer': ([py, FAKE, 'writer', '--state', self.tia] + list(writer_extra), None),
               'reader': ([py, FAKE, 'reader', '--state', self.tia, '--export-root', self.root, '--project', PROJECT], None)}
        self.srv = server.create_server(0, self.root, self.data, mcp=mcp, mcp_timeout=30)
        self.url = 'http://127.0.0.1:%d' % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def tearDown(self):
        self.stop()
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

    def set_tia(self, tia=TIA):
        self.assertEqual(self.req('PUT', '/api/state/tia?project=%s' % PROJECT, tia)[0], 200)

    def proposal(self, block='FB_Conveyor', nw=1, ops=None, state='Approved'):
        _, net = self.req('GET', '/api/network?project=%s&block=%s&nw=%d' % (PROJECT, block, nw))
        after = {'language': 'FBD', 'elements': net['elements']} if net['language'] == 'FBD' else {'elements': net['elements'], 'rungs': net['rungs']}
        if ops:
            s, r = self.req('POST', '/api/layout', {'project': PROJECT, 'after': after, 'ops': ops})
            self.assertEqual(s, 200, r)
            after = r['after']
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'M5', 'block': block, 'nw': nw, 'after': after})
        self.assertEqual(s, 201, u)
        if state != 'Proposal':
            self.req('POST', '/api/edits/%s/state' % u['id'], {'state': 'Approved'})
        return u['id']

    def imports(self):
        with open(os.path.join(self.tia, 'imports.jsonl'), encoding='utf-8') as f:
            return [json.loads(r) for r in f]

    OPS = [{'type': 'insert', 'place': {'r': 0, 'k': 3}, 'element': 'NO'},
           {'type': 'change', 'id': 'n1', 'values': {'operand': '"Fuse_OK"'}}]

    def test_upload_f_block_and_no_tia_409(self):
        uid_f = self.proposal('FB_Safety', 1)
        uid = self.proposal(ops=self.OPS)
        s, e = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual(s, 409)
        self.assertIn('TIA settings', e['error'])
        self.set_tia()
        s, e = self.req('POST', '/api/edits/%s/upload' % uid_f)
        self.assertEqual(s, 409)
        self.assertIn('F-block', e['error'])
        s, e = self.req('POST', '/api/edits/%s/check' % uid)                 # Check only for Signed
        self.assertEqual(s, 409)
        uid_p = self.proposal(state='Proposal')
        self.assertEqual(self.req('POST', '/api/edits/%s/upload' % uid_p)[0], 409)
        self.assertFalse(os.path.exists(os.path.join(self.tia, 'imports.jsonl')))       # nothing was written
        self.assertEqual(self.req('PUT', '/api/state/tia?project=%s' % PROJECT, {'softwarePath': 1})[0], 400)

    def test_graph_instance_and_ob_go_through_simaticml(self):
        """E4 / E5: documents import breaks an FB with a GRAPH multi-instance and an OB — they go through SimaticML."""
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        f = os.path.join(self.root, PROJECT, TS0, 'PLC_1', 'Blocks', 'Conveyor', 'FB_Conveyor.s7dcl')
        with open(f, encoding='utf-8-sig') as h:
            text = h.read()
        with open(f, 'w', encoding='utf-8') as h:
            h.write(text.replace('        Belt_Running : Bool;\n', '        Belt_Running : Bool;\n        Seq : "FB_Sequence";\n', 1))
        with open(os.path.join(self.root, PROJECT, TS0, 'PLC_1', 'Blocks', 'Conveyor', 'FB_Sequence.xml'), 'w', encoding='utf-8') as h:
            h.write('<Document><SW.Blocks.FB><AttributeList><ProgrammingLanguage>GRAPH</ProgrammingLanguage></AttributeList>'
                    '</SW.Blocks.FB></Document>')
        _, d = self.req('GET', '/api/edits/' + uid)
        self.assertIn('GRAPH (Seq : "FB_Sequence")', d['upload_via'])
        self.assertNotIn('upload_note', d)
        u = server.state.find(self.data, uid)[2]
        self.assertIsNone(server.xml_reason(self.root, dict(u, block='FB_Belt')))
        self.assertIn('event class', server.xml_reason(self.root, dict(u, block_kind='OB')))
        self.assertIn('every Upload', server.xml_reason(self.root, dict(u, block='FB_Belt'), {'upload': 'xml'}))
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertTrue(r['ok'], r)
        self.assertEqual([k['step'] for k in r['edit']['writes'][0]['steps']][3:],
                         ['ExportXmlBlock', 'Edit the SimaticML', 'SaveProject', 'ImportXmlBlock', 'CompileBlock'])
        self.assertEqual([x['tool'] for x in self.calls()].count('ImportFromDocuments'), 0)

    def calls(self):
        with open(os.path.join(self.tia, 'calls.jsonl'), encoding='utf-8') as f:
            return [json.loads(r) for r in f]

    def test_upload_compiles_an_inconsistent_block(self):
        self.stop()
        self.start('--inconsistent')                  # TIA exports no inconsistent block: compile it, export again
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertTrue(r['ok'], r)
        self.assertEqual([k['step'] for k in r['edit']['writes'][0]['steps']][3:6],
                         ['ExportBlocksAsDocuments', 'CompileBlock', 'ExportBlocksAsDocuments'])

    def test_upload_check_checked(self):
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual(s, 200, r)
        self.assertTrue(r['ok'], r)
        u = r['edit']
        self.assertEqual((u['state'], u['history'][-1]['by']), ('Signed', 'TIAC_Writer'))
        self.assertEqual([k['step'] for k in u['writes'][0]['steps']],
                         ['GetPortals', 'Connect', 'ResolveObjectPath', 'ExportBlocksAsDocuments', 'Replace the network in .s7dcl',
                          'PreviewImport', 'SaveProject', 'ImportFromDocuments', 'CompileBlock'])
        imp = self.imports()
        self.assertEqual((len(imp), imp[0]['groupPath'], imp[0]['importOption'], imp[0]['fileNameWithoutExtension']),
                         (1, 'Conveyor', 'Override', 'FB_Conveyor'))
        b = s7dcl.load_block(imp[0]['file'])                                  # the imported .s7dcl has the "after" network
        self.assertEqual([p.get('operand') for p in b['networks'][0]['elements']],
                         ['"Start_Povoleno"', '"DB_Machine".Safety_OK', '"DB_Machine".Mode_Auto', '"Fuse_OK"', '#Ready'])
        self.assertEqual(len(b['networks']), 8)
        # Check: the Reader exports what the Writer imported -> match -> Checked
        s, c = self.req('POST', '/api/edits/%s/check' % uid)
        self.assertEqual(s, 200, c)
        self.assertTrue(c['match'], c)
        self.assertEqual((c['edit']['state'], c['edit']['history'][-1]['by']), ('Checked', 'TIAC_Reader'))
        self.assertEqual(c['edit']['checks'][-1]['export_ts'], c['export_ts'])
        self.assertTrue(os.path.isdir(os.path.join(self.root, PROJECT, c['export_ts'], 'PLC_1', 'Blocks', 'Conveyor')))
        self.assertEqual([z['tool'] for z in c['edit']['writes']], ['TIAC_Writer', 'TIAC_Reader'])

    def test_check_mismatch_stays_signed_and_checked_409(self):
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        self.assertTrue(self.req('POST', '/api/edits/%s/upload' % uid)[1]['ok'])
        file = self.imports()[0]['file']                                    # "someone" changed the operand in TIA
        with open(file, encoding='utf-8') as f:
            t = f.read()
        with open(file, 'w', encoding='utf-8') as f:
            f.write(t.replace('"Fuse_OK"', '"Fuse_XX"'))
        s, c = self.req('POST', '/api/edits/%s/check' % uid)
        self.assertEqual((s, c['ok'], c['match'], c['edit']['state']), (200, False, False, 'Signed'))
        self.assertIn('Fuse_XX', c['message'])
        self.assertIs(c['edit']['checks'][-1]['match'], False)
        s, e = self.req('POST', '/api/edits/%s/state' % uid, {'state': 'Checked', 'by': 'user'})
        self.assertEqual(s, 409)                                                 # Checked without a latest match
        out = io.StringIO()                                                      # CLI --check: mismatch = exit 1
        with contextlib.redirect_stdout(out):
            self.assertEqual(check.main(['--server', self.url, '--check', uid]), 1)
        self.assertTrue(out.getvalue().startswith('MISMATCH %s · state Signed' % uid))
        with open(file, 'w', encoding='utf-8') as f:                           # fix in TIA -> Check passes
            f.write(t)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(check.main(['--server', self.url, '--check', uid]), 0)
        self.assertTrue(out.getvalue().startswith('CHECKED %s · state Checked' % uid))

    def test_tia_busy(self):
        self.stop()
        self.start('--multi-instances')
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual((s, r['ok'], r['edit']['state']), (200, False, 'Approved'))
        self.assertTrue(r['message'].startswith('NOTHING WAS WRITTEN. More than one TIA Portal instance'), r['message'])
        self.assertEqual([k['step'] for k in r['edit']['writes'][0]['steps']], ['GetPortals'])
        self.stop()                                                            # Writer that cannot be started
        self.srv = server.create_server(0, self.root, self.data, mcp={'writer': ([os.path.join(self.tia, 'not.exe')], None)})
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual((s, r['ok']), (200, False))
        self.assertIn('cannot be started', r['message'])
        s, r = self.req('GET', '/api/edits/%s' % uid)
        self.assertEqual((r['tia'], len(r['edit']['writes'])), (TIA, 2))

    def test_failed_import_keeps_documents_and_member_needs_group(self):
        """E7: a failed import keeps the documents of the attempt; E8: a group member is uploaded only with its group."""
        self.stop()
        self.start('--fail-import')
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual((s, r['ok'], r['edit']['state']), (200, False, 'Approved'))
        self.assertIn("Failed importing 'FB_Conveyor'", r['message'])
        keep = r['message'].split('are kept in ')[1]
        self.assertTrue(keep.startswith(os.path.join(self.data, PROJECT, 'upload-failed', uid + '-')), keep)
        self.assertTrue(glob.glob(os.path.join(keep, '**', 'FB_Conveyor.s7dcl'), recursive=True))
        uid2 = self.proposal(nw=2)
        self.req('POST', '/api/groups', {'edit_ids': [uid, uid2]})
        s, e = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual(s, 409)
        self.assertIn('upload the group', e['error'])

    def test_upload_tia_not_running_does_not_connect(self):
        self.stop()
        self.start('--no-portal')
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual((s, r['ok'], r['edit']['state']), (200, False, 'Approved'))
        self.assertTrue(r['message'].startswith('NOTHING WAS WRITTEN. TIA Portal is not running'), r['message'])
        with open(os.path.join(self.tia, 'calls.jsonl'), encoding='utf-8') as f:
            self.assertEqual([json.loads(x)['tool'] for x in f], ['GetPortals'])     # no Connect = TIA not started

    def test_lock(self):
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        self.assertTrue(server.TIA_LOCK.acquire(blocking=False))
        try:
            s, e = self.req('POST', '/api/edits/%s/upload' % uid)
        finally:
            server.TIA_LOCK.release()
        self.assertEqual(s, 409)
        self.assertIn('another Upload', e['error'])

    def test_upload_fbd_non_safety(self):
        """FBD network in a non-F block (FC_Branches NW3: O + Coil) — upload, the import contains the new input, Check match."""
        self.set_tia()
        uid = self.proposal('FC_Branches', 3, ops=[{'type': 'add_input', 'id': 'b1', 'operand': '"Sensor_C"'}])
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertTrue(r['ok'], r)
        with open(self.imports()[0]['file'], encoding='utf-8') as f:
            self.assertIn('in3 := "Sensor_C"', f.read())
        s, c = self.req('POST', '/api/edits/%s/check' % uid)
        self.assertEqual((c['match'], c['edit']['state']), (True, 'Checked'))

    def test_upload_negated_output_and_check(self):
        """A negated box output is written as a negated input of the next box; the export check reads it back as equal."""
        self.set_tia()
        uid = self.proposal('FC_Branches', 3, ops=[{'type': 'negate', 'id': 'b1', 'output': 'main'}])
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertTrue(r['ok'], r)
        s, c = self.req('POST', '/api/edits/%s/check' % uid)
        self.assertEqual((c['match'], c['edit']['state']), (True, 'Checked'), c)

    def test_upload_refused_when_the_network_changed_in_tia(self):
        """Someone changed the network in TIA after the proposal's export: Upload must not overwrite it."""
        self.set_tia()
        uid = self.proposal(ops=self.OPS)
        src = os.path.join(SAMPLES, PROJECT, TS0, 'PLC_1', 'Blocks', 'Conveyor')
        os.makedirs(os.path.join(self.tia, 'Conveyor'))
        for f in ('FB_Conveyor.s7dcl', 'FB_Conveyor.s7res'):
            with open(os.path.join(src, f), encoding='utf-8-sig') as a, \
                    open(os.path.join(self.tia, 'Conveyor', f), 'w', encoding='utf-8') as b:
                b.write(a.read().replace('#Ready )', '#Ready_Changed )', 1))
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)            # P15: refused before any write
        self.assertEqual((s, self.req('GET', '/api/edits/' + uid)[1]['edit']['state']), (409, 'Approved'))
        self.assertIn('NOTHING WAS WRITTEN', r['error'])
        self.assertIn('changed in the project since the proposal', r['error'])
        self.assertFalse(os.path.exists(os.path.join(self.tia, 'imports.jsonl')))       # nothing was imported


if __name__ == '__main__':
    unittest.main()

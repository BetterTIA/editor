"""Round 9: safety of the Upload — D8 (a group is refused before any write), D4 (SaveProject before the first import, a TIA
crash in CompileBlock), D20b (CompileSoftware after a failed CompileBlock, only without F-blocks), D10b (a block that does
not compile after the restore is reported loudly and blocks further Uploads), D12 (Upload without CompileBlock), D10c
(what the SimaticML way cannot write is told at propose time). Fake Writer/Reader, no TIA."""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

from tests.common import ROOT, SAMPLES, PROJECT, TS0
import server

FAKE = os.path.join(ROOT, 'tests', 'fake_mcp.py')
# these tests follow the documents way (the default prefers SimaticML where it writes the change, round 11)
TIA = {'softwarePath': 'PLC_1', 'plcName': 'PLC_1', 'upload': 'documents'}
OPS = [{'type': 'insert', 'place': {'r': 0, 'k': 3}, 'element': 'NO'},
       {'type': 'change', 'id': 'n1', 'values': {'operand': '"Fuse_OK"'}}]


class TestUploadSafety(unittest.TestCase):
    def setUp(self):
        self.root, self.data, self.tia = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        shutil.copytree(os.path.join(SAMPLES, PROJECT, TS0), os.path.join(self.root, PROJECT, TS0))
        self.srv = None

    def start(self, *extra, f_blocks=True):
        if not f_blocks:                              # a PLC without a safety program: CompileSoftware is allowed
            shutil.rmtree(os.path.join(self.root, PROJECT, TS0, 'PLC_1', 'Blocks', 'Safety'))
        py = sys.executable
        mcp = {'writer': ([py, FAKE, 'writer', '--state', self.tia] + list(extra), None),
               'reader': ([py, FAKE, 'reader', '--state', self.tia, '--export-root', self.root, '--project', PROJECT], None)}
        self.srv = server.create_server(0, self.root, self.data, mcp=mcp, mcp_timeout=30)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.assertEqual(self.req('PUT', '/api/state/tia?project=' + PROJECT, TIA)[0], 200)

    def tearDown(self):
        if self.srv:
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

    def calls(self):
        p = os.path.join(self.tia, 'calls.jsonl')
        if not os.path.exists(p):
            return []
        with open(p, encoding='utf-8') as f:              # the writes; the HMI dry runs (round 12) are left out
            return [z['tool'] for z in map(json.loads, f) if z['arguments'].get('dryRun') is not True]

    def proposal(self, approve=True):
        """FB_Conveyor NW1 with one more contact — goes through documents."""
        _, net = self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=1' % PROJECT)
        s, r = self.req('POST', '/api/layout', {'project': PROJECT, 'after': {'elements': net['elements'], 'rungs': net['rungs']},
                                                'ops': OPS})
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'K9', 'block': 'FB_Conveyor', 'nw': 1,
                                               'after': r['after']})
        self.assertEqual(s, 201, u)
        if approve:
            self.req('POST', '/api/edits/%s/state' % u['id'], {'state': 'Approved'})
        return u['id']

    def hmi_edit(self, retype=False):
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'K9', 'kind': 'hmi_screen', 'screen': 'Overview'})
        after = json.loads(json.dumps(u['after']))
        if retype:                                    # the Writer has no tool to change the type of an item
            next(i for i in after['items'] if i['name'] == 'Title')['type'] = 'Label'
        else:
            next(i for i in after['items'] if i['name'] == 'IO_Speed')['left'] += 8
        self.assertEqual(self.req('POST', '/api/edits/%s/after' % u['id'], {'after': after})[0], 200)
        return u['id']

    def steps(self, r):
        return [k['step'] for k in r['write']['steps']]

    # ---------- D8 ----------

    def test_group_refused_before_any_write(self):
        """A member Upload cannot make (the type of an HMI item changed) refuses the group before the first Writer call."""
        self.start()
        net, scr = self.proposal(approve=False), self.hmi_edit(retype=True)
        self.req('POST', '/api/groups', {'edit_ids': [net, scr]})
        self.req('POST', '/api/groups/G001/state', {'state': 'Approved'})
        for _ in range(2):                            # the second try writes nothing either (D8: it did write once)
            s, r = self.req('POST', '/api/groups/G001/upload', {})
            self.assertEqual(s, 409, r)
            self.assertIn('refused before any write', r['error'])
            self.assertIn(scr, r['error'])
        self.assertEqual(self.calls(), [])
        self.assertEqual({self.req('GET', '/api/edits/' + x)[1]['edit']['state'] for x in (net, scr)}, {'Approved'})

    def test_group_plc_then_hmi_all_recorded(self):
        self.start()
        net, scr = self.proposal(approve=False), self.hmi_edit()
        self.req('POST', '/api/groups', {'edit_ids': [scr, net]})
        self.req('POST', '/api/groups/G001/state', {'state': 'Approved'})
        s, r = self.req('POST', '/api/groups/G001/upload', {})
        self.assertTrue(r['ok'], r)
        self.assertEqual(([x['edit'] for x in r['results']], r['view']['state']), ([net, scr], 'Signed'))
        tools = self.calls()
        self.assertLess(tools.index('ImportFromDocuments'), tools.index('SetHmiItemAttribute'))     # PLC first, then HMI

    def test_group_hmi_not_written_after_a_plc_failure(self):
        self.start('--fail-import')
        net, scr = self.proposal(approve=False), self.hmi_edit()
        self.req('POST', '/api/groups', {'edit_ids': [net, scr]})
        self.req('POST', '/api/groups/G001/state', {'state': 'Approved'})
        s, r = self.req('POST', '/api/groups/G001/upload', {})
        self.assertEqual((s, r['ok'], [x['edit'] for x in r['results']]), (200, False, [net, scr]))
        self.assertTrue(r['results'][1]['message'].startswith('NOTHING WAS WRITTEN for this member'))       # D22
        self.assertNotIn('SetHmiItemAttribute', self.calls())
        self.assertIn('FB_Conveyor restored from the export before the write', r['results'][0]['message'])
        u = self.req('GET', '/api/edits/' + net)[1]['edit']
        self.assertEqual((u['state'], u['writes'][-1]['ok']), ('Approved', False))                # recorded

    # ---------- D4 ----------

    def test_save_project_before_the_import_and_opt_out(self):
        self.start()
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertTrue(r['ok'], r)
        self.assertEqual(self.steps(r)[-3:], ['SaveProject', 'ImportFromDocuments', 'CompileBlock'])
        self.assertIn('saved right before the import', r['message'])
        self.req('PUT', '/api/state/tia?project=' + PROJECT, dict(TIA, save='no'))
        self.assertEqual(self.req('GET', '/api/state?project=' + PROJECT)[1]['tia'], dict(TIA, save='no'))
        shutil.rmtree(self.tia)                       # TIA back to the sample: the same edit again
        os.makedirs(self.tia)
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertTrue(r['ok'], r)
        self.assertNotIn('SaveProject', self.steps(r))
        self.assertEqual(self.req('PUT', '/api/state/tia?project=' + PROJECT, dict(TIA, save='maybe'))[0], 400)

    def test_save_fails_nothing_written(self):
        self.start('--fail-save')
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertEqual((r['ok'], r['edit']['state']), (False, 'Approved'))
        self.assertTrue(r['message'].startswith('NOTHING WAS WRITTEN. '), r['message'])                      # D22
        self.assertNotIn('ImportFromDocuments', self.calls())

    def test_tia_crash_in_compile(self):
        """D4: TIA goes down in CompileBlock — said loudly, nothing restored, further Uploads refused until confirmed."""
        self.start('--crash-compile')
        uid = self.proposal()
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual((r['ok'], r['edit']['state']), (False, 'Approved'))
        self.assertTrue(r['message'].startswith('TIA PORTAL MAY HAVE CRASHED (the TIA Portal instance 4711 is gone)'), r['message'])
        self.assertIn('saved right before the first import', r['message'])
        self.assertIn('Unexpected exception', r['message'])
        self.assertFalse([x for x in self.steps(r) if x.startswith('Restore')])
        s, d = self.req('GET', '/api/edits/' + uid)
        self.assertIn('TIA Portal may have crashed', d['tia_unsafe'])
        uid2 = self.proposal()
        s, e = self.req('POST', '/api/edits/%s/upload' % uid2)
        self.assertEqual(s, 409)
        self.assertIn('unsafe to save', e['error'])
        self.req('PUT', '/api/state/tia?project=' + PROJECT, TIA)              # saving the settings confirms nothing
        self.assertIn('tia_unsafe', self.req('GET', '/api/edits/' + uid)[1])
        self.assertEqual(self.req('POST', '/api/state/tia/fixed?project=' + PROJECT, {'by': 'user'})[0], 200)
        self.assertNotIn('tia_unsafe', self.req('GET', '/api/edits/' + uid)[1])
        fixed = self.req('GET', '/api/state?project=' + PROJECT)[1]['unsafe_fixed']
        self.assertEqual((len(fixed), fixed[0]['by']), (1, 'user'))
        self.assertEqual(self.req('POST', '/api/state/tia/fixed?project=' + PROJECT, {})[0], 409)   # nothing to confirm
        self.assertEqual(self.req('POST', '/api/edits/%s/upload' % uid2)[0], 200)

    # ---------- D20b / D10b ----------

    def test_compile_software_after_a_failed_compile_block(self):
        """No F-blocks: CompileBlock fails (as after any re-import of some large FBs), CompileSoftware makes it consistent."""
        self.start('--fail-compile-always', f_blocks=False)
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertTrue(r['ok'], r)
        self.assertEqual(self.steps(r)[-4:], ['ImportFromDocuments', 'CompileBlock', 'CompileBlock (group Conveyor)',
                                              'CompileSoftware'])
        self.assertEqual([x['ok'] for x in r['write']['steps'][-3:]], [False, False, True])
        with open(os.path.join(self.tia, 'software.txt'), encoding='utf-8') as f:
            self.assertEqual(json.loads(f.readline()), {'softwarePath': 'PLC_1'})

    def test_still_inconsistent_warning(self):
        """The Writer's 'still inconsistent after the compile' fails the compile only when it names the block."""
        warn = 'ok. WARNING: still inconsistent after the compile (1): FB_Other - run Compile > Software (rebuild all)'
        self.assertEqual(server._compiled(warn, 'FB_Conveyor'), warn)
        with self.assertRaises(server.s7dcl_write.WriteError):
            server._compiled(warn.replace('FB_Other', 'FB_Conveyor'), 'FB_Conveyor')
        self.assertEqual(server._compiled(warn.replace('FB_Other', 'Group/FB_Conveyor2'), 'FB_Conveyor'),
                         warn.replace('FB_Other', 'Group/FB_Conveyor2'))          # a whole name, not a prefix
        listed = json.dumps({'message': 'ok. WARNING: still inconsistent after the compile (16): ...',
                             'stillInconsistent': ['B%d' % i for i in range(15)] + ['Group/FB_Conveyor']})
        with self.assertRaises(server.s7dcl_write.WriteError):            # the full list, not the 15 of the message
            server._compiled(listed, 'FB_Conveyor')

    def test_guard_again_under_the_lock(self):
        """An Upload that marked the project unsafe after the caller's check: the next one still writes nothing."""
        self.start()
        uid = self.proposal()
        orig, seen = server._upload_guard, []

        def first_passes(s, *check):                                               # the caller's check ran before the mark
            seen.append(1)
            if len(seen) > 1:
                orig(s)
        server._upload_guard = first_passes
        server._set_unsafe(self.data, PROJECT, 'block(s) X inconsistent after a failed Upload')
        try:
            s, e = self.req('POST', '/api/edits/%s/upload' % uid)
        finally:
            server._upload_guard = orig
        self.assertEqual(len(seen), 2)
        self.assertEqual(s, 409, e)
        self.assertEqual(self.calls(), [])
        self.assertTrue(server.TIA_LOCK.acquire(blocking=False))          # released
        server.TIA_LOCK.release()

    def test_inconsistent_after_restore_with_f_blocks(self):
        """F-blocks in the PLC: no CompileSoftware; the restored block does not compile -> BLOCK INCONSISTENT, unsafe."""
        self.start('--fail-compile-always')
        uid = self.proposal()
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual((r['ok'], r['edit']['state']), (False, 'Approved'))
        self.assertTrue(r['message'].startswith('BLOCK INCONSISTENT: FB_Conveyor — DO NOT SAVE THE PROJECT; run Rebuild all'),
                        r['message'])
        self.assertIn('this PLC has F-blocks', r['message'])
        self.assertNotIn('CompileSoftware', self.calls())
        self.assertEqual(self.steps(r)[-3:], ['Restore: ImportFromDocuments', 'Restore: CompileBlock',
                                              'Restore: CompileBlock (group Conveyor)'])
        self.assertIn('inconsistent after a failed Upload', self.req('GET', '/api/edits/' + uid)[1]['tia_unsafe'])

    def test_inconsistent_when_compile_software_fails_too(self):
        self.start('--fail-compile-always', '--fail-compile-software', f_blocks=False)
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertFalse(r['ok'])
        self.assertTrue(r['message'].startswith('BLOCK INCONSISTENT: FB_Conveyor'), r['message'])
        self.assertIn('then CompileSoftware', r['message'])
        self.assertEqual(self.steps(r)[-4:], ['Restore: ImportFromDocuments', 'Restore: CompileBlock',
                                              'Restore: CompileBlock (group Conveyor)', 'Restore: CompileSoftware'])

    # ---------- round 15: P15, D22, D23 / P1, P3, M3, M4, M5 ----------

    def branches(self):
        """FC_Branches NW1 with another operand — a second block for a group (documents)."""
        _, net = self.req('GET', '/api/network?project=%s&block=FC_Branches&nw=1' % PROJECT)
        s, r = self.req('POST', '/api/layout', {'project': PROJECT, 'after': {'elements': net['elements'], 'rungs': net['rungs']},
                                                'ops': [{'type': 'change', 'id': 'p4', 'values': {'operand': '"Sensor_D"'}}]})
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'K15', 'block': 'FC_Branches', 'nw': 1,
                                               'after': r['after']})
        self.assertEqual(s, 201, u)
        return u['id']

    def group(self, *ids):
        self.req('POST', '/api/groups', {'edit_ids': list(ids)})
        self.req('POST', '/api/groups/G001/state', {'state': 'Approved'})

    def test_p15_group_refused_when_a_later_block_is_inconsistent(self):
        """P15: the second block of the group is inconsistent and does not compile — 409 before the first block is written."""
        self.start('--broken', 'FC_Branches')
        a, b = self.proposal(approve=False), self.branches()
        self.group(a, b)
        s, e = self.req('POST', '/api/groups/G001/upload', {})
        self.assertEqual(s, 409, e)
        self.assertTrue(e['error'].startswith('Upload refused before any write — NOTHING WAS WRITTEN. FC_Branches'), e['error'])
        self.assertIn('is inconsistent and does not compile', e['error'])
        tools = self.calls()
        self.assertNotIn('SaveProject', tools)
        self.assertFalse([t for t in tools if t.startswith('Import')])
        self.assertIn('CompileBlock', tools)                          # it was tried before the refusal (harmless, no import)
        self.assertEqual({self.req('GET', '/api/edits/' + x)[1]['edit']['state'] for x in (a, b)}, {'Approved'})
        self.assertFalse(server.state.load(self.data, PROJECT).get('unsafe_to_save'))
        self.assertTrue(server.TIA_LOCK.acquire(blocking=False))     # released
        server.TIA_LOCK.release()

    def test_p15_absolute_db_access_not_through_documents(self):
        """P15: a block with %DBx.DBWy in any network does not go through documents (TIA does not read them back)."""
        sample = os.path.join(self.tia, '..', os.path.basename(self.tia) + '_sample')
        shutil.copytree(os.path.join(SAMPLES, PROJECT, TS0, 'PLC_1', 'Blocks'), sample)
        f = os.path.join(sample, 'Conveyor', 'FB_Conveyor.s7dcl')
        with open(f, encoding='utf-8-sig') as h:
            text = h.read()
        with open(f, 'w', encoding='utf-8') as h:
            h.write(text.replace('Contact( "DB_Machine".Service_Start )', 'Contact( %DB1.DBX0.0 )', 1))
        self.addCleanup(shutil.rmtree, sample, True)
        self.start('--sample', sample)
        uid = self.proposal()
        s, e = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual(s, 409, e)
        self.assertIn('NOTHING WAS WRITTEN', e['error'])
        self.assertIn('FB_Conveyor has an absolute DB access (%DB1.DBX0.0)', e['error'])
        self.assertFalse([t for t in self.calls() if t in ('SaveProject', 'PreviewImport') or t.startswith('Import')])
        self.req('PUT', '/api/state/tia?project=' + PROJECT, dict(TIA, upload='auto'))      # SimaticML keeps the networks
        s, r = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertTrue(r['ok'], r)
        self.assertEqual(r['write']['via'], 'SimaticML')

    def test_p15_inconsistent_block_through_simaticml_is_compiled_first(self):
        """The real Writer refuses ExportXmlBlock of an inconsistent block (no file): compile it, export again — no
        fallback to documents (2. 12.: the fallback then failed on an absolute DB access)."""
        self.start('--inconsistent')
        self.req('PUT', '/api/state/tia?project=' + PROJECT, dict(TIA, upload='auto'))
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertTrue(r['ok'], r)
        self.assertEqual(self.steps(r)[3:6], ['ExportXmlBlock', 'CompileBlock', 'ExportXmlBlock'])
        self.assertNotIn('ExportBlocksAsDocuments', self.calls())
        self.assertNotIn('through documents', r['message'])

    def test_d23_group_compile_when_the_block_alone_does_not_compile(self):
        """D23 / P1: CompileBlock of the block fails, CompileBlock of its group (no F-block in it) makes it consistent;
        with F-blocks in the PLC no CompileSoftware, never allowFailsafe."""
        self.start('--fail-compile-always', '--group-fixes')
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertTrue(r['ok'], r)
        self.assertEqual(self.steps(r)[-3:], ['ImportFromDocuments', 'CompileBlock', 'CompileBlock (group Conveyor)'])
        with open(os.path.join(self.tia, 'calls.jsonl'), encoding='utf-8') as f:
            args = [z['arguments'] for z in map(json.loads, f) if z['tool'] == 'CompileBlock']
        self.assertEqual([x['path'] for x in args], ['Conveyor/FB_Conveyor', 'Conveyor'])
        self.assertFalse([x for x in args if 'allowFailsafe' in x])
        self.assertNotIn('CompileSoftware', self.calls())

    def test_d23_no_group_compile_when_the_group_has_an_f_block(self):
        self.start('--fail-compile-always', '--group-fixes')
        shutil.copy(os.path.join(self.root, PROJECT, TS0, 'PLC_1', 'Blocks', 'Safety', 'FB_Safety.s7dcl'),
                    os.path.join(self.root, PROJECT, TS0, 'PLC_1', 'Blocks', 'Conveyor', 'FB_Safety_Copy.s7dcl'))
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertFalse(r['ok'])
        self.assertTrue(r['message'].startswith('BLOCK INCONSISTENT: FB_Conveyor'), r['message'])
        self.assertFalse([x for x in self.steps(r) if '(group' in x])
        self.assertIn('WRITTEN PARTIALLY: FB_Conveyor (U001)', r['message'])          # D22

    def test_d22_restored_block_says_nothing_remains_written(self):
        self.start('--fail-import')
        s, r = self.req('POST', '/api/edits/%s/upload' % self.proposal())
        self.assertFalse(r['ok'])
        self.assertTrue(r['message'].startswith('NOTHING REMAINS WRITTEN: FB_Conveyor imported, then restored'), r['message'])

    def test_m5_documents_import_with_the_content_hash(self):
        """M5: ImportFromDocuments gets the contentHash of ExportBlocksAsDocuments; the restore does not (the block changed)."""
        self.start('--fail-import')
        self.req('POST', '/api/edits/%s/upload' % self.proposal())
        with open(os.path.join(self.tia, 'calls.jsonl'), encoding='utf-8') as f:
            imports = [z['arguments'] for z in map(json.loads, f) if z['tool'] == 'ImportFromDocuments']
        self.assertEqual(len(imports), 2)
        self.assertTrue(imports[0]['expectedContentHash'].startswith('documents:sha256:'))
        self.assertNotIn('expectedContentHash', imports[1])

    def test_m3_structured_still_inconsistent(self):
        """M3: CompileBlock's meta.stillInconsistent = 0 wins over the text; the text fallback ignores the other blocks."""
        warn = 'Compiling done. WARNING: still inconsistent after the compile: FB_Conveyor - compile the whole software.'
        self.assertTrue(server._compiled(json.dumps({'message': warn, 'meta': {'stillInconsistent': 0}}), 'FB_Conveyor'))
        with self.assertRaises(server.s7dcl_write.WriteError):
            server._compiled(json.dumps({'message': warn, 'meta': {'stillInconsistent': 1}}), 'FB_Conveyor')
        other = ('Compiling done. WARNING: still inconsistent after the compile: FB_A - compile the whole software. Other '
                 'inconsistent blocks in the PLC (1): FB_Conveyor.')
        self.assertEqual(server._compiled(other, 'FB_Conveyor'), other)
        # the real Writer's wording; a group compile: another block still inconsistent, the block named in later fields
        group = json.dumps({'message': 'Compiling \'G\' finished. WARNING: still inconsistent after the compile: G/FB_A - '
                                       'something they depend on needs compiling too; compile the whole software.',
                            'messages': [{'path': 'FB_Conveyor', 'description': 'warning'}],
                            'meta': {'stillInconsistent': 1}})
        self.assertEqual(server._compiled(group, 'FB_Conveyor'), group)

    def test_m4_hmi_guard_again_under_the_lock(self):
        self.start()
        uid = self.hmi_edit()
        self.req('POST', '/api/edits/%s/state' % uid, {'state': 'Approved'})
        orig, seen = server._upload_guard, []

        def first_passes(s, *check):
            seen.append(1)
            if len(seen) > 1:
                orig(s)
        server._upload_guard = first_passes
        server._set_unsafe(self.data, PROJECT, 'block(s) X inconsistent after a failed Upload', ['X'])
        try:
            s, e = self.req('POST', '/api/edits/%s/upload' % uid)
        finally:
            server._upload_guard = orig
        self.assertEqual((s, len(seen)), (409, 2), e)
        self.assertEqual(self.calls(), [])

    def test_p3_unsafe_mark_checked_with_evidence_not_cleared(self):
        """P3: an Upload into a project marked unsafe checks the marked blocks in TIA (read only) and offers the
        confirmation with that evidence; the mark stays until the operator confirms."""
        self.start()
        uid = self.proposal()
        server._set_unsafe(self.data, PROJECT, 'block(s) FB_Conveyor inconsistent after a failed Upload', ['FB_Conveyor'])
        s, e = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual(s, 409, e)
        self.assertIn('nothing was written', e['error'])
        self.assertIn('CHECKED IN TIA NOW: the marked block(s) FB_Conveyor are consistent', e['error'])
        self.assertEqual(self.calls(), ['GetPortals', 'Connect', 'ResolveObjectPath', 'GetBlockInfo'])
        d = self.req('GET', '/api/edits/' + uid)[1]
        self.assertIn('tia_unsafe', d)                                   # not cleared by the editor
        self.assertEqual(d['tia_unsafe_check']['blocks'], {'FB_Conveyor': True})
        self.assertEqual(self.req('POST', '/api/state/tia/fixed?project=' + PROJECT, {'by': 'user'})[0], 200)
        fixed = self.req('GET', '/api/state?project=' + PROJECT)[1]['unsafe_fixed'][-1]
        self.assertEqual(fixed['check']['blocks'], {'FB_Conveyor': True})
        self.assertEqual(server._unsafe_blocks({'unsafe_to_save': '2026-12-01T10:00:00: block(s) FB_A, FB B inconsistent '
                                                                  'after a failed Upload'}), ['FB_A', 'FB B'])

    def test_p3_marked_block_still_inconsistent(self):
        self.start('--broken', 'FB_Conveyor')
        uid = self.proposal()
        server._set_unsafe(self.data, PROJECT, 'block(s) FB_Conveyor inconsistent after a failed Upload', ['FB_Conveyor'])
        s, e = self.req('POST', '/api/edits/%s/upload' % uid)
        self.assertEqual(s, 409, e)
        self.assertIn('CHECKED IN TIA NOW: still INCONSISTENT: FB_Conveyor', e['error'])

    # ---------- D12 ----------

    def test_upload_without_compile(self):
        self.start('--fail-compile-always')
        uid = self.proposal()
        s, r = self.req('POST', '/api/edits/%s/upload' % uid, {'compile': False})
        self.assertTrue(r['ok'], r)
        self.assertNotIn('CompileBlock', self.calls())
        self.assertEqual((r['write']['via'], r['edit']['state']), ('SimaticML', 'Signed'))
        self.assertIn('no CompileBlock', r['message'])
        self.assertIn('NOT COMPILED: FB_Conveyor wait for Rebuild all', r['message'])
        self.assertEqual(r['edit']['history'][-1]['note'], 'not compiled — waiting for Rebuild all')

    # ---------- D10c ----------

    def test_xml_refusal_told_at_propose_time(self):
        self.start()
        _, net = self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=1' % PROJECT)
        after = {'elements': [{'id': 'n1', 'type': 'contact', 'operand': '#Motor'}, {'id': 'n2', 'type': 'ret', 'operand': ''}],
                 'rungs': [{'from': 'powerrail', 'path': ['n1', 'n2'], 'to': None}]}
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'K9', 'block': 'FB_Conveyor', 'nw': 1, 'after': after})
        self.assertEqual(s, 201, u)
        d = self.req('GET', '/api/edits/' + u['id'])[1]
        self.assertTrue(d['warnings'][0].startswith('Upload through SimaticML cannot write this edit: RET'), d['warnings'])
        self.assertIn('goes through documents alone', d['warnings'][0])
        self.assertNotIn('upload_note', d)
        self.req('PUT', '/api/state/tia?project=' + PROJECT, dict(TIA, upload='xml'))
        d = self.req('GET', '/api/edits/' + u['id'])[1]
        self.assertIn('so Upload refuses it', d['warnings'][0])
        self.assertIn('RET', d['upload_note'])

    # ---------- D24 ----------

    def test_pure_rung_reorder_refused_before_any_write(self):
        """An edit that only moves a rung (same graph) is written by neither way: refused (409) before the first Writer call,
        alone and in a group, documents and SimaticML, told in the detail."""
        self.start()
        _, net = self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=7' % PROJECT)
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'K16', 'block': 'FB_Conveyor', 'nw': 7, 'after': {
            'elements': net['elements'], 'rungs': net['rungs'][3:] + net['rungs'][:3]}})
        self.assertEqual(s, 201, u)
        self.req('POST', '/api/edits/%s/state' % u['id'], {'state': 'Approved'})
        self.assertEqual(self.req('GET', '/api/edits/' + u['id'])[1]['upload_note'], server.REORDER_ONLY)
        self.assertNotIn('upload_note', self.req('GET', '/api/edits/' + self.proposal())[1])     # a real change is not
        for upload in ('documents', 'xml'):
            self.req('PUT', '/api/state/tia?project=' + PROJECT, dict(TIA, upload=upload))
            for body in ({}, {'compile': False}):
                s, r = self.req('POST', '/api/edits/%s/upload' % u['id'], body)
                self.assertEqual(s, 409, r)
                self.assertIn(server.REORDER_ONLY, r['error'])
        s, g = self.req('POST', '/api/groups', {'edit_ids': [self.proposal(approve=False), u['id']]})
        self.req('POST', '/api/groups/%s/state' % g['id'], {'state': 'Approved'})
        s, r = self.req('POST', '/api/groups/%s/upload' % g['id'], {})
        self.assertEqual(s, 409, r)
        self.assertIn('refused before any write', r['error'])
        self.assertIn('%s: %s' % (u['id'], server.REORDER_ONLY), r['error'])
        self.assertEqual(self.calls(), [])


if __name__ == '__main__':
    unittest.main()

"""P14: edit kind "tags" — rename / comment / delete PLC tags and HMI tags of one tag table: the proposal with its "before"
from the export, the pre-checks of the Upload before any write (the tag as before, safety refused, a deleted tag unused,
free names), the writes, the HMI bindings of a renamed PLC tag read again, and the check against a fresh export.
Fake Writer/Reader, no TIA."""
import json
import os
import unittest

from tests.common import PROJECT
from tests import test_upload_safety as k9

WRITES = ('SetTagComment', 'DeleteTag', 'RenameTags', 'RenameHmiTags', 'DeleteHmiTags')
READS = ('GetPortals', 'Connect', 'GetTags', 'WhereUsed', 'GetHmiTags')


class TestTags(unittest.TestCase):
    setUp, start, tearDown, req, proposal = (k9.TestUploadSafety.__dict__[n] for n in (
        'setUp', 'start', 'tearDown', 'req', 'proposal'))

    def calls(self):
        p = os.path.join(self.tia, 'calls.jsonl')
        with open(p, encoding='utf-8') as f:
            return [json.loads(x) for x in f] if os.path.exists(p) else []

    def writes(self):
        return [c['tool'] for c in self.calls() if c['tool'] in WRITES and c['arguments'].get('dryRun') is not True]

    def assert_prechecks_read_only(self):
        """Every Writer call before the first write is a read tool or a dry run (dryRun true, never a real x=x rename)."""
        seq = self.calls()
        n = next((i for i, c in enumerate(seq) if c['tool'] not in READS and c['arguments'].get('dryRun') is not True), len(seq))
        self.assertTrue(n > 2, seq)
        for c in seq[:n]:
            self.assertTrue(c['tool'] in READS or c['arguments'].get('dryRun') is True, c)
        self.assertTrue(all(c['tool'] in WRITES for c in seq[n:] if c['tool'] not in READS), seq[n:])

    def edit(self, rows, status=201, approve=True, **extra):
        s, u = self.req('POST', '/api/edits', dict({'project': PROJECT, 'round': 'P14', 'kind': 'tags',
                                                    'block': 'Default tag table', 'tags': rows}, **extra))
        self.assertEqual(s, status, u)
        if status == 201 and approve:
            self.req('POST', '/api/edits/%s/state' % u['id'], {'state': 'Approved'})
        return u

    def upload(self, u):
        return self.req('POST', '/api/edits/%s/upload' % u['id'], {})[1]

    # ---------- the proposal ----------

    def test_proposal_rows_and_refusals(self):
        self.start()
        u = self.edit([{'name': 'Start_Povoleno', 'new_name': 'Start_Enable'}, {'name': 'Horn', 'new_name': 'Siren',
                                                                                 'comment_after': 'Siren of the line'},
                       {'name': 'Fuse_OK', 'delete': True}], approve=False)
        self.assertEqual((u['side'], u['device'], u['table'], u['block']), ('plc', 'PLC_1', 'Default tag table', 'Default tag table'))
        horn = u['tags'][1]
        self.assertEqual((horn['comment_before'], horn['culture'], horn['hmi_bound']), ('Warning horn', 'en-US', ['HMI_1/Horn']))
        d = self.req('GET', '/api/edits/' + u['id'])[1]
        self.assertEqual([r['name'] for r in d['tags_table']], ['Start_Povoleno', 'Horn', 'Fuse_OK'])
        self.assertTrue(any('HMI_1/Horn' in w for w in d['warnings']), d['warnings'])
        self.assertNotIn('upload_via', d)
        self.assertIn('PLC tags Default tag table: 2 renamed, 1 comment, 1 deleted', d['edit'].get('where', '') or
                      self.req('GET', '/api/edits/%s/procedure' % u['id'])[1]['header'])
        for rows, why in (([{'name': 'Nope', 'delete': True}], 'not in table'),
                          ([{'name': 'Ack', 'new_name': 'Horn'}], 'taken by a tag not renamed here'),
                          ([{'name': 'Ack', 'new_name': 'X'}, {'name': 'Horn', 'new_name': 'X'}], 'twice in the edit'),
                          ([{'name': 'Fuse_OK', 'delete': True, 'new_name': 'Y'}], 'not both'),
                          ([{'name': 'Ack', 'delete': True}], 'HMI tag(s) HMI_1/Ack point at it'),
                          ([{'name': 'Ack', 'new_name': 'A;B'}], 'tag name'),
                          ([{'name': 'Horn', 'comment_after': 'Warning horn'}], 'no new name')):
            r = self.edit(rows, 400)
            self.assertIn(why, r['error'])
        self.assertIn('comments', self.edit([{'name': 'Mode_Auto', 'comment_after': 'x'}], 400, hmi='HMI_1')['error'])
        swap = self.edit([{'name': 'Ack', 'new_name': 'Horn'}, {'name': 'Horn', 'new_name': 'Ack'}], approve=False)
        self.assertEqual(len(swap['tags']), 2)                        # a swap inside one edit is fine
        s, r = self.req('POST', '/api/edits/%s/after' % u['id'], {'tags': [{'name': 'Fuse_OK', 'comment_after': 'Fuse'}]})
        self.assertEqual((s, r['edit']['tags'][0]['comment_after']), (200, 'Fuse'))

    # ---------- Upload and Check, PLC ----------

    def test_plc_upload_prechecks_writes_and_check(self):
        self.start()
        u = self.edit([{'name': 'Start_Povoleno', 'new_name': 'Start_Enable'},
                       {'name': 'Horn', 'new_name': 'Siren', 'comment_after': 'Siren of the line'},
                       {'name': 'Fuse_OK', 'delete': True}])
        r = self.upload(u)
        self.assertTrue(r['ok'], r)
        self.assertEqual(r['edit']['state'], 'Signed')
        seq = [(c['tool'], c['arguments'].get('dryRun')) for c in self.calls()]
        self.assertEqual(seq, [('GetPortals', None), ('Connect', None), ('GetTags', None), ('RenameTags', True), ('WhereUsed', None),
                               ('GetHmiTags', None), ('SetTagComment', None), ('RenameTags', False), ('DeleteTag', None),
                               ('GetHmiTags', None)])
        args = {c['tool'] + str(c['arguments'].get('dryRun')): c['arguments'] for c in self.calls()}
        self.assertEqual(args['RenameTagsTrue']['renames'], 'Start_Povoleno=Start_Enable; Horn=Siren; Fuse_OK=Fuse_OK')
        self.assertEqual(args['RenameTagsFalse']['renames'], 'Start_Povoleno=Start_Enable; Horn=Siren')
        self.assertNotIn('allowFailsafe', args['RenameTagsFalse'])
        self.assertEqual((args['SetTagCommentNone']['tagPath'], args['SetTagCommentNone']['culture']), ('Default tag table/Horn', 'en-US'))
        self.assert_prechecks_read_only()
        self.assertIn('WARNING: HMI tag(s) HMI_1/Horn do not point at Siren', r['message'])   # the fake does not repoint them
        self.assertTrue(r['message'].startswith('WARNING: HMI TAG BINDINGS NOT MOVED (HMI_1/Horn)'), r['message'])
        s, k = self.req('POST', '/api/edits/%s/check' % u['id'], {})
        self.assertFalse(k['match'], k)                   # the tag table matches, the HMI binding is not proven
        self.assertEqual(k['edit']['state'], 'Signed')
        self.assertIn('HMI tag HMI_1/Horn does not point at Siren', k['message'])
        call = [c for c in self.calls() if c['role'] == 'reader'][-1]['arguments']
        self.assertEqual((call['include'], call['pathPrefixes']), (['tagTables'], ['PLC_1/Tags/Default tag table']))
        src = os.path.join(self.root, PROJECT, '20261012-120000', 'HMI_1', 'Tags', 'Default tag table.json')
        with open(src, encoding='utf-8-sig') as f:        # rebound by hand in TIA, then an HMI export
            t = json.load(f)
        for x in t['tags']:
            if x['name'] == 'Horn':
                x['plcTag'] = '"Siren"'
        dst = os.path.join(self.root, PROJECT, '20991231-235959', 'HMI_1', 'Tags')
        os.makedirs(dst)
        with open(os.path.join(dst, 'Default tag table.json'), 'w', encoding='utf-8') as f:
            json.dump(t, f)
        s, k = self.req('POST', '/api/edits/%s/check' % u['id'], {})
        self.assertTrue(k['match'], k)
        self.assertEqual(k['edit']['state'], 'Checked')

    def test_plc_written_partially_or_no_answer_marks_unsafe(self):
        import server
        for flag, start in (('--fail-tag-tool', 'WRITTEN PARTIALLY: 1 of 2 Writer call(s) were written (SetTagComment)'),
                            ('--die-tag-tool', 'WRITTEN PARTIALLY: 1 of 2 Writer call(s) were written (SetTagComment), '
                                               'RenameTags got no answer')):
            with self.subTest(flag=flag):
                self.tearDown()
                self.setUp()
                self.start(flag, 'RenameTags')
                r = self.upload(self.edit([{'name': 'Horn', 'new_name': 'Siren', 'comment_after': 'Siren of the line'}]))
                self.assertFalse(r['ok'], r)
                self.assertTrue(r['message'].startswith(start), r['message'])
                self.assertIn('half changed by the failed Upload', server.state.load(self.data, PROJECT).get('unsafe_to_save'))
        self.tearDown()
        self.setUp()
        self.start('--die-tag-tool', 'SetTagComment')
        r = self.upload(self.edit([{'name': 'Horn', 'comment_after': 'Siren of the line'}]))
        self.assertTrue(r['message'].startswith('MAYBE WRITTEN: SetTagComment got no answer'), r['message'])
        self.assertTrue(server.state.load(self.data, PROJECT).get('unsafe_to_save'))

    def test_unreadable_answers_refuse(self):
        import tags
        self.assertIn('cannot be read', tags.users('Fuse_OK', 'not json', {}))
        self.assertIn('cannot be read', tags.users('Fuse_OK', '{"message": "x"}', {}))
        self.assertIsNone(tags.users('Fuse_OK', '{"items": []}', {}))
        self.assertEqual(tags.hmi_usage(None, '{"items": []}', ['A']),
                         ['A: not in the answer of the DeleteHmiTags dry run, so whether it is used is unknown'])
        self.assertIn('cannot be read', tags.hmi_usage('???', None)[0])

    def test_hmi_binding_followed(self):
        self.start('--hmi-follows')
        r = self.upload(self.edit([{'name': 'Horn', 'new_name': 'Siren'}]))
        self.assertTrue(r['ok'], r)
        self.assertIn('HMI tag(s) HMI_1/Horn point at Siren', r['message'])
        self.assertNotIn('WARNING', r['message'])

    def test_plc_refused_before_any_write(self):
        cases = [((), [{'name': 'Emergency_Stop', 'new_name': 'E_Stop'}], 'used by fail-safe block(s) FB_Safety'),
                 (('--safety-tag', 'Fuse_OK'), [{'name': 'Fuse_OK', 'delete': True}], 'a safety tag (F-I/O)'),
                 (('--no-safety-info',), [{'name': 'Fuse_OK', 'comment_after': 'x'}], 'not known to be a standard tag'),
                 ((), [{'name': 'Start_Povoleno', 'delete': True}], 'Start_Povoleno is still used (1 user(s): FB_Conveyor)')]
        for extra, rows, why in cases:
            with self.subTest(why=why):
                self.tearDown()
                self.setUp()
                self.start(*extra)
                u = self.edit(rows + [{'name': 'Horn', 'comment_after': 'Siren'}])
                r = self.upload(u)
                self.assertFalse(r['ok'], r)
                self.assertTrue(r['message'].startswith('NOTHING WAS WRITTEN. Upload stopped at pre-checks before any write'), r['message'])
                self.assertIn(why, r['message'])
                self.assertEqual(self.writes(), [])
                self.assertTrue(all(c['tool'] in READS or c['arguments'].get('dryRun') is True for c in self.calls()))
                self.assertEqual(r['edit']['state'], 'Approved')

    def test_plc_changed_in_tia_or_name_taken(self):
        self.start()
        self.assertTrue(self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'x', 'kind': 'tags', 'block': 'Default tag table',
                                                        'tags': [{'name': 'Ack', 'delete': True}]})[0] == 400)
        u = self.edit([{'name': 'Horn', 'comment_after': 'Siren'}])
        with open(os.path.join(self.tia, 'plc_tags.json'), 'w', encoding='utf-8') as f:       # changed by hand in TIA
            json.dump([{'name': 'Horn', 'type': 'Bool', 'address': '%Q0.1', 'comment': 'Warning horn', 'comments': {},
                        'culture': 'en-US', 'table': 'Default tag table', 'users': []},
                       {'name': 'Fuse_OK2', 'type': 'Bool', 'address': '%I0.3', 'comment': '', 'comments': {}, 'culture': '',
                        'table': 'Default tag table', 'users': []}], f)
        r = self.upload(u)
        self.assertIn('Horn changed in TIA since the export 20261012-120000 (address "%Q0.1" in TIA, "%Q0.0" in the export)', r['message'])
        self.assertEqual(self.writes(), [])
        self.req('POST', '/api/edits/%s/state' % u['id'], {'state': 'Proposal'})
        v = self.edit([{'name': 'Fuse_OK', 'new_name': 'Fuse_OK2'}])                    # free in the export, taken in TIA
        r = self.upload(v)
        self.assertTrue(r['message'].startswith('NOTHING WAS WRITTEN.'), r['message'])
        self.assertIn('Fuse_OK', r['message'])
        self.assertEqual(self.writes(), [])

    # ---------- HMI ----------

    def test_hmi_upload_and_check(self):
        self.start()
        u = self.edit([{'name': 'Speed_Setpoint', 'new_name': 'Speed_Set'}, {'name': 'Safety_OK', 'delete': True}], hmi='HMI_1')
        self.assertEqual((u['side'], u['device']), ('hmi', 'HMI_1'))
        r = self.upload(u)
        self.assertTrue(r['ok'], r)
        seq = [(c['tool'], c['arguments'].get('dryRun')) for c in self.calls()]
        self.assertEqual(seq, [('GetPortals', None), ('Connect', None), ('GetHmiTags', None), ('RenameHmiTags', True),
                               ('DeleteHmiTags', True), ('RenameHmiTags', False), ('DeleteHmiTags', False)])
        self.assert_prechecks_read_only()
        s, k = self.req('POST', '/api/edits/%s/check' % u['id'], {})
        self.assertTrue(k['match'], k)
        self.assertEqual(k['edit']['state'], 'Checked')

    def test_hmi_refused_before_any_write(self):
        cases = [((), [{'name': 'Machine_Speed', 'delete': True}], 'Machine_Speed: still used — dynamizations: Overview'),
                 ((), [{'name': 'Emergency_Stop', 'new_name': 'E_Stop'}], 'Emergency_Stop is used by fail-safe block(s) FB_Safety'),
                 (('--hmi-script', 'Mode_Auto'), [{'name': 'Mode_Auto', 'new_name': 'Auto'}], "holds \"Tags('Mode_Auto')"),
                 (('--safety-tag', 'Horn'), [{'name': 'Horn', 'new_name': 'Siren'}], 'Horn is a safety tag (F-I/O)')]
        for extra, rows, why in cases:
            with self.subTest(why=why):
                self.tearDown()
                self.setUp()
                self.start(*extra)
                r = self.upload(self.edit(rows, hmi='HMI_1'))
                self.assertFalse(r['ok'], r)
                self.assertTrue(r['message'].startswith('NOTHING WAS WRITTEN.'), r['message'])
                self.assertIn(why, r['message'])
                self.assertEqual(self.writes(), [])

    # ---------- group ----------

    def test_group_tags_before_the_code(self):
        self.start()
        net = self.proposal(approve=False)
        u = self.edit([{'name': 'Horn', 'comment_after': 'Siren'}], approve=False)
        self.req('POST', '/api/groups', {'edit_ids': [net, u['id']]})
        g = self.req('GET', '/api/groups/G001')[1]
        self.assertEqual([(r['edit'], r['name'], r['table']) for r in g['tags']], [(u['id'], 'Horn', 'PLC PLC_1/Default tag table')])
        self.req('POST', '/api/groups/G001/state', {'state': 'Approved'})
        s, r = self.req('POST', '/api/groups/G001/upload', {})
        self.assertTrue(r['ok'], r)
        tools = [c['tool'] for c in self.calls()]
        self.assertLess(tools.index('SetTagComment'), tools.index('ImportFromDocuments'))
        self.assertEqual({x['edit'] for x in r['results']}, {net, u['id']})

    def test_group_code_refused_after_the_tags_were_written(self):
        """P15 refuses the code after a tags member wrote: no 409 'NOTHING WAS WRITTEN' for the group, the tags member says
        it is written (Signed), the code member that nothing was written for it."""
        self.start('--broken', 'FB_Conveyor')
        net = self.proposal(approve=False)
        u = self.edit([{'name': 'Horn', 'comment_after': 'Siren'}], approve=False)
        self.req('POST', '/api/groups', {'edit_ids': [net, u['id']]})
        self.req('POST', '/api/groups/G001/state', {'state': 'Approved'})
        s, r = self.req('POST', '/api/groups/G001/upload', {})
        self.assertEqual(s, 200, r)
        self.assertFalse(r['ok'], r)
        res = {x['edit']: x for x in r['results']}
        self.assertTrue(res[u['id']]['ok'], res)
        self.assertTrue(res[net]['message'].startswith('NOTHING WAS WRITTEN for this member: Upload refused before any write'), res)
        self.assertEqual(self.req('GET', '/api/edits/' + u['id'])[1]['edit']['state'], 'Signed')
        self.assertEqual(self.req('GET', '/api/edits/' + net)[1]['edit']['state'], 'Approved')

    def test_group_member_deletion_checked_before_the_tags_write(self):
        """Answer 7 (round 18) in a group with a tags member written before the code: the cross-references are read
        before the tags write — a refused deletion stops the whole group with nothing written."""
        self.start()
        for body in ({'kind': 'delete_network', 'nw': 5}, {'kind': 'delete_member', 'names': ['Speed']}):
            s, m = self.req('POST', '/api/edits', dict(body, project=PROJECT, round='K18', block='FB_Conveyor'))
            self.assertEqual(s, 201, m)
        with open(os.path.join(self.tia, 'xref.json'), 'w', encoding='utf-8') as f:
            json.dump({'FB_Conveyor': 'TIA Portal is not reachable'}, f)
        u = self.edit([{'name': 'Horn', 'comment_after': 'Siren'}], approve=False)
        self.req('POST', '/api/groups', {'edit_ids': [m['id'], u['id']]})
        self.req('POST', '/api/groups/G001/state', {'state': 'Approved'})
        s, r = self.req('POST', '/api/groups/G001/upload', {})
        self.assertEqual(s, 409, r)
        self.assertIn('NOTHING WAS WRITTEN', r['error'])
        self.assertIn('cross-references could not be read', r['error'])
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.req('GET', '/api/edits/' + u['id'])[1]['edit']['state'], 'Approved')

    def test_mcp_propose_and_update(self):
        import mcp_server
        self.start()
        e = mcp_server.Editor('http://127.0.0.1:%d' % self.srv.server_address[1])
        r = mcp_server.call_tool(e, 'propose_edit', {'project': PROJECT, 'round': 'P14', 'block': 'Default tag table', 'kind': 'tags',
                                                     'hmi': 'HMI_1', 'tags': [{'name': 'Safety_OK', 'delete': True}]})
        self.assertFalse(r.get('isError'), r)
        u = self.req('GET', '/api/edits/U001')[1]['edit']
        self.assertEqual((u['kind'], u.get('side'), u.get('device')), ('tags', 'hmi', 'HMI_1'))
        r = mcp_server.call_tool(e, 'update_edit', {'id': u['id'], 'tags': [{'name': 'Safety_OK', 'new_name': 'Safety_Ready'}]})
        self.assertFalse(r.get('isError'), r)
        self.assertEqual(self.req('GET', '/api/edits/' + u['id'])[1]['edit']['tags'][0]['new_name'], 'Safety_Ready')


if __name__ == '__main__':
    unittest.main()

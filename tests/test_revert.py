"""Round 18: P8 revert / adopt from TIA, answer 7 (cross-references before a member deletion), answer 8 (the only network
of a block), answer 1 (A: the Writer's F-program notice) — API with fake MCP servers, without TIA."""
import copy
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta

from tests.common import ROOT, SAMPLES, PROJECT, TS0
import mcp_server
import server
import simaticml
import state

FAKE = os.path.join(ROOT, 'tests', 'fake_mcp.py')
TIA = {'softwarePath': 'PLC_1', 'plcName': 'PLC_1'}


class Base(unittest.TestCase):
    writer = ()

    def setUp(self):
        self.root, self.data, self.tia = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        shutil.copytree(os.path.join(SAMPLES, PROJECT, TS0), os.path.join(self.root, PROJECT, TS0))
        py = sys.executable
        mcp = {'writer': ([py, FAKE, 'writer', '--state', self.tia] + list(self.writer), None),
               'reader': ([py, FAKE, 'reader', '--state', self.tia, '--export-root', self.root, '--project', PROJECT], None)}
        self.srv = server.create_server(0, self.root, self.data, mcp=mcp, mcp_timeout=30)
        self.url = 'http://127.0.0.1:%d' % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.req('PUT', '/api/state/tia?project=' + PROJECT, TIA)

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

    def edit(self, uid):
        return self.req('GET', '/api/edits/' + uid)[1]

    def state(self, uid, st, **kw):
        return self.req('POST', '/api/edits/%s/state' % uid, dict({'state': st}, **kw))

    def changed(self, nw=7, operand='#Ready'):
        """A Proposal of FB_Conveyor NW nw with its first operand changed."""
        net = self.req('GET', '/api/network?project=%s&block=FB_Conveyor&nw=%d' % (PROJECT, nw))[1]
        after = {'elements': copy.deepcopy(net['elements']), 'rungs': copy.deepcopy(net['rungs'])}
        after['elements'][0]['operand'] = operand
        s, u = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'K18', 'kind': 'network', 'block': 'FB_Conveyor',
                                               'nw': nw, 'after': after})
        self.assertEqual(s, 201, u)
        return u

    def uploaded(self, uid, version='V1.0.1'):
        """Approved → Upload (fake Writer) → Signed → Checked (by hand) → Uploaded."""
        self.assertEqual(self.state(uid, 'Approved')[0], 200)
        s, r = self.req('POST', '/api/edits/%s/upload' % uid, {})
        self.assertTrue(r.get('ok'), r)
        self.assertEqual(self.state(uid, 'Checked', reason='seen in TIA')[0], 200)
        s, r = self.state(uid, 'Uploaded', version=version)
        self.assertEqual(s, 200, r)
        return r

    def tia_xml(self):
        with open(os.path.join(self.tia, 'Conveyor', 'FB_Conveyor.xml'), encoding='utf-8-sig') as f:
            return f.read()


class TestRevert(Base):
    def test_revert_network_marks_the_original_reverted(self):
        u = self.changed()
        s, r = self.req('POST', '/api/edits/%s/revert' % u['id'], {})
        self.assertEqual(s, 409, r)                                     # only once it is in Uploaded / Tested / Tested NOK
        self.uploaded(u['id'])
        self.assertTrue(self.edit(u['id'])['can_revert'])
        s, r = self.req('POST', '/api/edits/%s/revert' % u['id'], {'by': 'Honza'})
        self.assertEqual(s, 201, r)
        v = r['edits'][0]
        o = self.edit(u['id'])['edit']
        self.assertEqual((v['state'], v['kind'], v['revert_of'], o['reverts']), ('Proposal', 'network', u['id'], [v['id']]))
        self.assertEqual(o['history'][-1]['edit'], v['id'])
        self.assertEqual(v['after']['elements'], o['before']['elements'])            # writes back the state before
        self.assertEqual(v['before']['elements'], o['after']['elements'])
        self.assertEqual(self.req('POST', '/api/edits/%s/revert' % u['id'], {})[0], 409)   # one pending revert at a time
        self.uploaded(v['id'], 'V1.0.2')                                # the Upload's guard: TIA has the original "after"
        self.assertNotIn('#Ready', self.tia_xml().split('<SW.Blocks.CompileUnit')[7])      # NW 7 back as before
        o = self.edit(u['id'])['edit']
        self.assertEqual((o['state'], o['reverted']['version'], o['reverted']['edit'], o['reverted']['from']),
                         (state.REVERTED, 'V1.0.2', v['id'], 'Uploaded'))
        self.assertFalse(self.edit(u['id'])['can_revert'])
        self.assertEqual(self.state(u['id'], 'Tested', version='V1.0.1')[0], 409)        # Reverted is final
        self.assertEqual(self.state(v['id'], 'Checked')[0], 200)        # the revert steps back: the original too
        self.assertEqual(self.edit(u['id'])['edit']['state'], 'Uploaded')
        self.assertEqual(self.state(v['id'], 'Uploaded', version='V1.0.2')[0], 200)
        self.assertEqual(self.edit(u['id'])['edit']['state'], state.REVERTED)
        self.assertEqual(server.retention(self.data, 0)['count'], 0)    # retention keeps a Reverted edit
        self.assertEqual(self.req('GET', '/api/edits/' + u['id'])[0], 200)
        e = mcp_server.Editor(self.url)
        self.assertTrue(mcp_server.call_tool(e, 'propose_revert', {'id': u['id']}).get('isError'))   # not revertible now
        listed = json.loads(mcp_server.call_tool(e, 'list_edits', {'project': PROJECT})['content'][0]['text'])['edits']
        self.assertEqual([(x['state'], x['reverted']['edit']) for x in listed if x['id'] == u['id']], [(state.REVERTED, v['id'])])

    def test_revert_group_in_reverse_order(self):
        a, b = self.changed(7), self.changed(3, '#Stop')
        s, g = self.req('POST', '/api/groups', {'edit_ids': [a['id'], b['id']], 'name': 'two', 'card': '42'})
        self.assertEqual(s, 201, g)
        for st, kw in (('Approved', {}), ('Signed', {'reason': 'by hand'}), ('Checked', {'reason': 'seen'}),
                       ('Uploaded', {'version': 'V2.0.0'})):
            s, r = self.req('POST', '/api/groups/%s/state' % g['id'], dict({'state': st}, **kw))
            self.assertEqual(s, 200, (st, r))
        s, r = self.req('POST', '/api/groups/%s/revert' % g['id'], {})
        self.assertEqual(s, 201, r)
        self.assertEqual([x['revert_of'] for x in r['edits']], [b['id'], a['id']])
        rg = r['edits'][0]['group']
        self.assertLess(rg['order'], r['edits'][1]['group']['order'])
        self.assertEqual(r['edits'][1]['group']['id'], rg['id'])
        _, view = self.req('GET', '/api/groups/' + rg['id'])
        self.assertIn('revert of ' + g['id'], view['name'])
        for st, kw in (('Approved', {}), ('Signed', {'reason': 'by hand'}), ('Checked', {'reason': 'seen'}),
                       ('Uploaded', {'version': 'V2.0.1'})):
            self.assertEqual(self.req('POST', '/api/groups/%s/state' % rg['id'], dict({'state': st}, **kw))[0], 200, st)
        self.assertEqual(self.req('GET', '/api/groups/' + g['id'])[1]['state'], state.REVERTED)

    def test_reverse_kinds(self):
        """_reverse of each kind: new ↔ deleted network, added ↔ deleted members, texts swapped; HMI refused."""
        base = {'id': 'U001', 'block': 'FB_X', 'checks': [], 'before': {'export_ts': TS0}}
        r = server._reverse(dict(base, kind='new_network', nw=4, title='New', after={'elements': [], 'rungs': []}))
        self.assertEqual((r['kind'], r['nw'], r['title'], r['before']['export_ts']), ('delete_network', 4, 'New', TS0))
        r = server._reverse(dict(base, kind='delete_network', nw=4, title='Old', comment_before='c',
                                 gap={'prev': 'Third', 'next': 'Fifth', 'between': 1},
                                 before={'elements': [1], 'rungs': [], 'export_ts': TS0}))
        self.assertEqual((r['kind'], r['after_nw'], r['after_title'], r['after'], r['comment']),
                         ('new_network', 3, 'Third', {'elements': [1], 'rungs': []}, 'c'))
        with self.assertRaises(state.StateError):
            server._reverse(dict(base, kind='delete_network', nw=4, title='', before={'export_ts': TS0}))
        m = [{'name': 'A', 'type': 'Bool'}]
        r = server._reverse(dict(base, kind='interface', section='Static', members=m,
                                 before={'interface': {'Static': [{'name': 'B', 'type': 'Int'}]}, 'export_ts': TS0}))
        self.assertEqual((r['kind'], [x['name'] for x in r['before']['interface']['Static']]), ('delete_member', ['B', 'A']))
        r = server._reverse(dict(base, kind='delete_member', section='Static', members=m,
                                 before={'interface': {'Static': [{'name': 'B'}, {'name': 'A', 'type': 'Bool'}]}, 'export_ts': TS0}))
        self.assertEqual((r['kind'], r['members'], r['before']['interface']['Static']), ('interface', m, [{'name': 'B'}]))
        r = server._reverse(dict(base, kind='texts', texts=[{'nw': 1, 'title': 'a', 'title_after': 'b', 'comment_before': ''},
                                                             {'nw': 2, 'title': 't', 'comment_before': '', 'comment_after': 'x'}]))
        self.assertEqual([(x.get('title_after'), x['title'], x.get('comment_after')) for x in r['texts']],
                         [('a', 'b', None), (None, 't', '')])
        self.assertTrue(r['note_cleared'])                              # '' is not written by the Upload
        with self.assertRaises(state.StateError):
            server._reverse(dict(base, kind='hmi_screen'))
        with self.assertRaisesRegex(state.StateError, 'tags edit has no Revert'):
            server._reverse(dict(base, kind='tags', tags=[{'name': 'A', 'new_name': 'B'}]))


class TestAdopt(Base):
    def fresh_export(self):
        """A copy of TS0 stamped after now (a fresh export, taken after the approval)."""
        ts = (datetime.now() + timedelta(minutes=2)).strftime('%Y%m%d-%H%M%S')
        shutil.copytree(os.path.join(self.root, PROJECT, TS0), os.path.join(self.root, PROJECT, ts))
        return ts

    def test_adopt_unchanged_goes_by_the_check(self):
        u = self.changed()
        self.assertEqual(self.state(u['id'], 'Approved')[0], 200)
        self.assertTrue(self.req('POST', '/api/edits/%s/upload' % u['id'], {})[1].get('ok'))
        self.assertTrue(self.edit(u['id'])['can_adopt'])                 # Signed: written, TIA then changed by hand
        s, a = self.req('POST', '/api/edits/%s/adopt' % u['id'], {'export_ts': TS0})   # TS0 = the network without the edit
        self.assertEqual(s, 201, a)
        self.assertEqual((a['adopt_of'], a['state'], self.edit(u['id'])['edit']['adopts']), (u['id'], 'Proposal', [a['id']]))
        self.assertEqual(a['before']['elements'], self.edit(u['id'])['edit']['after']['elements'])
        self.assertEqual(self.req('POST', '/api/edits/%s/adopt' % u['id'], {'export_ts': TS0})[0], 409)   # pending
        d = self.edit(a['id'])
        self.assertIn('adopted from TIA unchanged', d['upload_note'])
        self.assertFalse(d['adopt_check'])                               # not approved yet
        s, r = self.req('POST', '/api/edits/%s/check-export' % a['id'], {'export_ts': TS0})
        self.assertTrue(r['match'], r)
        self.assertEqual(self.edit(a['id'])['edit']['state'], 'Proposal')     # a check never approves
        self.assertEqual(self.state(a['id'], 'Approved')[0], 200)
        self.assertTrue(self.edit(a['id'])['adopt_check'])
        s, r = self.state(a['id'], 'Signed', reason='seen in TIA')       # §2: Signed only by the check, never set by hand
        self.assertEqual(s, 409, r)
        self.assertIn('only by the check', r['error'])
        e = mcp_server.Editor(self.url)
        self.assertTrue(mcp_server.call_tool(e, 'set_state', {'id': a['id'], 'state': 'Signed', 'reason': 'x'}).get('isError'))
        s, r = self.req('POST', '/api/edits/%s/upload' % a['id'], {})
        self.assertEqual(s, 409, r)
        self.assertIn('NOTHING WAS WRITTEN', r['error'])
        s, r = self.req('POST', '/api/edits/%s/check-export' % a['id'], {'export_ts': TS0})   # older than the approval
        self.assertTrue(r['match'])
        self.assertEqual(self.edit(a['id'])['edit']['state'], 'Approved')
        ts = self.fresh_export()
        s, r = self.req('POST', '/api/edits/%s/check-export' % a['id'], {'export_ts': ts})
        self.assertTrue(r['match'], r)
        h = self.edit(a['id'])['edit']['history']
        self.assertEqual([x['state'] for x in h[-2:]], ['Signed', 'Checked'])
        self.assertIn('already in TIA (adopted)', h[-2]['reason'])
        self.assertIn(ts, h[-2]['reason'])

    def test_adopt_changed_uploads_over_the_tia_network(self):
        u = self.changed()
        self.assertEqual(self.state(u['id'], 'Approved')[0], 200)
        self.assertTrue(self.req('POST', '/api/edits/%s/upload' % u['id'], {})[1].get('ok'))
        s, r = self.req('POST', '/api/edits/%s/adopt' % u['id'], {})        # the newest export (TS0) differs from "after"
        self.assertEqual(s, 201, r)
        a = r
        # TIA (the fake) goes back to the network as the export has it, then Honza changes the adopted proposal
        shutil.rmtree(os.path.join(self.tia, 'Conveyor'))
        after = copy.deepcopy(a['after'])
        after['elements'][0]['operand'] = '#Stop'
        s, r = self.req('POST', '/api/edits/%s/after' % a['id'], {'after': after})
        self.assertEqual(s, 200, r)
        self.assertNotIn('upload_note', self.edit(a['id']))
        self.assertEqual(self.state(a['id'], 'Approved')[0], 200)
        s, r = self.req('POST', '/api/edits/%s/upload' % a['id'], {})
        self.assertTrue(r.get('ok'), r)                                  # the guard compared TIA with adopt_tia
        self.assertEqual(self.edit(a['id'])['edit']['state'], 'Signed')
        e = mcp_server.Editor(self.url)
        r = mcp_server.call_tool(e, 'propose_adopt', {'id': u['id']})   # the first adoption is written: a new one may come
        self.assertFalse(r.get('isError'), r)
        self.assertEqual(json.loads(r['content'][0]['text'])['adopt_of'], u['id'])

    def test_adopt_refused(self):
        u = self.changed()
        s, r = self.req('POST', '/api/edits/%s/adopt' % u['id'], {})
        self.assertEqual(s, 409, r)                                      # a Proposal: nothing written to adopt
        self.assertFalse(self.edit(u['id'])['can_adopt'])
        v = dict(self.edit(u['id'])['edit'], state='Signed', after=self.edit(u['id'])['edit']['before'])
        with state.LOCK:                                                 # TIA (TS0) has the "after": nothing to adopt
            p, s_, x = state.find(self.data, u['id'])
            x.update(state='Signed', after={k: v['after'][k] for k in ('elements', 'rungs')})
            state.save(self.data, p, s_)
        s, r = self.req('POST', '/api/edits/%s/adopt' % u['id'], {})
        self.assertEqual(s, 409, r)
        self.assertIn('nothing to adopt', r['error'])


class TestDeleteChecks(Base):
    def xref(self, answers):
        with open(os.path.join(self.tia, 'xref.json'), 'w', encoding='utf-8') as f:
            json.dump(answers, f)

    def member(self):
        """A delete of FB_Conveyor's input Speed (its only network NW 5 deleted by a pending edit, as in round 17)."""
        for body in ({'kind': 'delete_network', 'nw': 5}, {'kind': 'delete_member', 'names': ['Speed']}):
            s, u = self.req('POST', '/api/edits', dict(body, project=PROJECT, round='K18', block='FB_Conveyor'))
            self.assertEqual(s, 201, u)
        return u

    def upload(self, uid):
        self.assertEqual(self.state(uid, 'Approved')[0], 200)
        return self.req('POST', '/api/edits/%s/upload' % uid, {})

    def calls(self):
        p = os.path.join(self.tia, 'calls.jsonl')
        return [json.loads(x)['tool'] for x in open(p, encoding='utf-8')] if os.path.exists(p) else []

    def test_outside_use_refused_before_any_write(self):
        u = self.member()
        name = u['members'][0]['name']
        self.xref({'FB_Conveyor': {'objectPath': 'FB_Conveyor', 'elements': [], 'calledVia': [
                       {'instanceDb': 'DB_Belt1', 'usedBy': ['OB_Main @ NW 1']}]},
                   'DB_Belt1': {'objectPath': 'DB_Belt1', 'elements': [
                       {'name': 'DB_Belt1', 'usedBy': [{'name': 'OB_Main', 'locations': [
                           {'referenceType': 'UsedBy', 'access': 'InstanceDB', 'referenceLocation': 'NW 1'}]}]},
                       {'name': 'DB_Belt1."DB_Belt1".%s' % name, 'usedBy': [
                           {'name': 'FB_Conveyor', 'locations': [{'referenceType': 'UsedBy', 'access': 'Read'}]},
                           {'name': 'HMI_Screen1', 'typeName': 'Screen', 'locations': [
                               {'referenceType': 'UsedBy', 'access': 'Read', 'referenceLocation': 'IO field 3'}]}]}]}})
        s, r = self.upload(u['id'])
        self.assertEqual(s, 409, r)
        self.assertIn('NOTHING WAS WRITTEN', r['error'])
        self.assertIn('HMI_Screen1 (Screen) @ IO field 3', r['error'])
        self.assertIn('called through DB_Belt1 by OB_Main @ NW 1 (a deleted Input parameter changes every call)', r['error'])
        self.assertEqual(set(self.calls()) - {'cross_references_for'}, set())      # the Writer not even started
        self.assertFalse(os.path.exists(os.path.join(self.tia, 'Conveyor', 'FB_Conveyor.xml')))

    def test_reader_error_refused_and_clean_ok(self):
        u = self.member()
        self.xref({'FB_Conveyor': 'TIA Portal is not reachable'})
        s, r = self.upload(u['id'])
        self.assertEqual(s, 409, r)
        self.assertIn('cross-references could not be read', r['error'])
        self.assertIn('TIA Portal is not reachable', r['error'])
        self.xref({'FB_Conveyor': {'objectPath': 'FB_Conveyor', 'elements': [], 'calledVia': [], 'truncated': True,
                                   'note': 'Stopped after maxResults=5'}})
        s, r = self.req('POST', '/api/edits/%s/upload' % u['id'], {})
        self.assertEqual(s, 409, r)
        self.assertIn('incomplete answer', r['error'])
        # a clean answer: the Upload goes on (test_delete_texts: "cross-references checked (Reader): no use of Speed")

    def test_parameter_of_a_called_fb_refused(self):
        u = {'id': 'U9', 'kind': 'delete_member', 'block': 'FB_Conveyor', 'block_kind': 'FB', 'section': 'Input',
             'members': [{'name': 'Speed'}]}
        self.xref({'FB_Conveyor': {'objectPath': 'FB_Conveyor', 'elements': [], 'calledVia': [
            {'instanceDb': 'DB_Belt1', 'usedBy': ['OB_Main @ NW 1']}]}})
        mcp = self.srv.RequestHandlerClass.mcp
        refused, notes = server._outside_uses(mcp, 30, self.root, self.data, PROJECT, TIA, [u])
        self.assertIn('a deleted Input parameter changes every call', refused[0])
        refused, _ = server._outside_uses(mcp, 30, self.root, self.data, PROJECT, TIA, [dict(u, block_kind='FC')])
        self.assertIn('is an FC', refused[0])

    def test_unknown_shapes_count_as_use(self):
        """Fail-safe: an unknown reference type, a user without locations, an array element are uses; an answer without
        calledVia, a block of unknown kind, a multi-instance array or an unreadable catalog refuse."""
        users = lambda us: server._member_users({'elements': [{'name': 'DB_B."DB_B".Speed[2]', 'usedBy': us}]}, ['Speed'], 'FB_C')
        self.assertEqual(len(users([{'name': 'OB_Main', 'locations': [{'referenceType': 'Other', 'access': 'Read'}]}])), 1)
        self.assertEqual(len(users([{'name': 'HMI_Tag_1', 'locations': []}])), 1)
        self.assertEqual(users([{'name': 'UDT_X', 'locations': [{'referenceType': 'InstanceType', 'access': 'Multiinstance'}]},
                                {'name': 'Conn', 'locations': [{'referenceType': 'Uses', 'access': 'Undefined'}]},
                                {'name': 'FB_C', 'locations': [{'referenceType': 'UsedBy', 'access': 'Read'}]}]), [])
        u = {'id': 'U9', 'kind': 'delete_member', 'block': 'FB_Conveyor', 'block_kind': 'FB', 'section': 'Static',
             'members': [{'name': 'Speed'}]}
        mcp = self.srv.RequestHandlerClass.mcp
        run = lambda x: server._outside_uses(mcp, 30, self.root, self.data, PROJECT, TIA, [x])[0]
        self.xref({'FB_Conveyor': {'objectPath': 'FB_Conveyor', 'elements': []}})          # no calledVia
        self.assertIn('no readable calledVia', run(u)[0])
        self.assertIn('is an ?', run(dict(u, block_kind=None))[0])
        from unittest import mock
        blocks = [{'name': 'FB_Line', 'interface': {'static': [{'name': 'Belts', 'type': 'Array[0..1] of "FB_Conveyor'}]}}]
        with mock.patch.object(server.catalog, 'catalog', return_value={'blocks': blocks}):
            self.assertIn('multi-instance in FB_Line', run(u)[0])
        with mock.patch.object(server.catalog, 'catalog', side_effect=OSError('no export')):
            self.assertIn('no export', run(u)[0])

    def test_only_network_refused(self):
        s, r = self.req('POST', '/api/edits', {'project': PROJECT, 'round': 'K18', 'kind': 'delete_network',
                                               'block': 'FB_Belt', 'nw': 1})
        self.assertEqual(s, 400, r)
        self.assertIn('only network', r['error'])
        from tests.test_simaticml import read, find, RUN_LAMP
        t = read('tia', 'Station', 'FB_Station.xml')
        cu1 = next(simaticml.CU.finditer(t))
        t = t[:cu1.start()] + t[cu1.end():]                            # FB_Station with only NW "Run lamp"
        self.assertEqual([n['title'] for n in simaticml.networks(t)], ['Run lamp'])
        with self.assertRaises(simaticml.XmlError) as e:
            simaticml.edit_block(t, [{'id': 'U1', 'kind': 'delete_network', 'nw': 1, 'title': 'Run lamp', 'before': RUN_LAMP}], find)
        self.assertIn('only network', str(e.exception))


class TestFailsafeNotice(Base):
    writer = ('--failsafe', 'changed')

    def test_notice_at_the_top(self):
        u = self.changed()
        self.assertEqual(self.state(u['id'], 'Approved')[0], 200)
        s, r = self.req('POST', '/api/edits/%s/upload' % u['id'], {})
        self.assertTrue(r.get('ok'), r)                                  # never a refusal
        self.assertTrue(r['message'].startswith('F-PROGRAM COMPILED - F-signature changed: 0x1A2B3C4D -> 0xCAFE0001'), r)
        x = self.edit(u['id'])['edit']
        self.assertIn('F-PROGRAM COMPILED', x['writes'][-1]['failsafe'][0])
        self.assertIn('F-PROGRAM COMPILED', x['history'][-1]['failsafe'][0])

    def test_notes(self):
        n = server._failsafe_note
        self.assertEqual(n('W', json.dumps({'failsafe': {'compiled': False, 'message': 'F-signature unchanged (0x1).'}})),
                         (False, 'F-signature unchanged (0x1) (W)'))
        self.assertIsNone(n('W', json.dumps({'state': 'Success'})))
        loud, t = n('W', json.dumps({'failsafe': {'compiled': 'maybe', 'usedBy': ['DB_X']}}))
        self.assertTrue(loud)
        self.assertTrue(t.startswith('F-PROGRAM MAY HAVE BEEN COMPILED - F-signature: ? -> ?'), t)
        self.assertEqual(n('W', "F-PROGRAM MAY HAVE BEEN COMPILED - fail-safe blocks use DB_X . Check the collective "
                                "F-signature in TIA Portal (Safety Administration). Compiling 'X' failed"),
                         (True, 'F-PROGRAM MAY HAVE BEEN COMPILED - fail-safe blocks use DB_X . Check the collective '
                                'F-signature in TIA Portal (Safety Administration) (W)'))
        self.assertEqual(n('W', 'F-program presumably not compiled: not logged on. Compiling failed')[0], False)


if __name__ == '__main__':
    unittest.main()

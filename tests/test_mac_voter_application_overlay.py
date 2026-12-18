import ast
import copy
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call


TREE=ast.parse((Path(__file__).parents[1]/'scripts/roll-mac-demo-voter.py').read_text())
VERIFY=next(node for node in ast.walk(TREE) if isinstance(node,ast.FunctionDef) and node.name=='verify_overlay')


class WalRotationCompatibilityTest(unittest.TestCase):
    def test_recovery_budget_reads_the_actual_dotted_java_property(self):
        context = dict(re=re)
        node = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == 'witness_wal_budget')
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                     'actual-witness-budget', 'exec'), context)
        read_budget = context['witness_wal_budget']
        path = Mock()
        path.read_text.return_value = '# original generated configuration\nzk.hosts=local\nwal.maxBytes=8589934592\n'
        self.assertEqual(8 * 1024 ** 3, read_budget(path))
        for content in ('', 'wal.maxBytes=1\nwal.maxBytes=2\n', 'wal.maxBytes=-1\n',
                        'wal.maxBytes=12oops\n', 'wal.maxBytes=9223372036854775808\n'):
            path.read_text.return_value = content
            with self.subTest(content=content), self.assertRaises(RuntimeError):
                read_budget(path)

    def setUp(self):
        context = dict(shlex=__import__('shlex'))
        node = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == 'with_wal_rotation')
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                     'actual-rotation-guard', 'exec'), context)
        self.configure = context['with_wal_rotation']
        self.proof = {'common_sha256': 'f' * 64, 'automatic_wal_rotation_and_raw_reclaim': True}
        self.flags = ['--name', 'original', '-e', 'JAVA_OPTS=-Xmx2048m',
                      '-e', 'JAVA_TOOL_OPTIONS=-Dcommon.certified.clientAckPolicy=STRICT_QUORUM',
                      '-v', '/original/data:/srv/dc/data']
        self.budget = 8 * 1024 ** 3

    def test_original_runtime_is_preserved_when_no_rotation_is_requested(self):
        self.assertEqual(self.flags, self.configure(self.flags, None, None, 'old', self.budget))

    def test_old_physical_peer_rejects_rotation_even_with_a_qualified_candidate(self):
        original = list(self.flags)
        with self.assertRaisesRegex(RuntimeError, 'physical peer'):
            self.configure(self.flags, 256 * 1024 ** 2, self.proof, 'old', self.budget)
        self.assertEqual(original, self.flags)

    def test_rotation_requires_specific_reclaim_proof_even_when_peer_is_upgraded(self):
        with self.assertRaisesRegex(RuntimeError, 'physical proof'):
            self.configure(self.flags, 256 * 1024 ** 2, {'common_sha256': 'f' * 64}, 'f' * 64, self.budget)

    def test_upgraded_peer_allows_one_property_without_changing_other_options(self):
        result = self.configure(self.flags, 256 * 1024 ** 2, self.proof, 'f' * 64, self.budget)
        expected = list(self.flags)
        expected[5] += ' -Dcommon.strict.wal.rotationBytes=268435456'
        self.assertEqual(expected, result)
        result = self.configure(result, 0, self.proof, 'old', self.budget)
        self.assertIn('-Dcommon.strict.wal.rotationBytes=0', result[5])
        self.assertEqual(1, result[5].count('-Dcommon.strict.wal.rotationBytes='))

    def test_unqualified_or_out_of_budget_requests_fail(self):
        for size, proof, budget in [(256 * 1024 ** 2, None, self.budget), (-1, self.proof, self.budget),
                (1, self.proof, self.budget), (2 * 1024 ** 3, self.proof, self.budget),
                (256 * 1024 ** 2, self.proof, 256 * 1024 ** 2)]:
            with self.subTest(size=size, proof=proof, budget=budget), self.assertRaises(RuntimeError):
                self.configure(self.flags, size, proof, 'f' * 64, budget)

    def test_duplicate_or_conflicting_environment_cannot_hide_rotation(self):
        malformed = [self.flags + ['-e', 'JAVA_TOOL_OPTIONS='],
                     self.flags + ['-e', 'JAVA_OPTS=-Dcommon.strict.wal.rotationBytes=1'],
                     self.flags[:4] + ['-e', 'JAVA_TOOL_OPTIONS=-Dcommon.strict.wal.rotationBytes=1 -Dcommon.strict.wal.rotationBytes=2']]
        for flags in malformed:
            with self.subTest(flags=flags), self.assertRaises(RuntimeError):
                self.configure(flags, 256 * 1024 ** 2, self.proof, 'f' * 64, self.budget)


class OverlayTest(unittest.TestCase):
    def check(self,kind,labels,wrong_jar=False,qualified=False,changed_business=False,changed_env=False):
        def read(*args):
            if args[1:3]==('image','inspect'):
                candidate=args[-1]=='candidate-image'
                return json.dumps([{'Config':{'Labels':labels if candidate else {},
                    'Env':['changed'] if changed_env and candidate else []}}])
            value=('f'*64 if qualified else 'a'*64) if 'common' in args[-1] else 'b'*64
            return ('c'*64 if wrong_jar else value)+'  '+args[-1]
        context=dict(json=json,re=re,image='base-image',approved_overlays=set(),
                     kind=kind,svc='OrderSvr' if kind=='order' else 'TradeSvr',read=read,
                     previous_images=None,previous_qualified=None,class_overlay=None,
                     qualified={'common_revision':'e'*40,'common_sha256':'f'*64} if qualified else None,
                     common='f'*64 if qualified else 'a'*64,base_content={},
                     content_without_common=lambda image:['changed' if changed_business and image=='candidate-image' else 'original'],
                     image_meta={'common_sha256':'a'*64,'shared_sha256':'b'*64})
        exec(compile(ast.fix_missing_locations(ast.Module(body=[VERIFY],type_ignores=[])),
                     'actual-overlay-guard','exec'),context)
        context['verify_overlay']('candidate-image')

    def test_both_business_services_accept_their_exact_application_overlay(self):
        for kind in ('order','trade'):
            self.check(kind,{'dc.demo.recovery.base':'base-image',
                            f'dc.demo.recovery.{kind}.application.sha256':'d'*64})

    def test_wrong_service_label_is_rejected(self):
        with self.assertRaises(RuntimeError):
            self.check('trade',{'dc.demo.recovery.base':'base-image',
                               'dc.demo.recovery.order.application.sha256':'d'*64})

    def test_wrong_base_is_rejected(self):
        with self.assertRaises(RuntimeError):
            self.check('trade',{'dc.demo.recovery.base':'other-image',
                               'dc.demo.recovery.trade.application.sha256':'d'*64})

    def test_changed_common_or_shared_is_rejected(self):
        with self.assertRaises(RuntimeError):
            self.check('trade',{'dc.demo.recovery.base':'base-image',
                               'dc.demo.recovery.trade.application.sha256':'d'*64},True)

    def common_labels(self):
        return {'dc.demo.common.upgrade.base':'base-image','dc.common.revision':'e'*40,
                'dc.common.jar.sha256':'f'*64}

    def test_qualified_common_only_upgrade_preserves_business_and_dependencies(self):
        for kind in ('order','trade'):
            self.check(kind,self.common_labels(),qualified=True)

    def test_common_upgrade_label_cannot_replace_qualification(self):
        with self.assertRaises(RuntimeError):
            self.check('order',self.common_labels())

    def test_common_upgrade_cannot_include_business_or_launch_environment_changes(self):
        for mutation in ('changed_business','changed_env','wrong_jar'):
            with self.subTest(mutation=mutation), self.assertRaises(RuntimeError):
                self.check('order',self.common_labels(),qualified=True,**{mutation:True})

    def test_common_upgrade_requires_the_exact_original_base_and_qualified_revision(self):
        for key in ('dc.demo.common.upgrade.base','dc.common.revision'):
            labels=self.common_labels();labels[key]='unreviewed'
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                self.check('trade',labels,qualified=True)


class LateLocalCensusTest(unittest.TestCase):
    def context(self):
        context=dict(svc='TradeSvr',peer='B',slot='A',survivor_lease=12345,
                     client_ack_policy='STRICT_QUORUM')
        helpers=[node for node in ast.walk(TREE) if isinstance(node,ast.FunctionDef)
                 and node.name in ('ready','home')]
        exec(compile(ast.fix_missing_locations(ast.Module(body=helpers,type_ignores=[])),
                     'actual-census-helpers','exec'),context)
        original={}
        for index in range(256):
            slot='A' if index<128 else 'B'
            original[f'P{index:03d}']=dict(state='READY',primary='TradeSvr'+slot,
                replica='TradeSvr'+('B' if slot=='A' else 'A'),policy='STRICT_QUORUM',epoch=4)
        live={partition:dict(state='READY',primary='TradeSvrB',replica='TradeSvrA',
                            policy='LOCAL_DURABLE_ASYNC',epoch=5) for partition in original}
        metadata=dict(generation='same-generation',service='TradeSvr',slot='A',
                      fault='term',common_sha256='a'*64,survivor_id='same-physical-node',survivor_lease=12345)
        context.update(record=dict(metadata),prior=dict(metadata,stage='failed',status='NO_GO'),
                       saved_initial=original,initial=live,saved_local=copy.deepcopy(live))
        return context

    def rejected(self,context):
        guard=next(node for node in ast.walk(TREE) if isinstance(node,ast.If)
                   and 'saved_initial.keys' in ast.unparse(node.test)
                   and 'survivor_lease' in ast.unparse(node.test))
        return eval(compile(ast.Expression(guard.test),'actual-resume-census-guard','eval'),context)

    def test_exact_complete_witnessed_local_census_is_admissible(self):
        self.assertFalse(self.rejected(self.context()))

    def test_client_ack_mode_changes_are_rejected_and_legacy_strict_is_supported(self):
        context=self.context()
        context['client_ack_policy']='LOCAL_DURABLE_ASYNC'
        self.assertTrue(self.rejected(context))
        context['prior']['client_ack_policy']='LOCAL_DURABLE_ASYNC'
        self.assertFalse(self.rejected(context))

    def test_partial_or_wrong_epoch_census_is_rejected(self):
        for field,value in [('state','RECOVERING'),('epoch',4),('policy','STRICT_QUORUM')]:
            context=self.context()
            context['saved_local']['P008'][field]=value
            self.assertTrue(self.rejected(context))

    def test_changed_survivor_session_or_missing_partition_is_rejected(self):
        context=self.context()
        context['prior']['survivor_lease']=99999
        self.assertTrue(self.rejected(context))
        context=self.context()
        del context['initial']['P008']
        self.assertTrue(self.rejected(context))


class RetainedVoterLifecycleTest(unittest.TestCase):
    def replacement_block(self):
        branch = next(node for node in ast.walk(TREE) if isinstance(node, ast.If)
                      and ast.unparse(node.test) == 'observing_return'
                      and ast.unparse(node.body[0]) == "new_id = prior['replacement_id']")
        return compile(ast.fix_missing_locations(ast.Module(body=branch.orelse, type_ignores=[])),
                       'actual-retained-voter-replacement', 'exec')

    def context(self):
        return {'args': SimpleNamespace(robot_traffic=False), 'run': Mock(),
                'read': Mock(return_value='replacement-id'), 'publish': Mock(),
                'old': {'Id': 'original-id', 'HostConfig': {'RestartPolicy': {
                    'Name': 'on-failure', 'MaximumRetryCount': 7}}},
                'retired': 'retained-original', 'record': {}, 'flags': ['--restart', 'on-failure'],
                'replacement_image': 'verified-image'}

    def test_retained_original_cannot_restart_and_replacement_keeps_its_policy(self):
        context = self.context()
        exec(self.replacement_block(), context)
        self.assertEqual([call('docker', 'rename', 'original-id', 'retained-original', capture=True),
                          call('docker', 'update', '--restart', 'no', 'original-id', capture=True)],
                         context['run'].call_args_list)
        context['read'].assert_called_once_with('docker', 'run', '-d', '--restart', 'on-failure',
                                                'verified-image')
        self.assertEqual({'Name': 'on-failure', 'MaximumRetryCount': 7},
                         context['record']['retained_restart_policy_before'])

    def test_failed_retirement_prevents_replacement_launch(self):
        context = self.context()
        context['run'].side_effect = [None, RuntimeError('Retirement failed')]
        with self.assertRaisesRegex(RuntimeError, 'Retirement failed'):
            exec(self.replacement_block(), context)
        context['read'].assert_not_called()

    def test_failed_launch_restores_the_original_restart_policy(self):
        rollback = next(node for node in ast.walk(TREE) if isinstance(node, ast.If)
                        and ast.unparse(node.test) == 'renamed and inspect(name) is None')
        context = self.context()
        restore = Mock()
        context.update(renamed=True, inspect=Mock(return_value=None), name='original-name',
                       FRESH={'restore_container_restart_policy': restore})
        code = compile(ast.fix_missing_locations(ast.Module(body=[rollback], type_ignores=[])),
                       'actual-retained-voter-rollback', 'exec')
        exec(code, context)
        context['run'].assert_called_once_with('docker', 'rename', 'original-id', 'original-name',
                                               capture=True)
        restore.assert_called_once_with(context['old'])
        self.assertFalse(context['renamed'])


if __name__=='__main__':unittest.main()

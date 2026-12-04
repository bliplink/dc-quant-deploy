import copy
from pathlib import Path
import runpy
import unittest


VERIFY = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/roll-mac-demo-voter.py'))[
    'require_repairable_strict_return']


class FailedReturnRepairTest(unittest.TestCase):
    def test_only_same_pair_and_exact_ready_strict_intermediate_can_be_replaced(self):
        original, local, current = {}, {}, {}
        for number in range(256):
            partition = f'P{number:03d}'
            home = 'A' if number < 128 else 'B'
            peer = 'B' if home == 'A' else 'A'
            original[partition] = dict(state='READY', policy='STRICT_QUORUM',
                                       primary='OrderSvr' + home, replica='OrderSvr' + peer, epoch=5)
            local[partition] = dict(state='READY', policy='LOCAL_DURABLE_ASYNC',
                                    primary='OrderSvrA', replica='OrderSvrB', epoch=6)
            # Real return is partway through Home reassignment, with every
            # partition already strict. This does not grant roles itself.
            current[partition] = dict(state='READY', policy='STRICT_QUORUM', primary='OrderSvrA',
                                      replica='OrderSvrB', epoch=7)
            if number >= 200:
                current[partition].update(primary='OrderSvrB', replica='OrderSvrA', epoch=8)
        old = dict(Id='returning', State=dict(Running=True), RestartCount=0)
        survivor = dict(Id='survivor', State=dict(Running=True), RestartCount=0)
        failed = dict(stage='failed', failure='KeyboardInterrupt', generation='test-generation',
                      service='OrderSvr', slot='B', fault='term', common_sha256='a' * 64,
                      replacement_id=old['Id'], survivor_id=survivor['Id'], survivor_lease=12,
                      initial=original, survivor_local=local)

        def verify(record=failed, census=current, returning=old):
            VERIFY(record, census, 'test-generation', 'OrderSvr', 'B', 'term', returning, survivor,
                   13, 12, 'a' * 64)

        verify()
        for key, value in [('state', 'RECOVERING'), ('policy', 'LOCAL_DURABLE_ASYNC'),
                           ('epoch', 9), ('primary', 'OrderSvrB'), ('replica', 'OrderSvrA')]:
            bad = copy.deepcopy(current)
            bad['P000'][key] = value
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                verify(census=bad)
        for key, value in [('replacement_id', 'another'), ('survivor_id', 'another'),
                           ('survivor_lease', 99), ('common_sha256', 'b' * 64),
                           ('slot', 'A'), ('stage', 'replacement_started')]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                verify(record={**failed, key: value})
        with self.assertRaises(RuntimeError):
            verify(returning={**old, 'RestartCount': 1})
        bad = copy.deepcopy(current)
        del bad['P255']
        with self.assertRaises(RuntimeError):
            verify(census=bad)


if __name__ == '__main__':
    unittest.main()

import copy
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
CAPACITY = runpy.run_path(str(ROOT / 'scripts/verify-mac-demo-robot-capacity.py'))


class QualifiedPressureInventoryTest(unittest.TestCase):
    def fixture(self):
        root = Path('/fixture/mac-demo-20261203-221530')
        images = {'common_sha256': 'c' * 64, 'qualification_sha256': 'd' * 64,
                  'images': {'order': {'image': 'sha256:' + 'a' * 64, 'base': 'sha256:' + 'e' * 64},
                             'trade': {'image': 'sha256:' + 'b' * 64, 'base': 'sha256:' + 'f' * 64}}}
        voters = [{'Name': '/' + root.name + '-' + kind + '-' + slot + '-hostready',
                   'Id': kind + slot, 'Image': images['images'][kind]['image'],
                   'State': {'Running': True}}
                  for kind in ('order', 'trade') for slot in 'ab']
        return root, images, voters

    def verify(self, voters, wrong_bytes=False):
        root, images, _ = self.fixture()
        calls = []

        def read(command, **kwargs):
            calls.append(command)
            if command[:2] == ['docker', 'inspect']:
                return json.dumps(voters)
            return ('0' * 64 if wrong_bytes else images['common_sha256']) + '  common.jar\n'

        with patch.object(CAPACITY['subprocess'], 'check_output', side_effect=read):
            CAPACITY['require_qualified_pressure_voters'](root, images)
        return calls

    def test_four_exact_overlay_images_and_real_jar_bytes_are_required(self):
        _, _, voters = self.fixture()
        calls = self.verify(voters)
        self.assertEqual(4, sum(call[:2] == ['docker', 'exec'] for call in calls))
        with self.assertRaises(RuntimeError):
            self.verify(voters, wrong_bytes=True)
        for change in ('missing', 'duplicate', 'wrong-name', 'stopped', 'old-image'):
            changed = copy.deepcopy(voters)
            if change == 'missing': changed.pop()
            if change == 'duplicate': changed[3] = copy.deepcopy(changed[2])
            if change == 'wrong-name': changed[0]['Name'] = '/another-generation-order-a-hostready'
            if change == 'stopped': changed[0]['State']['Running'] = False
            if change == 'old-image': changed[0]['Image'] = 'sha256:' + 'f' * 64
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.verify(changed)

    def test_pressure_inventory_cannot_be_combined_with_mixed_maintenance_versions(self):
        require = CAPACITY['require_strict_demo']
        root, _, _ = self.fixture()
        for options in ({'approved_common_shas': {'old', 'new'}}, {'witness_common_sha256': 'old'}):
            with self.subTest(options=options), patch.object(CAPACITY['subprocess'], 'check_output',
                    side_effect=AssertionError('Docker must not be queried for mixed pressure admission')):
                with self.assertRaises(RuntimeError):
                    require(root, qualified_common_images=Path('/missing-inventory'), **options)

    def test_report_uses_qualified_revision_and_keeps_original_release_identity(self):
        identify = CAPACITY['common_release_identity']
        root, images, _ = self.fixture()
        release = {'common_revision': '1' * 40, 'common_sha256': '2' * 64,
                   'client_ack_policy': 'STRICT_QUORUM'}
        qualified = {'common_revision': '3' * 40, 'common_sha256': images['common_sha256'],
                     'physical_result': '/fixture/completed-physical-proof'}
        with tempfile.TemporaryDirectory() as temporary:
            inventory = Path(temporary) / 'images.json'
            inventory.write_text(json.dumps(images))
            original = copy.deepcopy(release)
            with patch.dict(CAPACITY['FRESH'], env_pairs=lambda path: release), \
                    patch.dict(identify.__globals__, qualified_pressure_inventory=lambda *args: (images, qualified)):
                row = identify(root, qualified_common_images=inventory)
                self.assertEqual(qualified['common_sha256'], row['common_sha256'])
                self.assertEqual(qualified['common_revision'], row['common_revision'])
                self.assertEqual(qualified['physical_result'], row['common_fault_result'])
                self.assertEqual(original['common_sha256'], row['original_common_sha256'])
                self.assertEqual(images['qualification_sha256'], row['qualification_sha256'])
                self.assertEqual(images['images']['order']['base'], row['runtime_images']['order']['application_base'])
                self.assertEqual(images['images']['trade']['image'], row['runtime_images']['trade']['image'])
                self.assertEqual(original, release)
                self.assertEqual(original, identify(root))

    def test_unqualified_inventory_fails_before_any_docker_or_business_query(self):
        root, _, _ = self.fixture()
        with tempfile.TemporaryDirectory() as temporary:
            inventory = Path(temporary) / 'images.json'
            inventory.write_text('{}')
            with patch.dict(CAPACITY['FRESH'], env_pairs=lambda path: {'common_sha256': 'original'},
                            verified_common_release=lambda release: True), \
                    patch.object(CAPACITY['subprocess'], 'check_output',
                                 side_effect=AssertionError('No Docker before complete qualification')):
                with self.assertRaises((KeyError, ValueError, FileNotFoundError)):
                    CAPACITY['require_strict_demo'](root, qualified_common_images=inventory)


if __name__ == '__main__':
    unittest.main()

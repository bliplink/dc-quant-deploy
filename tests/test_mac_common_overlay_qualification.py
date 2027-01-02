import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import copy
import runpy
from unittest.mock import Mock, patch


SCRIPTS = [(Path(__file__).resolve().parents[1] / ('scripts/' + name), message)
           for name, message in [('build-mac-common-overlay.py', 'Common overlay build stopped:'),
                                 ('roll-mac-common-witnesses.py', 'Common witness maintenance stopped:')]]


class OverlayQualificationTest(unittest.TestCase):
    def test_prior_witness_evidence_after_voter_application_overlay(self):
        verify = runpy.run_path(str(SCRIPTS[1][0]))['installed_witness_images']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = root / 'qualification/state.json'
            state.parent.mkdir()
            state.write_text('{}')
            evidence = root / 'qualified-common-witnesses-prior/evidence.json'
            evidence.parent.mkdir()
            digest, revision = 'd' * 64, 'b' * 40
            release = dict(common_sha256=digest, common_revision=revision,
                           common_fault_result='/prior/drill', common_qualification_candidate=str(root))
            rows, containers = [], {}
            for i, service in enumerate(('order', 'trade')):
                identity = str(i) * 64
                rows.append(dict(stage='same-storage-qualified-witness-started', service=service,
                                 original_id='old-' + service, replacement_id=identity))
                old = dict(Id='old-' + service, Name='/' + root.name + '-' + service + '-witness', Image=service)
                (evidence.parent / (service + '-original-private.json')).write_text(json.dumps(old))
                labels = {'dc.demo.common.upgrade.base': service, 'dc.common.jar.sha256': digest,
                          'dc.common.revision': revision,
                          'dc.common.qualification.sha256': hashlib.sha256(state.read_bytes()).hexdigest()}
                containers[identity] = dict(Id=identity, Image='image-' + service, Config=dict(Labels=labels))
            record = dict(status='WITNESSES_UPDATED_VOTERS_NOT_UPDATED_BUSINESS_ACCEPTANCE_REQUIRED',
                          qualification=str(state), participants=rows, common_sha256=digest)
            evidence.write_text(json.dumps(record))
            qualified = Mock(return_value=release)
            with patch.dict(verify.__globals__, inspect=containers.__getitem__), \
                    patch.object(runpy, 'run_path', return_value={'require_complete_qualification': qualified}):
                self.assertEqual(verify(root, release, evidence)['trade'], ('1' * 64, 'image-trade'))
                qualified.assert_called_once_with(root, Path('/prior/drill'))
                for key in list(labels):
                    with patch.dict(labels, {key: 'different'}), self.assertRaises(ValueError):
                        verify(root, release, evidence)
                for change in (dict(status='NO_GO'), dict(participants=rows[:1]), dict(common_sha256='other'),
                               dict(qualification='/other/state.json'), dict(participants=rows[::-1][:1] * 2)):
                    evidence.write_text(json.dumps({**record, **change}))
                    with self.assertRaises(ValueError):
                        verify(root, release, evidence)

    def test_witness_built_on_voter_requires_exact_original_build_and_all_three_images(self):
        verify = runpy.run_path(str(SCRIPTS[1][0]))['verify_application_base']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = root / 'qualification/state.json'
            state.parent.mkdir()
            state.write_text('{}')
            old, new = '1' * 64, '2' * 64
            original, base, replacement = ['sha256:' + c * 64 for c in 'abc']
            before = dict(Image=original, Config=dict(Labels={'dc.common.jar.sha256': old}))
            after = dict(Image=replacement, Config=dict(Labels={'dc.demo.common.upgrade.base': base}))
            qualified = dict(common_sha256=new, common_revision='d'*40)
            manifest = dict(**qualified, generation=root.name, candidate=str(root), previous_common_sha256=old,
                            qualification_sha256=hashlib.sha256(state.read_bytes()).hexdigest(),
                            status='BUILT_COMMON_ONLY_NOT_DEPLOYED_BUSINESS_ACCEPTANCE_REQUIRED',
                            images=dict(order=dict(base=base, image=replacement), trade={}))
            hashes = {original:old, base:old, replacement:new}
            def read(*cmd):
                return cmd[-1] if cmd[1]=='image' else hashes[cmd[-2]]
            with patch.dict(verify.__globals__, read=read):
                verify(root, 'order', before, after, manifest, qualified, state)
                for img in hashes.copy():
                    with patch.dict(hashes,{img:'x'*64}), self.assertRaises(ValueError):
                        verify(root, 'order', before, after, manifest, qualified, state)
                for key in ('generation','status','common_revision','common_sha256','qualification_sha256',
                            'candidate','previous_common_sha256'):
                    with patch.dict(manifest,{key:'other'}), self.assertRaises(ValueError):
                        verify(root, 'order', before, after, manifest, qualified, state)
                for key in ('base','image'):
                    with patch.dict(manifest['images']['order'],{key:original}), self.assertRaises(ValueError):
                        verify(root, 'order', before, after, manifest, qualified, state)

    def test_docker_reordering_preserves_complete_mount_and_environment_checks(self):
        verify = runpy.run_path(str(SCRIPTS[1][0]))['require_same_storage_and_process']
        original = dict(Id='old', HostConfig=dict(Binds=['a:/a:ro', 'b:/b:ro'],
                                                 Mounts=[dict(Target='/voter', ReadOnly=True)]),
                        Config=dict(Cmd=['java', 'OriginalWitness'], Env=['A=one', 'B=two']))
        current = copy.deepcopy(original)
        current['Id'] = 'new'
        current['HostConfig']['Binds'].reverse()
        current['Config']['Env'].reverse()
        digest = 'd' * 64
        with patch.dict(verify.__globals__, read=Mock(return_value=digest + ' /common.jar')):
            verify(original, current, '/common.jar', digest)
            for area, key, value in [('HostConfig', 'Binds', ['a:/a:rw', 'b:/b:ro']),
                                     ('HostConfig', 'Mounts', [dict(Target='/voter', ReadOnly=False)]),
                                     ('Config', 'Env', ['A=changed', 'B=two']),
                                     ('Config', 'Env', ['A=one', 'A=one', 'B=two']),
                                     ('Config', 'Cmd', ['java', 'DifferentWitness'])]:
                changed = copy.deepcopy(current)
                changed[area][key] = value
                with self.subTest(area=area, key=key, value=value), self.assertRaisesRegex(
                        RuntimeError, 'changed original storage'):
                    verify(original, changed, '/common.jar', digest)

    def test_incomplete_or_tampered_qualification_cannot_run_docker_or_create_output(self):
        for failure in ('missing-state', 'running', 'changed-jar', 'failed-physical'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                candidate = root / 'candidate'
                qualification = candidate / 'qualification'
                qualification.mkdir(parents=True)
                results = root / 'faults'
                results.mkdir()
                jar = b'original frozen candidate'
                digest = hashlib.sha256(jar).hexdigest()
                revision = 'a' * 40
                (candidate / 'common-tested-class-bytes.jar').write_bytes(
                    b'changed candidate' if failure == 'changed-jar' else jar)
                (candidate / 'jar.sha').write_text(digest)
                (candidate / 'commit.sha').write_text(revision)
                state = dict(status='PASS_COMMON_QUALIFICATION_BUSINESS_AND_PERFORMANCE_STILL_REQUIRED',
                             finished_at='fixture', business_mutations=False, production_go=False,
                             common_sha256=digest, common_revision=revision,
                             physical_result=str(results))
                if failure == 'running':
                    state['status'] = 'RUNNING'
                if failure != 'missing-state':
                    (qualification / 'state.json').write_text(json.dumps(state))
                (results / 'status').write_text('NO_GO')
                binaries = root / 'bin'
                binaries.mkdir()
                docker = binaries / 'docker'
                docker.write_text('#!/bin/sh\ntouch "$OTC_DOCKER_TEST_MARKER"\nexit 99\n')
                docker.chmod(0o700)
                marker = root / 'docker-ran'
                output = root / 'output'
                environment = dict(os.environ, PATH=str(binaries) + os.pathsep + os.environ['PATH'],
                                   OTC_DOCKER_TEST_MARKER=str(marker))
                for script, message in SCRIPTS:
                    with self.subTest(script=script.name):
                        run = subprocess.run([sys.executable, str(script), str(root / 'unused-generation'),
                                              str(candidate), str(output)], env=environment,
                                             text=True, capture_output=True, timeout=10)
                        self.assertNotEqual(0, run.returncode)
                        self.assertIn(message, run.stderr)
                        self.assertFalse(marker.exists(), 'Unqualified Common must not reach Docker')
                        self.assertFalse(output.exists(), 'Unqualified Common must not create release artifacts')


if __name__ == '__main__':
    unittest.main()

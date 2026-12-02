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

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = [(Path(__file__).resolve().parents[1] / ('scripts/' + name), message)
           for name, message in [('build-mac-common-overlay.py', 'Common overlay build stopped:'),
                                 ('roll-mac-common-witnesses.py', 'Common witness maintenance stopped:')]]


class OverlayQualificationTest(unittest.TestCase):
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

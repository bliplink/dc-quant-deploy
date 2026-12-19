from pathlib import Path
import json
import hashlib
import os
import runpy
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
QUALIFY = runpy.run_path(str(ROOT / 'scripts/qualify-mac-common-candidate.py'))


class ProtectedInstallEvidenceTest(unittest.TestCase):
    def test_funded_robot_is_pinned_before_stopping_any_service(self):
        from unittest.mock import patch
        check = runpy.run_path(str(ROOT / "scripts/mac-demo-fresh.py"))["verified_robot_image"]
        image = "sha256:" + "a" * 64
        revision = "b" * 40
        pins = {"MAC_DEMO_ROBOT_IMAGE": image, "robot_revision": revision}
        with self.assertRaises(RuntimeError):
            check({}, "old", True)
        with self.assertRaises(RuntimeError):
            check(pins, "old", True, "conflict")
        with patch.dict(check.__globals__, read=lambda *args: f"{image} {revision} 1"):
            self.assertEqual(image, check(pins, "old", True))
        with patch.dict(check.__globals__, read=lambda *args: f"{image} {revision} 0"):
            with self.assertRaises(RuntimeError):
                check(pins, "old", True)
        self.assertEqual("internal", check({}, "internal", False))

    def test_bootstrap_must_load_exactly_the_verified_common_and_shared_jars(self):
        check = runpy.run_path(str(ROOT / "scripts/mac-demo-fresh.py"))["verified_bootstrap_jars"]
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            lib = build / "order/image/lib"
            lib.mkdir(parents=True)
            common = lib / "com.app.common-mac-demo.jar"
            shared = lib / "com.app.dc-mac-demo.jar"
            common.write_bytes(b"tested")
            shared.write_bytes(b"shared")
            images = {"common_sha256": hashlib.sha256(b"tested").hexdigest(),
                      "shared_sha256": hashlib.sha256(b"shared").hexdigest()}
            self.assertEqual([common, shared], check(build, images))
            extra = lib / "com.app.common-another.jar"
            extra.write_bytes(b"tested")
            with self.assertRaises(RuntimeError):
                check(build, images)
            extra.unlink()
            common.write_bytes(b"old")
            with self.assertRaises(RuntimeError):
                check(build, images)
            common.unlink()
            with self.assertRaises(RuntimeError):
                check(build, images)
            extra = build / "tested.jar"
            extra.write_bytes(b"tested")
            common.symlink_to(extra)
            with self.assertRaises(RuntimeError):
                check(build, images)

    def test_each_witness_receives_only_its_own_observed_creation_identity(self):
        fresh = runpy.run_path(str(ROOT / "scripts/mac-demo-fresh.py"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            keys = fresh["provision_control_identities"](root)
            self.assertEqual(5, len(set(keys.values())))
            self.assertEqual(0o600, (root / "install-control.properties").stat().st_mode & 0o777)
            roots = {kind: root / kind for kind in ("order", "trade")}
            for kind, path in roots.items():
                path.mkdir()
                (path / "witness.properties").write_text("zk.username=t554-" + kind + "-reader\n")
            out = "T554_PROTECTED_COMMON_ORIGIN order 72\nT554_PROTECTED_COMMON_ORIGIN trade 83\n"
            self.assertEqual({"order": 72, "trade": 83}, fresh["bind_witness_origins"](out, roots))
            for kind, origin in (("order", 72), ("trade", 83)):
                self.assertEqual("zk.username=t554-" + kind + "-reader\nzk.manifestCreationZxid="
                                 + str(origin) + "\n", (roots[kind] / "witness.properties").read_text())
            for bad in (out.replace("trade", "order"), out.replace(" 72", " 0"), out + out):
                with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                    fresh["bind_witness_origins"](bad, roots)


class QualificationResultTest(unittest.TestCase):
    def parse(self, text, safety=False):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'result.log'
            log.write_text(text)
            return QUALIFY['checked_result'](log, safety)

    def test_actual_execution_is_separate_from_optional_skips(self):
        row = self.parse('COMMON_QUALIFICATION_RESULT discovered=317 executed=314 failures=0 '
                         'ignored=0 skipped=3 passed=true\n', True)
        self.assertEqual((314, 3), (row['executed'], row['optional_external_historical_skips']))
        with self.assertRaises(ValueError):
            self.parse('COMMON_QUALIFICATION_RESULT discovered=311 executed=308 failures=0 '
                       'ignored=0 skipped=3 passed=true\n', True)

    def test_empty_partial_ignored_failed_and_duplicate_results_are_not_passes(self):
        valid = 'COMMON_QUALIFICATION_RESULT discovered=1 executed=1 failures=0 ignored=0 skipped=0 passed=true\n'
        for bad in ('', valid * 2, valid.replace('executed=1', 'executed=0'),
                    valid.replace('ignored=0', 'ignored=1'), valid.replace('failures=0', 'failures=1'),
                    valid.replace('passed=true', 'passed=false'),
                    'COMMON_QUALIFICATION_RESULT discovered=1 executed=0 failures=0 ignored=0 skipped=1 passed=true\n'):
            with self.subTest(result=bad), self.assertRaises(ValueError):
                self.parse(bad)
        with self.assertRaises(ValueError):
            self.parse(valid, True)  # A tiny subset is not the mandatory safety suite.


class CompleteReleaseCheckTest(unittest.TestCase):
    def test_fixture_retry_cannot_reuse_different_jar_source_or_incomplete_prerequisites(self):
        for change in ('none', 'running', 'different-jar', 'changed-main', 'missing-cold',
                       'changed-log', 'removed-test', 'other-test-file', 'nested-reuse',
                       'logging-only', 'unsafe-logging', 'logging-removal'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                parent, results, state = self.fixture(root)
                state.update(status='NO_GO', current_stage='full-physical', failure='physical fixture failed')
                if change == 'running': state['status'] = 'RUNNING'
                if change == 'missing-cold': state['cold'].pop(QUALIFY['COLD'][0][0])
                if change == 'nested-reuse': state['prephysical_reused_from'] = dict(candidate='another')
                (parent / 'qualification/state.json').write_text(json.dumps(state))
                candidate = root / 'retry'
                candidate.mkdir()
                (candidate / 'jar.sha').write_text(state['common_sha256'])
                (candidate / 'commit.sha').write_text('b' * 40)
                original = (parent / 'common-tested-class-bytes.jar').read_bytes()
                (candidate / 'common-tested-class-bytes.jar').write_bytes(
                    b'different' if change == 'different-jar' else original)
                import hashlib
                for directory in (parent, candidate):
                    files = {'pom.xml': '<project/>', 'src/main/java/Main.java': 'class Main {}'}
                    for name in QUALIFY['RETRY_FIXTURES']:
                        files[name] = 'class Probe { @Test public void original() {} }'
                    logging = '\n'.join(key + '=' + value for key, value in QUALIFY['RETRY_LOGGING_VALUES'].items()) + '\n'
                    if change == 'logging-removal' and directory == parent:
                        files[QUALIFY['RETRY_LOGGING']] = logging
                    if directory == candidate:
                        native = next(name for name in QUALIFY['RETRY_FIXTURES'] if 'LivePoison' in name)
                        files[native] += '\n// corrected process-return timing\n'
                        if change == 'changed-main': files['src/main/java/Main.java'] += ' // changed'
                        if change == 'removed-test': files[native] = 'class Probe {}'
                        if change == 'other-test-file': files['src/test/java/Another.java'] = 'class Another {}'
                        if change in ('logging-only', 'unsafe-logging'):
                            files[native] = 'class Probe { @Test public void original() {} }'
                            files[QUALIFY['RETRY_LOGGING']] = logging.replace('WARN, stderr', 'OFF') if change == 'unsafe-logging' else logging
                    rows = []
                    for name, text in sorted(files.items()):
                        path = directory / 'source' / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(text)
                        rows.append(hashlib.sha256(path.read_bytes()).hexdigest() + '  ' + name)
                    (directory / 'source.sha256').write_text('\n'.join(rows) + '\n')
                if change == 'changed-log': (parent / 'qualification/safety.log').write_text('changed')
                if change in ('none', 'logging-only'):
                    inherited, record = QUALIFY['reusable_prephysical'](candidate, parent)
                    self.assertEqual('NO_GO', inherited['status'])
                    self.assertEqual(state['common_sha256'], record['common_sha256'])
                    self.assertNotIn('compile-fixtures', record['reused_stages'])
                    self.assertEqual('PASSED_IDENTICAL_JAR_PREREQUISITES_ONLY_FULL_PHYSICAL_RERUN_REQUIRED', record['scope'])
                else:
                    with self.assertRaises(ValueError):
                        QUALIFY['reusable_prephysical'](candidate, parent)

    def test_previous_overlay_requires_original_base_and_unchanged_complete_qualification(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate, results, state = self.fixture(root)
            images = dict(status='BUILT_COMMON_ONLY_NOT_DEPLOYED_BUSINESS_ACCEPTANCE_REQUIRED',
                          generation=root.name, previous_common_sha256='f' * 64,
                          common_sha256=state['common_sha256'], common_revision=state['common_revision'],
                          candidate=str(candidate), qualification_sha256=QUALIFY['sha'](candidate / 'qualification/state.json'),
                          images={})
            for kind in ('order', 'trade'):
                plan = root / f'common/config-hostready/{kind}/A/voter-launch.json'
                plan.parent.mkdir(parents=True)
                plan.write_text(json.dumps(dict(image='sha256:' + 'b' * 64)))
                images['images'][kind] = dict(base='sha256:' + 'b' * 64, image='sha256:' + 'c' * 64)
            inventory = root / 'images.json'
            inventory.write_text(json.dumps(images))
            self.assertEqual(images, QUALIFY['require_previous_common_images'](root, inventory, 'f' * 64)[0])
            for key, value in [('generation', 'another'), ('common_revision', 'd' * 40),
                               ('previous_common_sha256', 'd' * 64), ('qualification_sha256', 'd' * 64)]:
                inventory.write_text(json.dumps({**images, key: value}))
                with self.subTest(key=key), self.assertRaises(ValueError):
                    QUALIFY['require_previous_common_images'](root, inventory, 'f' * 64)
            inventory.write_text(json.dumps(images))
            (candidate / 'common-tested-class-bytes.jar').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                QUALIFY['require_previous_common_images'](root, inventory, 'f' * 64)

    def fixture(self, directory):
        candidate, results = directory / 'candidate', directory / 'physical'
        work = candidate / 'qualification'
        work.mkdir(parents=True)
        results.mkdir()
        jar = b'unit-test-only-placeholder-not-a-production-JAR'
        (candidate / 'common-tested-class-bytes.jar').write_bytes(jar)
        (results / 'common.jar').write_bytes(jar)
        digest = QUALIFY['sha'](results / 'common.jar')
        (candidate / 'jar.sha').write_text(digest)
        (candidate / 'commit.sha').write_text('a' * 40)
        (results / 'status').write_text('PASS')
        (results / 'verification.seal.json').write_text('{"unit_test_only":true}')
        state = dict(status='PASS_COMMON_QUALIFICATION_BUSINESS_AND_PERFORMANCE_STILL_REQUIRED',
                     finished_at='unit-test-finished', common_revision='a' * 40,
                     common_sha256=digest, physical_result=str(results), business_mutations=False,
                     production_go=False, stages=[], cold={}, live_local={},
                     physical_seal_sha256=QUALIFY['sha'](results / 'verification.seal.json'))
        names = ['compile-fixtures', 'compile-runner', 'safety', 'large-genesis-96m', 'historical-prefix']
        names.extend(name for name, _, _ in QUALIFY['PARTITION_ISOLATION'])
        names.extend(name for name, _ in QUALIFY['COLD'] + QUALIFY['LIVE_LOCAL'])
        for name in names:
            log = work / (name + '.log')
            text = '' if name.startswith('compile-') else (
                'COMMON_QUALIFICATION_RESULT discovered=317 executed=314 failures=0 ignored=0 skipped=3 passed=true\n'
                if name == 'safety' else
                'COMMON_QUALIFICATION_RESULT discovered=1 executed=1 failures=0 ignored=0 skipped=0 passed=true\n')
            log.write_text(text)
            state['stages'].append(dict(name=name, log=str(log), exit_code=0,
                                        finished_at='unit-test-finished', log_sha256=QUALIFY['sha'](log)))
        strict = work / 'strict-partition-isolation-evidence-live-poison/held-signed-stage'
        for side in ('A', 'B'):
            wal = strict / ('data-' + side.lower()) / 'DemoSvr' / ('DemoSvr' + side) / 'P001/epoch-4/business.wal'
            wal.parent.mkdir(parents=True)
            wal.write_bytes(b'unit')
        (strict / 'held-stage-physical-proof.txt').write_text(
            'held=P000 epoch=3 ready=false\nhome=P001 epoch=4 quorumAck=true\nequalWalBytes=4\nsha256='
            + QUALIFY['sha'](wal) + '\n')
        local = work / 'retained-partition-isolation-evidence'
        local.mkdir()
        (local / 'probe-later-takeover').write_text('P094')
        for marker, partition in [('independent-local-risk-ack', 'P094'), ('retained-162-local-risk-ack', 'P162')]:
            (local / marker).write_text('partition=' + partition + '\nepoch=3\nsequence=1\nquorumDurable=false\nrpoRisk=true\n')
        state['partition_isolation'] = {name: QUALIFY['isolation_result'](work, name)
                                        for name, _, _ in QUALIFY['PARTITION_ISOLATION']}
        state['safety'] = QUALIFY['checked_result'](work / 'safety.log', True)
        for group, cases in [('cold', QUALIFY['COLD']), ('live_local', QUALIFY['LIVE_LOCAL'])]:
            state[group] = {name: QUALIFY['checked_result'](work / (name + '.log')) for name, _ in cases}
        (work / 'state.json').write_text(json.dumps(state))
        return candidate, results, state

    def test_complete_record_is_required_and_old_partial_or_changed_artifacts_fail_closed(self):
        for change in ('none', 'running', 'missing-physical-local', 'different-replica-wal', 'missing-live', 'missing-stage', 'duplicate-stage',
                       'log-changed', 'jar-changed', 'seal-changed', 'safety-too-small'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                candidate, results, state = self.fixture(Path(temporary))
                work = candidate / 'qualification'
                if change == 'running': state['status'] = 'RUNNING'
                elif change == 'missing-physical-local':
                    (work / 'retained-partition-isolation-evidence/independent-local-risk-ack').write_text('pending')
                elif change == 'different-replica-wal':
                    (work / 'strict-partition-isolation-evidence-live-poison/held-signed-stage/data-b/DemoSvr/'
                     'DemoSvrB/P001/epoch-4/business.wal').write_bytes(b'fake')
                elif change == 'missing-live': state['live_local'].pop(QUALIFY['LIVE_LOCAL'][0][0])
                elif change == 'missing-stage': state['stages'].pop()
                elif change == 'duplicate-stage': state['stages'].append(state['stages'][0])
                elif change == 'log-changed': (work / 'safety.log').write_text('changed')
                elif change == 'jar-changed': (results / 'common.jar').write_bytes(b'different')
                elif change == 'seal-changed': (results / 'verification.seal.json').write_text('{}')
                elif change == 'safety-too-small':
                    log = work / 'safety.log'
                    log.write_text('COMMON_QUALIFICATION_RESULT discovered=311 executed=308 failures=0 '
                                   'ignored=0 skipped=3 passed=true\n')
                    for row in state['stages']:
                        if row['name'] == 'safety': row['log_sha256'] = QUALIFY['sha'](log)
                (work / 'state.json').write_text(json.dumps(state))
                if change == 'none':
                    self.assertEqual(state, QUALIFY['require_complete_qualification'](candidate, results))
                else:
                    with self.assertRaises(ValueError):
                        QUALIFY['require_complete_qualification'](candidate, results)


class QualificationRunnerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Path('/usr/libexec/java_home').is_file():
            raise unittest.SkipTest('Mac Java 8 qualification runner')
        junit = Path.home() / '.m2/repository/junit/junit/4.13.2/junit-4.13.2.jar'
        hamcrest = Path.home() / '.m2/repository/org/hamcrest/hamcrest-core/1.3/hamcrest-core-1.3.jar'
        if not junit.is_file() or not hamcrest.is_file():
            raise unittest.SkipTest('Existing offline JUnit dependencies required')
        cls.java = Path(subprocess.check_output(['/usr/libexec/java_home', '-v', '1.8'], text=True).strip())
        cls.temporary = tempfile.TemporaryDirectory()
        cls.work = Path(cls.temporary.name)
        cls.classpath = os.pathsep.join((str(cls.work), str(junit), str(hamcrest)))
        fixture = cls.work / 'QualificationFixture.java'
        fixture.write_text('''import org.junit.*;
public class QualificationFixture {
 @Test public void pass() {}
 @Test public void fail() { Assert.fail("fixture failure"); }
 @Test public void skip() { Assume.assumeTrue("unexpected skip", false); }
 @Ignore @Test public void ignored() {}
}''')
        subprocess.run([str(cls.java / 'bin/javac'), '-cp', cls.classpath, '-d', str(cls.work),
            str(ROOT / 'tests/fixtures/common-release/QualifiedCommonChecks.java'), str(fixture)],
            capture_output=True, text=True, check=True)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def invoke(self, *args):
        return subprocess.run([str(self.java / 'bin/java'), '-cp', self.classpath,
                               'QualifiedCommonChecks', *args], capture_output=True, text=True, timeout=15)

    def test_real_junit_failure_assumption_ignore_and_missing_method_fail_closed(self):
        good = self.invoke('--method', 'QualificationFixture', 'pass')
        self.assertEqual(0, good.returncode, good.stdout + good.stderr)
        for method in ('fail', 'skip', 'ignored', 'missing'):
            result = self.invoke('--method', 'QualificationFixture', method)
            with self.subTest(method=method):
                self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        result = self.invoke('--safety', 'QualificationFixture')
        self.assertEqual(2, result.returncode)


class QualificationEntryTest(unittest.TestCase):
    def test_one_click_builds_once_then_qualifies_and_stops_on_either_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            calls = directory / 'calls'
            (directory / 'uname').write_text('#!/bin/sh\necho Darwin\n')
            (directory / 'bash').write_text('''#!/bin/sh
case "$1" in
 */scripts/build-mac-common-candidate.sh) printf 'build %s %s\\n' "$2" "$3" >> "$COMMON_ENTRY_CALLS"; exit "${COMMON_BUILD_EXIT:-0}";;
 */mac-colima-saas.sh) test "$2" = fresh-verified || exit 92; printf 'fresh %s %s\\n' "$3" "$4" >> "$COMMON_ENTRY_CALLS"; exit "${COMMON_FRESH_EXIT:-0}";;
 *) exit 90;;
esac
''')
            (directory / 'python3').write_text('''#!/bin/sh
case "$1" in
 */scripts/qualify-mac-common-candidate.py) printf 'qualify %s %s\\n' "$2" "$3" >> "$COMMON_ENTRY_CALLS"; exit "${COMMON_QUALIFY_EXIT:-0}";;
 *) exit 91;;
esac
''')
            for name in ('uname', 'bash', 'python3'):
                (directory / name).chmod(0o700)
            for build, qualify, expected, count in ((0, 0, 0, 2), (7, 0, 7, 1), (0, 8, 8, 2)):
                calls.write_text('')
                result = subprocess.run(['/bin/bash', str(ROOT / 'mac-colima-saas.sh'),
                                         'verify-common', 'reviewed-revision'], capture_output=True, text=True,
                    env=dict(os.environ, PATH=str(directory) + ':' + os.environ['PATH'],
                             COLIMA_SSH_CONFIG='/dev/null', COMMON_ENTRY_CALLS=str(calls),
                             COMMON_BUILD_EXIT=str(build), COMMON_QUALIFY_EXIT=str(qualify)))
                self.assertEqual(expected, result.returncode, result.stdout + result.stderr)
                rows = calls.read_text().splitlines()
                self.assertEqual(count, len(rows))
                self.assertEqual('reviewed-revision', rows[0].split()[1])
                if count == 2:
                    self.assertEqual(rows[0].split()[2], rows[1].split()[1])

            # A failing physical/safety gate must never reach deployment.
            # A deployment failure must also remain a failed one-click run.
            for build, qualify, fresh, expected, count in (
                    (0, 0, 0, 0, 3), (7, 0, 0, 7, 1), (0, 8, 0, 8, 2), (0, 0, 9, 9, 3)):
                calls.write_text('')
                result = subprocess.run(['/bin/bash', str(ROOT / 'mac-colima-saas.sh'),
                                         'verify-and-fresh', 'reviewed-revision'], capture_output=True, text=True,
                    env=dict(os.environ, PATH=str(directory) + ':' + os.environ['PATH'],
                             COLIMA_SSH_CONFIG='/dev/null', COMMON_ENTRY_CALLS=str(calls),
                             COMMON_BUILD_EXIT=str(build), COMMON_QUALIFY_EXIT=str(qualify),
                             COMMON_FRESH_EXIT=str(fresh)))
                self.assertEqual(expected, result.returncode, result.stdout + result.stderr)
                rows = calls.read_text().splitlines()
                self.assertEqual(count, len(rows))
                if count == 3:
                    self.assertEqual(rows[0].split()[2], rows[2].split()[1])
                    self.assertEqual(rows[1].split()[1:], rows[2].split()[1:])


if __name__ == '__main__':
    unittest.main()

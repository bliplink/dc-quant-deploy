import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch


HELPER = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/install-common-snapshot-archive.py'))
GEN = 'sim-demo-20261202-160000'


class SnapshotArchiveInstallationTest(unittest.TestCase):
    def test_only_local_supported_engines_are_accepted(self):
        prefix = HELPER['host_prefix']
        self.assertEqual(([], 'unix:///var/run/docker.sock'),
                         prefix('Linux', 'default', 'unix:///var/run/docker.sock', 0))
        self.assertEqual(['sudo', '-n'], prefix('Linux', 'default', 'unix:///var/run/docker.sock', 1000)[0])
        self.assertEqual(['colima', 'ssh', '--', 'sudo', '-n'],
                         prefix('Darwin', 'colima', 'unix:///Users/demo/.colima/default/docker.sock', 501)[0])
        for system, context, endpoint in [('Linux', 'default', 'tcp://host:2375'),
                ('Darwin', 'desktop-linux', 'unix:///Users/demo/.docker/run/docker.sock'),
                ('Darwin', 'colima', 'unix:///Users/demo/.colima/other/docker.sock')]:
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                prefix(system, context, endpoint, 501)

    def test_original_volume_and_control_namespace_are_bound_to_the_timer(self):
        p = HELPER['payload'](GEN, '127.0.0.1:23181', '/srv/docker/volumes/' + GEN + '-ready/_data',
                              'unix:///var/run/docker.sock')
        self.assertEqual(GEN + '-ready', p['volume'])
        conf = p['files']['/etc/opentradingcore/snapshot-archive/' + GEN + '-ready.conf']
        self.assertIn('OTC_ARCHIVE_NAMESPACE=/otc/' + GEN + '\n', conf)
        self.assertIn('OTC_ARCHIVE_ZOOKEEPER=127.0.0.1:23181\n', conf)
        self.assertIn('OTC_ARCHIVE_RETIRED_EPOCHS=true\n', conf)
        service = p['files']['/etc/systemd/system/opentradingcore-snapshot-archive@.service']
        self.assertIn('/srv/docker/volumes/%i/_data --apply', service)
        self.assertIn('--retention-hours 48', service)

    def test_wrong_volume_or_control_identity_is_rejected_before_host_writes(self):
        for generation, address, volume in [(GEN + '/other', '127.0.0.1:2181', '/tmp/wrong'),
                (GEN, 'localhost:2181', '/var/lib/docker/volumes/' + GEN + '-ready/_data'),
                (GEN, '127.0.0.1:70000', '/var/lib/docker/volumes/' + GEN + '-ready/_data'),
                (GEN, '127.0.0.1:2181', '/var/lib/docker/volumes/other-ready/_data')]:
            with self.subTest(volume=volume), self.assertRaises(ValueError):
                HELPER['payload'](generation, address, volume, 'unix:///var/run/docker.sock')

    def test_host_installer_requires_initial_pass_and_checks_timer_enabled_and_active(self):
        # Execute the actual installer with all filesystem writes confined to
        # a temporary directory and a mocked systemctl, never the live host.
        import io
        import pathlib
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            volume = root / 'volume'
            volume.mkdir()
            target = root / 'installed/script.py'
            request = {'volume': GEN + '-ready', 'volumePath': str(volume),
                       'zookeeper': '127.0.0.1:23181', 'namespace': '/otc/' + GEN,
                       'files': {str(target): 'original archiver\n'}}
            real_path = type(root)
            def host_path(value):
                return volume if value == '/run/systemd/system' else real_path(value)
            run = Mock()
            with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                    patch.object(pathlib, 'Path', side_effect=host_path), \
                    patch.object(subprocess, 'run', run), \
                    patch.object(subprocess, 'check_output', return_value='success\n'), \
                    patch.object(runpy, 'run_path', return_value={
                        'SERVICES': ('OrderSvr', 'TradeSvr'),
                        'ready_partitions': Mock(return_value=set(range(256)))}):
                exec(HELPER['HOST_INSTALL'], {})
            self.assertEqual('original archiver\n', target.read_text())
            commands = [call.args[0] for call in run.call_args_list]
            unit = 'opentradingcore-snapshot-archive@' + GEN + '-ready'
            for command in (['systemctl', 'start', unit + '.service'],
                            ['systemctl', 'is-enabled', '--quiet', unit + '.timer'],
                            ['systemctl', 'is-active', '--quiet', unit + '.timer']):
                self.assertIn(command, commands)
            # A wrong address/namespace may leave systemd successful while
            # the archiver skipped all work. Reject that false success.
            for counts in ((0, 0), (256, 0), (0, 256)):
                ready = Mock(side_effect=[set(range(n)) for n in counts])
                with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                        patch.object(pathlib, 'Path', side_effect=host_path), \
                        patch.object(subprocess, 'run', Mock()), \
                        patch.object(subprocess, 'check_output', return_value='success\n'), \
                        patch.object(runpy, 'run_path', return_value={
                            'SERVICES': ('OrderSvr', 'TradeSvr'), 'ready_partitions': ready}), \
                        self.assertRaisesRegex(SystemExit, 'voter readiness is unavailable'):
                    exec(HELPER['HOST_INSTALL'], {})
            with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                    patch.object(pathlib, 'Path', side_effect=host_path), \
                    patch.object(subprocess, 'run', Mock()), \
                    patch.object(subprocess, 'check_output', return_value='failed\n'), \
                    self.assertRaisesRegex(SystemExit, 'Initial snapshot archive pass failed'):
                exec(HELPER['HOST_INSTALL'], {})


if __name__ == '__main__':
    unittest.main()

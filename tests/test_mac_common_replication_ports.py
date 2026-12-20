from pathlib import Path
import runpy
import unittest
import tempfile


FRESH = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/mac-demo-fresh.py'))


class ReplicationPortsTest(unittest.TestCase):
    def test_archive_retention_is_shared_by_ready_voters_and_rejects_invalid_config(self):
        key = FRESH["WAL_HOURS_KEY"]
        settings = FRESH["common_replication_settings"]
        for kind in ("order", "trade"):
            for slot in ("A", "B"):
                self.assertNotIn(key, settings(kind, slot, "birth"))
                self.assertEqual("48", settings(kind, slot, "hostready")[key])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wal.properties"
            path.write_text(f"# seven days\n{key} = 168\n")
            hours = FRESH["wal_retention_hours"](path)
            self.assertEqual("168", hours)
            for kind in ("order", "trade"):
                for slot in ("A", "B"):
                    self.assertEqual("168", settings(kind, slot, "hostready", hours)[key])
            for value in ("", "0", "-48", "1.5", "48h", "48\n" + key + "=168", "2562047788016"):
                path.write_text(f"{key}={value}\n")
                with self.assertRaises(ValueError):
                    FRESH["wal_retention_hours"](path)

    def test_actual_installer_generates_only_four_ready_retention_values(self):
        script = Path(__file__).resolve().parents[1] / "scripts/prepare-simulation-common.py"
        import os
        prior = os.umask(0o077)
        self.addCleanup(os.umask, prior)
        for hours in (48, 168):
            prepare = runpy.run_path(str(script))
            with tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                root = base / "sim-demo-20261220-000000"
                if hours == 168:
                    conf = base / "config/simulation-common/wal-retention.properties"
                    conf.parent.mkdir(parents=True)
                    conf.write_text("common.strict.wal.archiveRetentionHours=168\n")
                    prepare["common"].REPO = base
                prepare["prepare"](root, 49181)
                files = list(root.glob("common/config-*/*/*/application.properties"))
                ready = set()
                for file in files:
                    entries = [line for line in file.read_text().splitlines()
                               if line.startswith(FRESH["WAL_HOURS_KEY"] + "=")]
                    if "config-hostready" in file.parts:
                        ready.add(file.parts[-3:-1])
                        self.assertEqual([f"common.strict.wal.archiveRetentionHours={hours}"], entries)
                    else:
                        self.assertEqual([], entries)
                self.assertEqual({("order", "A"), ("order", "B"), ("trade", "A"), ("trade", "B")}, ready)

    def test_each_phase_has_four_unique_endpoints_below_the_vm_ephemeral_range(self):
        for phase in ('birth', 'install', 'home', 'stage', 'hostready'):
            ports = set()
            for kind, service in FRESH['SERVICES'].items():
                for slot in FRESH['SLOTS']:
                    values = FRESH['common_replication_settings'](kind, slot, phase)
                    port = int(values[kind + '.common.nodeRuntime.bindPort'])
                    self.assertGreater(port, 1024)
                    self.assertLess(port, 32768)
                    self.assertIn(service + slot + '@127.0.0.1:' + str(port),
                                  values[kind + '.common.nodeRuntime.nettyPeers'].split(','))
                    ports.add(port)
            self.assertEqual(4, len(ports))

    def test_bootstrap_phases_share_the_same_peers_and_runtime_uses_distinct_ports(self):
        for kind in FRESH['SERVICES']:
            for slot in FRESH['SLOTS']:
                initial = FRESH['common_replication_settings'](kind, slot, 'birth')
                for phase in ('install', 'home', 'stage'):
                    self.assertEqual(initial, FRESH['common_replication_settings'](kind, slot, phase))
                self.assertNotEqual(initial, FRESH['common_replication_settings'](kind, slot, 'hostready'))

    def test_unknown_voters_and_phases_fail_closed(self):
        for args in [('other', 'A', 'birth'), ('trade', 'C', 'birth'), ('trade', 'A', 'other')]:
            with self.assertRaises(ValueError):
                FRESH['common_replication_settings'](*args)

    def test_generated_properties_replace_the_old_port_and_peer_list_once(self):
        original = ('trade.common.nodeRuntime.bindPort=48422\n'
                    'trade.common.nodeRuntime.nettyPeers=old-peer\n')
        values = FRESH['common_replication_settings']('trade', 'A', 'hostready')
        updated = FRESH['update_properties'](original, values)
        self.assertNotIn('48422', updated)
        self.assertNotIn('old-peer', updated)
        for key, value in values.items():
            self.assertEqual(1, updated.count(key + '='))
            self.assertIn(key + '=' + value + '\n', updated)


if __name__ == '__main__':
    unittest.main()

import base64
import gzip
import hashlib
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import io
import json


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/archive-common-snapshots.py"


class ArchiveCommonSnapshotsTest(unittest.TestCase):
    def test_readiness_failure_reports_phase_without_control_payload_or_exception_text(self):
        helper = runpy.run_path(str(SCRIPT))
        manifest = '\n'.join(f'P{i:03d}|2|A|B|STRICT_QUORUM|READY' for i in range(256))
        for replies, phase, reason in [
                ([subprocess.TimeoutExpired(['secret-client-token'], 12)], 'manifest', 'TimeoutExpired'),
                ([manifest, subprocess.CalledProcessError(1, ['private-session'])], 'leases', 'CalledProcessError'),
                (['private-unexpected-payload'], 'manifest', 'MANIFEST_PARTITIONS_INCOMPLETE')]:
            with self.subTest(phase=phase, reason=reason), \
                    patch.object(subprocess, 'check_output', side_effect=replies), \
                    patch.object(sys, 'stderr', io.StringIO()) as stderr:
                self.assertEqual(set(), helper['ready_partitions']('127.0.0.1:2181', '/otc/demo', 'order'))
                self.assertEqual({'event': 'ARCHIVE_READINESS_UNAVAILABLE', 'service': 'order',
                                  'phase': phase, 'reason': reason}, json.loads(stderr.getvalue()))

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.partition = self.root / "OrderSvr/OrderSvrA/snapshots/P001"
        self.partition.mkdir(parents=True)
        self.images = {seq: self.make_image(2, seq) for seq in range(1, 8)}
        image, _ = self.images[7]
        digest = image.stem.split("-")[-1]
        (self.partition / "opaque-v2-current.pin").write_text(f"opaque-v2\n2\n7\n{digest}\n")

    def make_image(self, epoch, seq, age=7200):
        payload = (f"snapshot-{epoch}-{seq}" * 4096).encode()
        digest = hashlib.sha256(payload).hexdigest()
        image = self.partition / f"e{epoch}-s{seq}-{digest}.snapshot"
        image.write_bytes(payload)
        image.with_suffix(".properties").write_text(
            f"format=2\npartition=P001\nepoch={epoch}\nsequence={seq}\n"
            f"committedStateSeq={seq}\ncommittedStateEpoch={epoch}\n"
            f"commitMarkerSeq=0\nsha256={digest}\n"
        )
        os.utime(image, (time.time() - age,) * 2)
        return image, payload

    def run_archiver(self, *args, env=None):
        return subprocess.run([sys.executable, str(SCRIPT), str(self.root), *args],
                              capture_output=True, text=True, env=env)

    def trade_partition(self, name):
        trade = self.root / "TradeSvr/TradeSvrA/snapshots" / name
        shutil.copytree(self.partition, trade)
        for seal in trade.glob("*.properties"):
            seal.write_text(seal.read_text().replace("partition=P001\n", f"partition={name}\n"))
        return trade

    def test_preserves_pin_two_previous_and_other_epochs(self):
        other, _ = self.make_image(1, 1)
        recent, _ = self.images[2]
        os.utime(recent, None)
        result = self.run_archiver()
        self.assertIn("images=3", result.stdout)
        self.assertTrue(all(image.exists() for image, _ in self.images.values()))
        result = self.run_archiver("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(other.exists())
        for seq, (image, payload) in self.images.items():
            self.assertTrue(image.with_suffix(".properties").exists())
            if seq in (1, 3, 4):
                self.assertFalse(image.exists())
                self.assertEqual(gzip.decompress(image.with_suffix(".snapshot.gz").read_bytes()), payload)
            else:
                self.assertTrue(image.exists())
        self.assertIn("images=0", self.run_archiver("--apply").stdout)

    def test_resumes_after_archive_was_committed_before_unlink(self):
        image, payload = self.images[1]
        image.with_suffix(".snapshot.gz").write_bytes(gzip.compress(payload))
        interrupted_copy = self.partition / ".otc-archive-abcdef01"
        interrupted_copy.write_bytes(b"unpublished")
        result = self.run_archiver("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(image.exists())
        self.assertFalse(interrupted_copy.exists())

    def test_corrupt_archive_preserves_original(self):
        image, _ = self.images[1]
        image.with_suffix(".snapshot.gz").write_bytes(gzip.compress(b"wrong image"))
        result = self.run_archiver("--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(image.exists())
        self.assertIn("does not match original seal", result.stderr)

    def test_corrupt_pin_prevents_archival(self):
        image, _ = self.images[7]
        image.write_bytes(b"corrupt pinned image")
        result = self.run_archiver("--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(all(img.exists() for img, _ in self.images.values()))
        self.assertIn("pinned Common snapshot hash mismatch", result.stderr)

    def test_retired_primary_epoch_requires_explicit_opt_in(self):
        retired, retired_bytes = self.make_image(1, 50)
        later, _ = self.make_image(3, 1)
        self.assertIn("images=4", self.run_archiver().stdout)
        result = self.run_archiver("--archive-retired-epochs", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(retired.exists())
        self.assertEqual(gzip.decompress(retired.with_suffix(".snapshot.gz").read_bytes()),
                         retired_bytes)
        self.assertTrue(later.exists())
        self.assertTrue(all(self.images[seq][0].exists() for seq in (5, 6, 7)))

    def test_expires_only_superseded_cold_copies_after_retention(self):
        retired, _ = self.make_image(1, 10)
        self.assertEqual(self.run_archiver("--archive-retired-epochs", "--apply").returncode, 0)
        old_archive = retired.with_suffix(".snapshot.gz")
        now = time.time()
        os.utime(old_archive, (now - 49 * 3600,) * 2)
        recent_archive = self.images[1][0].with_suffix(".snapshot.gz")
        os.utime(recent_archive, (now - 47 * 3600,) * 2)
        pinned, payload = self.images[7]
        pinned_copy = pinned.with_suffix(".snapshot.gz")
        pinned_copy.write_bytes(gzip.compress(payload))
        os.utime(pinned_copy, (now - 49 * 3600,) * 2)
        result = self.run_archiver("--retention-hours", "48")
        self.assertIn("expired_archives=1", result.stdout)
        self.assertTrue(old_archive.exists())

        result = self.run_archiver("--retention-hours", "48", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expired_archives=1", result.stdout)
        self.assertFalse(old_archive.exists())
        self.assertTrue(retired.with_suffix(".properties").exists())
        self.assertTrue(recent_archive.exists())
        self.assertTrue(pinned_copy.exists())
        self.assertEqual(pinned.read_bytes(), payload)
        self.assertIn("expired_archives=0", self.run_archiver("--retention-hours", "48", "--apply").stdout)

    def fake_common(self):
        fake_docker = self.root / "docker"
        fake_docker.write_text(
            "#!/bin/sh\n"
            "if [ \"$TEST_ZK_UNAVAILABLE\" = 1 ]; then exit 1; fi\n"
            "if [ \"$2\" = -i ]; then\n"
            "  while read -r cmd path; do\n"
            "    if [ \"$cmd\" = get ] && [ \"$path\" = /otc/demo/trade/leases/poison-P001-A ]; then\n"
            "      printf '%s|c2ln\\n' \"$TEST_POISON_CLAIM\"\n"
            "    fi\n"
            "  done\n"
            "  exit\n"
            "fi\n"
            "if [ \"$6\" = ls ]; then\n"
            "  if [ \"$7\" = /otc/demo/trade/leases ]; then\n"
            "    printf '%s\\n' \"[${TEST_TRADE_LEASES:-A, B}]\"\n"
            "  else\n"
            "    printf '[A, B]\\n'\n"
            "  fi\n"
            "  exit\n"
            "fi\n"
            "i=0\n"
            "while [ \"$i\" -lt 256 ]; do\n"
            "  state=READY\n"
            "  policy=STRICT_QUORUM\n"
            "  if [ \"$i\" -eq 185 ] && [ \"$7\" = /otc/demo/trade/manifest ] && [ \"$TEST_RECOVERING\" = 1 ]; then\n"
            "    state=RECOVERING\n"
            "  fi\n"
            "  if [ \"$i\" -eq 185 ] && [ \"$7\" = /otc/demo/trade/manifest ] && [ \"$TEST_ASYNC\" = 1 ]; then\n"
            "    policy=LOCAL_DURABLE_ASYNC\n"
            "  fi\n"
            "  printf 'P%03d|2|A|B|%s|%s\\n' \"$i\" \"$policy\" \"$state\"\n"
            "  i=$((i+1))\n"
            "done\n"
        )
        fake_docker.chmod(0o700)
        return {**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}",
                "OTC_ARCHIVE_ZOOKEEPER": "127.0.0.1:2181",
                "OTC_ARCHIVE_NAMESPACE": "/otc/demo"}

    def test_recovering_partition_does_not_block_healthy_partitions_in_either_service(self):
        recovering = self.trade_partition("P185")
        healthy = self.trade_partition("P001")
        env = self.fake_common()
        result = self.run_archiver("--apply", env={**env, "TEST_RECOVERING": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("images=8", result.stdout)
        self.assertTrue(all((recovering / image.name).exists() for image, _ in self.images.values()))
        first, _ = self.images[1]
        self.assertFalse((healthy / first.name).exists())

    def test_source_budget_allows_both_services_to_make_progress(self):
        trade = self.trade_partition("P001")
        first, payload = self.images[1]
        result = self.run_archiver("--apply", "--max-source-bytes", str(len(payload) * 2))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"images=2 source_bytes={len(payload) * 2}", result.stdout)
        self.assertFalse(first.exists())
        self.assertFalse((trade / first.name).exists())
        self.assertTrue(self.images[2][0].exists())

    def test_async_ready_partition_keeps_its_plain_snapshots(self):
        trade = self.trade_partition("P185")
        env = {**self.fake_common(), "TEST_ASYNC": "1"}
        result = self.run_archiver("--apply", "--service", "trade", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("images=0", result.stdout)
        self.assertTrue(all((trade / image.name).exists() for image, _ in self.images.values()))

    def test_expired_cold_copies_are_reclaimed_even_if_zookeeper_is_unavailable(self):
        first, payload = self.images[1]
        second, _ = self.images[2]
        self.assertEqual(self.run_archiver("--apply").returncode, 0)
        expired = first.with_suffix(".snapshot.gz")
        recent = second.with_suffix(".snapshot.gz")
        self.assertEqual(gzip.decompress(expired.read_bytes()), payload)
        os.utime(expired, (time.time() - 49 * 3600,) * 2)
        env = {**self.fake_common(), "TEST_ZK_UNAVAILABLE": "1"}
        result = self.run_archiver("--apply", "--retention-hours", "48", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expired_archives=1", result.stdout)
        self.assertIn("images=0", result.stdout)
        self.assertFalse(expired.exists())
        self.assertTrue(first.with_suffix(".properties").exists())
        self.assertTrue(recent.exists())
        pin, _ = self.images[7]
        self.assertTrue(pin.exists())

    def test_scoped_archive_verifies_and_touches_only_the_selected_service(self):
        trade = self.trade_partition("P185")
        env = {**self.fake_common(), "TEST_RECOVERING": "1"}
        result = self.run_archiver("--apply", "--service", "trade", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("images=0", result.stdout)

        result = self.run_archiver("--apply", "--service", "order", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("images=4", result.stdout)
        for seq, (image, payload) in self.images.items():
            if seq < 5:
                self.assertFalse(image.exists())
                self.assertEqual(gzip.decompress(image.with_suffix(".snapshot.gz").read_bytes()), payload)
            else:
                self.assertTrue(image.exists())
            self.assertEqual((trade / image.name).read_bytes(), payload)

    def test_scoped_apply_requires_readiness_configuration(self):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("OTC_ARCHIVE_")}
        result = self.run_archiver("--apply", "--service", "order", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires its original Common voter readiness check", result.stderr)
        self.assertTrue(all(image.exists() for image, _ in self.images.values()))

    def test_missing_voter_or_current_poison_defers_even_with_all_ready(self):
        trade = self.trade_partition("P001")
        env = self.fake_common()
        result = self.run_archiver("--apply", "--service", "trade", env={**env, "TEST_TRADE_LEASES": "A"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Skipped archive", result.stdout)
        with_notice = {**env, "TEST_TRADE_LEASES": "A, B, poison-P001-A"}
        for epoch in (2, 1):
            claim = f"OTC_COMMON_POISONED_PRIMARY_HANDOFF_V1|TradeSvr|P001|{epoch}|A|B|7|digest"
            result = self.run_archiver("--apply", "--service", "trade", env={
                **with_notice, "TEST_POISON_CLAIM": base64.b64encode(claim.encode()).decode(),
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            if epoch == 2:
                self.assertIn("images=0", result.stdout)
                self.assertTrue(all((trade / image.name).exists() for image, _ in self.images.values()))
            else:
                self.assertIn("images=4", result.stdout)

    def test_batch_stops_when_voter_readiness_is_lost_between_images(self):
        archiver = runpy.run_path(str(SCRIPT))
        health = iter((True, True, False))
        result = archiver["archive"](
            self.root, True, 0, time.time() - 3600, False,
            ready=lambda _: next(health),
        )
        self.assertEqual(result[0], 1)
        first, payload = self.images[1]
        self.assertFalse(first.exists())
        self.assertEqual(gzip.decompress(first.with_suffix(".snapshot.gz").read_bytes()), payload)
        self.assertTrue(all(image.exists() for image, _ in list(self.images.values())[1:]))


if __name__ == "__main__":
    unittest.main()

import gzip
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/archive-common-snapshots.py"


class ArchiveCommonSnapshotsTest(unittest.TestCase):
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

    def run_archiver(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), str(self.root), *args],
                              capture_output=True, text=True)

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


if __name__ == "__main__":
    unittest.main()

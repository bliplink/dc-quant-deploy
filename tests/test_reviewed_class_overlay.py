import json
from pathlib import Path
import runpy
import tempfile
import unittest


MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/roll-mac-demo-voter.py"))
CHECK = MODULE["require_exact_class_changes"]
LOAD = MODULE["require_reviewed_class_overlay"]


class ReviewedClassOverlayTest(unittest.TestCase):
    def setUp(self):
        self.name = "classes/com/app/dc/service/state/OrderClientIdempotencyRegistry.class"
        self.shared = "lib/com.app.dc-mac-demo.jar"
        self.old = ["a" * 64 + "  " + self.name, "c" * 64 + "  " + self.shared]
        self.new = ["b" * 64 + "  " + self.name, "c" * 64 + "  " + self.shared]
        self.changes = {self.name: {"before": "a" * 64, "after": "b" * 64}}

    def test_only_the_reviewed_business_class_changes(self):
        CHECK(self.old, list(reversed(self.new)), self.changes)

    def test_shared_library_change_cannot_hide_behind_business_review(self):
        altered = [self.new[0], "d" * 64 + "  " + self.shared]
        with self.assertRaises(RuntimeError):
            CHECK(self.old, altered, self.changes)

    def test_added_deleted_or_duplicate_files_are_rejected(self):
        for altered in [self.new[:1], self.new + ["e" * 64 + "  classes/com/app/dc/Extra.class"],
                        self.new + [self.new[0]]]:
            with self.subTest(altered=altered), self.assertRaises(RuntimeError):
                CHECK(self.old, altered, self.changes)

    def test_both_original_and_new_class_hashes_are_bound(self):
        for before, after in [("d" * 64, "b" * 64), ("a" * 64, "e" * 64)]:
            with self.assertRaises(RuntimeError):
                CHECK(self.old, self.new, {self.name: {"before": before, "after": after}})

    def test_overlay_is_bound_to_service_base_common_and_source(self):
        base, common = "sha256:" + "a" * 64, "c" * 64
        value = {"schema": 1, "service": "OrderSvr", "base_image": base,
                 "image": "sha256:" + "b" * 64, "common_sha256": common,
                 "source_revision": "d" * 40, "classes": self.changes}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "overlay.json"
            path.write_text(json.dumps(value))
            self.assertEqual(LOAD(path, "OrderSvr", base, common), value)
            for key, replacement in [("service", "TradeSvr"), ("base_image", "sha256:" + "f" * 64),
                                     ("common_sha256", "e" * 64), ("source_revision", "unknown")]:
                changed = dict(value, **{key: replacement})
                path.write_text(json.dumps(changed))
                with self.subTest(key=key), self.assertRaises(RuntimeError):
                    LOAD(path, "OrderSvr", base, common)

    def test_dependency_cannot_be_allowlisted_as_a_business_class(self):
        base, common = "sha256:" + "a" * 64, "c" * 64
        value = {"schema": 1, "service": "OrderSvr", "base_image": base,
                 "image": "sha256:" + "b" * 64, "common_sha256": common,
                 "source_revision": "d" * 40,
                 "classes": {self.shared: {"before": "a" * 64, "after": "b" * 64}}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "overlay.json"
            path.write_text(json.dumps(value))
            with self.assertRaises(RuntimeError):
                LOAD(path, "OrderSvr", base, common)


if __name__ == "__main__":
    unittest.main()

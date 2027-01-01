import runpy
import unittest
from pathlib import Path

compare = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/measure-common-retired-io.py'))['compare']


class CommonRetiredIoTest(unittest.TestCase):
    def test_reads_and_storage_are_independent_and_pressure_is_guest_wide(self):
        def sample(n):
            return {name: (str(i), '100', {'rchar': n * 10, 'read_bytes': n, 'syscr': n * 2})
                    for i, name in enumerate(('order_a', 'order_b', 'trade_a', 'trade_b'))}
        result = compare((10, 100, sample(100)), (12, 400100, sample(105)))
        self.assertEqual(result['total'], {'rchar': 200, 'read_bytes': 20, 'syscr': 40})
        self.assertEqual(result['guest_io_full_pct'], 20)

    def test_rejects_replacement_tid_reuse_or_counter_reset(self):
        before = (100, 500, {'order_a': ('42', '900', {'rchar': 52})})
        for tid, started, reads in (('43', '900', 53), ('42', '902', 53), ('42', '900', 51)):
            with self.assertRaises(RuntimeError):
                compare(before, (101, 501, {'order_a': (tid, started, {'rchar': reads})}))
        for end, pressure in ((100, 501), (101, 499)):
            with self.assertRaises(RuntimeError):
                compare(before, (end, pressure, before[2]))

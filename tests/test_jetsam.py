import json
import tempfile
import unittest
from pathlib import Path

from apple_silicon_memory_governor.jetsam import scan_diagnostics, scan_new_system_panics_or_jetsams


class JetsamTests(unittest.TestCase):
    def test_global_report(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'a.ips'
            p.write_text(json.dumps({'reason': 'vm-pageshortage'}))
            self.assertEqual(len(scan_diagnostics(Path(d))), 1)

    def test_process_limit_filtered(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'a.ips'
            p.write_text(json.dumps({'reason': 'per-process-limit', 'process': 'spotlight'}))
            self.assertEqual(scan_diagnostics(Path(d)), [])

    def test_new_report_deduplicates(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'a.panic'
            p.write_text('panic')
            state = {}
            self.assertEqual(len(scan_new_system_panics_or_jetsams(state, Path(d))), 1)
            self.assertEqual(len(scan_new_system_panics_or_jetsams(state, Path(d))), 0)

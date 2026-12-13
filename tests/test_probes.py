import unittest
from unittest.mock import patch
from apple_silicon_memory_governor.probes import compute_wired_projected_gb, probe_ioreg
class ProbeTests(unittest.TestCase):
    def test_formula_idle(self): self.assertAlmostEqual(compute_wired_projected_gb(4.44,69.10,.92,True),72.62,2)
    def test_formula_skew(self): self.assertAlmostEqual(compute_wired_projected_gb(17.65,69.28,53.03,True),69.28,2)
    def test_formula_active(self): self.assertAlmostEqual(compute_wired_projected_gb(67.23,69.34,63.67,True),72.91,1)
    def test_formula_invalid(self): self.assertEqual(compute_wired_projected_gb(3,9,2,False),9)
    @patch('apple_silicon_memory_governor.probes.run_bytes')
    def test_ioreg(self, run):
        run.return_value=b'"Alloc system memory" = 74239102976, "In use system memory" = 966367641'
        self.assertTrue(probe_ioreg()['gpu_valid'])
    @patch('apple_silicon_memory_governor.probes.run_bytes', return_value=b'')
    def test_ioreg_empty(self, _): self.assertIn('gpu_valid', probe_ioreg())

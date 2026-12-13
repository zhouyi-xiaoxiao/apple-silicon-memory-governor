import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.signals import is_protected, pid_alive, verified_lstart


class SignalTests(unittest.TestCase):
    def setUp(self):
        self.cfg = GovernorConfig(state_dir=tempfile.mkdtemp())

    def test_dead_pid(self):
        self.assertFalse(pid_alive(-1))

    def test_current_pid(self):
        self.assertTrue(pid_alive(os.getpid()))

    @patch('apple_silicon_memory_governor.signals._ps', return_value=b'')
    def test_empty_ps_protects(self, _):
        self.assertTrue(is_protected(2, self.cfg))

    @patch('apple_silicon_memory_governor.signals._ps', return_value=b'/bin/bash\n')
    def test_basename_protected(self, _):
        self.assertTrue(is_protected(2, self.cfg))

    @patch('apple_silicon_memory_governor.signals._ps', side_effect=[b'T', b''])
    def test_stopped_fallback(self, _):
        self.assertTrue(verified_lstart(os.getpid(), ''))

    @patch('apple_silicon_memory_governor.signals._ps', return_value=b'')
    def test_missing_identity_unknown(self, _):
        self.assertIsNone(verified_lstart(os.getpid(), 'x'))

    def test_state_dir(self):
        self.assertIsInstance(self.cfg.path('x'), Path)

    def test_default_protected_set(self):
        self.assertIn('ssh', self.cfg.protected_basenames)

    def test_pool_override(self):
        self.assertEqual(GovernorConfig(pool_cap_gb=99).effective_pool_gb, 99)

    def test_environment_path(self):
        self.assertTrue(self.cfg.state_dir)

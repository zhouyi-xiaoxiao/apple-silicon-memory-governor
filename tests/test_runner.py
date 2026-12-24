import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_silicon_memory_governor.admission import Admission
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.runner import inject_lean_mem_cap, run_command

# These tests are about running the command; test_admission covers the decision.
ROOM = Admission(True, 'fits', 1.0, 0.0, 0.0, 1.0, 190.0, 'GREEN')


class RunnerTests(unittest.TestCase):
    def test_cap_injection(self):
        self.assertEqual(inject_lean_mem_cap(['lake', 'lean', 'x'], 100), ['lake', 'lean', '-M', '100', 'x'])

    def test_non_lean_unchanged(self):
        command = ['python', 'x']
        self.assertEqual(inject_lean_mem_cap(command, 4), command)

    def test_run_command(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = GovernorConfig(state_dir=Path(d))
            with patch('apple_silicon_memory_governor.runner.admit', return_value=ROOM):
                self.assertEqual(run_command(['/usr/bin/python3', '-c', 'print(1)'], 1, cfg), 0)

    def test_missing_command(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = GovernorConfig(state_dir=Path(d))
            with patch('apple_silicon_memory_governor.runner.admit', return_value=ROOM):
                self.assertEqual(run_command(['/does/not/exist'], 1, cfg), 127)

    def test_state_lease_removed(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = GovernorConfig(state_dir=Path(d))
            with patch('apple_silicon_memory_governor.runner.admit', return_value=ROOM):
                run_command(['/usr/bin/python3', '-c', 'pass'], 1, cfg)
            self.assertEqual(list(Path(d).glob('lease-*')), [])

    def test_config_path(self):
        self.assertTrue(GovernorConfig().state_dir)

import json, tempfile, unittest
from pathlib import Path
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.state import append_history, atomic_write_json, load_paused_state
from apple_silicon_memory_governor.runner import inject_lean_mem_cap
class StateTests(unittest.TestCase):
    def test_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'x.json'
            self.assertTrue(atomic_write_json(p, {'a': 1}))
            self.assertEqual(p.read_text()[0], '{')
    def test_legacy_upgrade(self):
        with tempfile.TemporaryDirectory() as d:
            c = GovernorConfig(state_dir=d)
            c.path('paused_state.json').write_text('{"7": 12.5}')
            self.assertEqual(load_paused_state(c)[7]['reason'], 'legacy')
    def test_history_row_has_what_the_lines_of_a_small_mac_depend_on(self):
        with tempfile.TemporaryDirectory() as d:
            c = GovernorConfig(state_dir=d)
            append_history(c, {'ts_epoch': 1.0, 'swapins_per_sec': 12.5, 'vm_pressure_level': 2})
            row = json.loads(c.path('telemetry-history.jsonl').read_text())
            self.assertEqual((row.get('swapins_per_sec'), row.get('vm_pressure_level')), (12.5, 2))
    def test_lean_inject(self): self.assertEqual(inject_lean_mem_cap(['lean','x'],9), ['lean','-M','9','x'])
    def test_lean_preserve(self): self.assertEqual(inject_lean_mem_cap(['lean','-M','2','x'],9), ['lean','-M','2','x'])

import unittest
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.policy import GuardController, evaluate_zone

class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = GovernorConfig(physical_memory_gb=128, state_dir='/tmp/asmg-test')
    def metrics(self, seg=0, swap=0, wired=0, valid=True):
        return {'telemetry_valid': valid, 'compressor_segment_pct': seg, 'swap_used_gb': swap, 'wired_projected_gb': wired, 'disk_free_gb': 100}
    def test_green(self): self.assertEqual(evaluate_zone(self.metrics(), self.cfg), 'GREEN')
    def test_yellow_wired(self): self.assertEqual(evaluate_zone(self.metrics(wired=95), self.cfg), 'YELLOW')
    def test_disk_advisory(self): self.assertEqual(evaluate_zone({**self.metrics(), 'disk_free_gb': 1}, self.cfg), 'YELLOW')
    def test_orange(self): self.assertEqual(evaluate_zone(self.metrics(seg=82), self.cfg), 'ORANGE_PAUSE')
    def test_red(self): self.assertEqual(evaluate_zone(self.metrics(seg=90), self.cfg), 'RED_KILL')
    def test_wired_never_red(self): self.assertNotEqual(evaluate_zone(self.metrics(wired=200), self.cfg), 'RED_KILL')
    def test_blackout(self): self.assertEqual(GuardController().step(self.metrics(valid=False), self.cfg)['zone'], 'BLACKOUT')
    def test_unreadable_is_not_green(self): self.assertEqual(evaluate_zone(self.metrics(valid=False), self.cfg), 'BLACKOUT')
    def test_red_streak(self):
        c = GuardController()
        for _ in range(2): c.step(self.metrics(seg=90), self.cfg, now=100)
        self.assertEqual(c.red_streak, 2)
    def test_immediate_red(self): self.assertTrue(GuardController().step(self.metrics(seg=94), self.cfg, now=100)['kill'])
    def test_yellow_evict(self): self.assertTrue(GuardController().step(self.metrics(wired=103), self.cfg, now=100)['evict_requested'])
    def test_resume_hysteresis(self):
        c = GuardController()
        for i in range(3): result = c.step(self.metrics(), self.cfg, now=100+i)
        self.assertFalse(result['resume'])
    def test_cooldown_defaults(self): self.assertEqual(self.cfg.kill_cooldown_sec, 20.0)
    def test_pool(self): self.assertGreater(self.cfg.effective_pool_gb, 0)

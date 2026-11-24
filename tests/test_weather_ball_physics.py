"""Pure-Python regression checks for the life assistant chart toy."""
import importlib.util
from pathlib import Path
import sys
import unittest

path = Path(__file__).resolve().parents[1] / "app_plugins" / "builtin" / "waste_reminder" / "weather_physics.py"
spec = importlib.util.spec_from_file_location("weather_ball_physics_under_test", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
Ball, BallWorld = module.Ball, module.BallWorld


class WeatherBallPhysicsTests(unittest.TestCase):
    def test_charge_increases_initial_speed_to_a_cap_and_points_inward(self):
        world = BallWorld()
        bounds = (0, 0, 300, 180)
        for held in (.05, .5, 1.2, 5):
            self.assertTrue(world.spawn(25, 50, bounds, held_seconds=held))
        tap, partial, full, over = world.balls
        self.assertEqual((tap.vx, tap.vy), (0, 0))
        self.assertTrue(0 < partial.vx < full.vx)
        self.assertTrue(0 < partial.vy < full.vy)
        self.assertEqual((full.vx, full.vy), (over.vx, over.vy))
        self.assertTrue(world.spawn(275, 50, bounds, held_seconds=1.2))
        self.assertEqual((world.balls[-1].vx, world.balls[-1].vy), (-full.vx, full.vy))

    def test_downhill_velocity_increases_after_settling(self):
        world = BallWorld(seed=5)
        bounds = (0, 0, 400, 220)
        slope = [((0, 40), (400, 160))]
        world.balls.append(Ball(90, 65, radius=7))
        speeds = []
        for frame in range(60):
            world.advance(1 / 60, slope, bounds)
            if frame in (8, 30, 52):
                speeds.append(world.balls[0].vx)
        self.assertGreater(speeds[0], 0)
        self.assertGreater(speeds[1], speeds[0] + 15)
        self.assertGreater(speeds[2], speeds[1] + 15)

    def test_flat_surface_still_rests_and_explodes(self):
        world = BallWorld(seed=2)
        world.spawn(120, 15, (0, 0, 300, 180))
        exploded = False
        for _ in range(600):
            world.advance(1 / 60, [((0, 100), (300, 100))], (0, 0, 300, 180))
            exploded |= bool(world.sparks)
        self.assertTrue(exploded)
        self.assertFalse(world.active())


if __name__ == "__main__":
    unittest.main()

from types import SimpleNamespace
import unittest

from backend.evaluate_feedback import allocate, km, replay


class RedistributionTests(unittest.TestCase):
    def setUp(self):
        self.stations = {
            "donor": (10, 8, 37.5, 127.0, [0], [0]),
            "recipient": (10, 0, 37.5, 127.01, [5], [0]),
        }
        self.settings = SimpleNamespace(
            truck_capacity=3, km_budget=10, cost_per_km=2, cost_per_trip=4,
        )

    def test_closed_route_charges_each_leg_and_respects_load_limit(self):
        stock, movement = allocate(self.stations, {"donor": -5, "recipient": 5}, self.settings)
        leg = km(self.stations["donor"][2:4], self.stations["recipient"][2:4])
        self.assertEqual(stock, {"donor": 3, "recipient": 5})
        self.assertEqual(movement["trips"], 2)
        self.assertAlmostEqual(movement["vehicleKm"], 4 * leg)
        self.assertAlmostEqual(movement["cost"], 8 * leg + 8)

        self.settings.km_budget = 1.9 * leg
        stock, movement = allocate(self.stations, {"donor": -5, "recipient": 5}, self.settings)
        self.assertEqual(stock, {"donor": 8, "recipient": 0})
        self.assertEqual(movement["trips"], 0)

    def test_within_step_order_can_change_unserved_counts(self):
        station = {"A": (3, 3, 37.5, 127, [2], [2])}
        stock = {"A": 3}
        self.assertEqual(replay(station, stock, False)["unservedReturns"], 0)
        self.assertEqual(replay(station, stock, True)["unservedReturns"], 2)
        self.assertEqual(stock, {"A": 3})

from contextlib import redirect_stdout
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from backend.evaluate_feedback import allocate, km
from backend.simulate_week import PLAN_STEPS, boundary_priority, diagnose_unserved, load_flows, simulate

try:
    import numpy as np
except ImportError:
    np = None


@unittest.skipIf(np is None, "numpy is required for the weekly replay")
class WeeklyReplayTests(unittest.TestCase):
    def test_risk_priority_can_help_the_needier_station_with_the_same_budget(self):
        stations = {
            "donor": (10, 1, 37.5, 127.0),
            "near": (10, 0, 37.5, 127.001),
            "urgent": (10, 0, 37.5, 127.01),
        }
        requests = {"donor": -1, "near": 1, "urgent": 1}
        settings = SimpleNamespace(truck_capacity=10, km_budget=5, cost_per_km=1, cost_per_trip=0)
        expected = {"donor": 7, "near": .9, "urgent": -5}
        old, _ = allocate(stations, requests, settings)
        new, movement = allocate(stations, requests, settings, priority=boundary_priority(stations, expected))
        self.assertEqual((old["near"], new["urgent"]), (1, 1))
        self.assertEqual(sum(old.values()), sum(new.values()))
        self.assertLessEqual(movement["vehicleKm"], settings.km_budget)
        diagnosis = diagnose_unserved(stations, requests, new, (37.5, 127.004), settings.km_budget, km)
        self.assertEqual(diagnosis["competingRequests"], 1)

    def test_replay_excludes_new_stations_without_training_history(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "flows.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("""CREATE TABLE flows_5m(
                    station_id TEXT, service_date TEXT, minute_of_day INTEGER,
                    rentals INTEGER, returns INTEGER,
                    PRIMARY KEY(station_id, service_date, minute_of_day))""")
                db.execute("INSERT INTO flows_5m VALUES ('A', '2026-06-01', 0, 0, 1)")
                db.executemany("INSERT INTO flows_5m VALUES (?, '2026-10-02', ?, 1, 0)",
                               [(sid, minute) for sid in ("A", "new") for minute in range(0, 1440, 5)])
            db.close()
            data = load_flows([date(2026, 10, 2)], {"A", "new"},
                              {"trainStart": "2026-06-01", "trainEnd": "2026-06-08"}, path)
            self.assertEqual(set(data), {"A"})
            self.assertEqual(len(data["A"]), 288)

    def test_reactive_fill_and_stock_carry_across_midnight(self):
        first = date(2026, 10, 2)
        second = first + timedelta(days=1)
        days = [first, second]
        layout = {"A": (10, 0, 37.5, 127.01), "B": (10, 10, 37.5, 127.0)}
        flows = {day: (np.zeros((288, 2), dtype=int), np.zeros((288, 2), dtype=int))
                 for day in days}
        flows[first][0][0, 0] = 1
        flows[first][0][7, 0] = 2
        flows[second][0][0, 0] = 4
        no_change = {(day, index): np.zeros(2) for day in days for index in PLAN_STEPS}
        forecasts = {"seasonal-mean": no_change, "calendar-lightgbm": no_change}
        settings = SimpleNamespace(truck_capacity=10, km_budget=5, cost_per_km=1, cost_per_trip=0)
        initial = np.array([0, 10])
        with redirect_stdout(StringIO()):
            totals, daily = simulate(np, days, ["A", "B"], layout, initial, flows, forecasts, settings)
        for row in totals:
            self.assertEqual(row["bikesMoved"], 5)
            self.assertEqual(row["unservedRentals"], 2)
            self.assertEqual(row["endingStock"], 5)
        for row in daily:
            self.assertEqual(row["endingStock"], 8 if row["day"] == first.isoformat() else 5)
        self.assertEqual(initial.tolist(), [0, 10])

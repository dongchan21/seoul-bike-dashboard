"""Evaluate frozen forecasts and replay constrained redistribution on historical flows."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime
import json
from math import asin, cos, radians, sin, sqrt
from pathlib import Path

from backend.api import DEFAULT_DB_PATH, DEFAULT_WEATHER_DB_PATH, KST, risk_recommendation
from backend.evaluate_baseline import _station_days
from backend.evaluate_inventory_comparison import fifty_percent
from backend.train_lightgbm import (
    DEFAULT_DB, FEATURE_NAMES, ORIGIN_INDEXES, _imports, _metrics, _read_only,
    _seasonal_predictions, build_datasets,
)
from backend.train_quantile_lightgbm import _codes, _interval_metrics, _write_csv

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ("rentals", "returns")
MODELS = ("calendar-lightgbm-v1", "weather-lightgbm-v1", "demand-quantile-lightgbm-v1")
POLICIES = ("no-move", "seasonal-50", "quantile-50", "quantile-risk")


def groups(np, x, actual):
    yield "all", "all", np.ones(len(actual), dtype=bool)
    hours = x[:, 2] / 2
    for start, end in ((0, 7), (7, 10), (10, 17), (17, 21), (21, 24)):
        yield "kst", f"{start:02d}-{end:02d}", (hours >= start) & (hours < end)
    # Absolute demand for flow and magnitude (either direction) for stock change.
    for low, high in ((0, 1), (1, 3), (3, 5), (5, np.inf)):
        yield "actual-magnitude", f"{low:g}-{high:g}", (abs(actual) >= low) & (abs(actual) < high)
    yield "precipitation", "yes", x[:, 16] == 1
    yield "precipitation", "no", x[:, 16] == 0


def forecast_diagnostics(np, x, test, point, intervals):
    error_rows, delta_rows, interval_rows = [], [], []
    actuals = {target: test[target] for target in TARGETS}
    actuals["stock-change"] = test["returns"] - test["rentals"]
    for forecasts in point.values():
        forecasts["stock-change"] = forecasts["returns"] - forecasts["rentals"]
    for target, actual in actuals.items():
        for dimension, label, mask in groups(np, x, actual):
            if not mask.any():
                continue
            y = actual[mask]
            key = dict(target=target, dimension=dimension, group=label)
            for name, values in point.items():
                predicted = values[target][mask]
                error_rows.append(key | dict(model=name, **_metrics(np, y, predicted),
                                             bias=float((predicted - y).mean())))
            weather = abs(point["weather"][target][mask] - y)
            for reference in ("seasonal", "calendar"):
                previous = abs(point[reference][target][mask] - y)
                delta_rows.append(key | dict(
                    reference=reference, samples=int(mask.sum()),
                    deltaAbsoluteSum=float((weather - previous).sum()),
                    deltaSquaredSum=float((weather ** 2 - previous ** 2).sum()),
                    improvedRate=float((weather < previous).mean()),
                    worsenedRate=float((weather > previous).mean()),
                ))
            if target not in intervals:
                continue
            for name, quantiles in intervals[target].items():
                lower, median, upper = quantiles[:, mask]
                metrics = _interval_metrics(np, y, lower, median, upper)
                interval_rows.append(key | dict(model=name, samples=int(mask.sum()),
                    rawCrossingRate=float(((lower > median) | (median > upper)).mean()),
                    medianMAE=metrics.pop("medianMetrics")["mae"], **metrics))
    return error_rows, delta_rows, interval_rows


def km(left, right):
    lat1, lon1, lat2, lon2 = map(radians, (*left, *right))
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * asin(sqrt(min(1.0, a)))


def allocate(stations, requests, settings, *, distance_fn=km, priority=None):
    """Greedy donor-to-recipient runs with one truck, no external stock."""
    stock = {sid: row[1] for sid, row in stations.items()}
    supply, needs = {}, {}
    for sid, request in requests.items():
        capacity, current, *_ = stations[sid]
        if request < 0:
            supply[sid] = min(-request, current)
        elif request > 0:
            needs[sid] = min(request, max(0, capacity - current))
    # Same fixed depot for every policy: the center of the studied network.
    depot = tuple(sum(row[index] for row in stations.values()) / len(stations) for index in (2, 3))
    position = depot
    moved = trips = 0
    driven = bike_km = 0.0
    while any(supply.values()) and any(needs.values()):
        candidates = []
        for donor, available in supply.items():
            if not available:
                continue
            pickup = stations[donor][2:4]
            approach = distance_fn(position, pickup)
            for recipient, needed in needs.items():
                if not needed:
                    continue
                dropoff = stations[recipient][2:4]
                leg = distance_fn(pickup, dropoff)
                distance = approach + leg
                if driven + distance + distance_fn(dropoff, depot) > settings.km_budget:
                    continue
                quantity = min(available, needed, settings.truck_capacity)
                cost_per_bike = distance / quantity
                risk_rank = priority(donor, recipient, quantity, distance, stock) if priority else 0.0
                candidates.append((risk_rank, cost_per_bike, distance, donor, recipient, quantity, leg))
        if not candidates:
            break
        _, _, distance, donor, recipient, quantity, leg = min(candidates)
        stock[donor] -= quantity
        stock[recipient] += quantity
        supply[donor] -= quantity
        needs[recipient] -= quantity
        position = stations[recipient][2:4]
        driven += distance
        bike_km += quantity * leg
        moved += quantity
        trips += 1
    driven += distance_fn(position, depot)
    return stock, dict(bikesMoved=moved, trips=trips, vehicleKm=driven, bikeKm=bike_km,
                       cost=driven * settings.cost_per_km + trips * settings.cost_per_trip)


def replay(stations, stock, returns_first):
    result = dict(unservedRentals=0, unservedReturns=0, emptyStationSteps=0,
                  fullStationSteps=0, rentalAttempts=0, returnAttempts=0)
    for sid, (capacity, _, _, _, rentals, returns) in stations.items():
        bikes = stock[sid]
        for rental, returned in zip(rentals, returns):
            flow = (("return", returned), ("rental", rental))
            for kind, count in flow if returns_first else reversed(flow):
                if kind == "rental":
                    served = min(count, bikes)
                    bikes -= served
                    result["rentalAttempts"] += count
                    result["unservedRentals"] += count - served
                else:
                    served = min(count, max(0, capacity - bikes))
                    bikes += served
                    result["returnAttempts"] += count
                    result["unservedReturns"] += count - served
            result["emptyStationSteps"] += int(bikes == 0)
            result["fullStationSteps"] += int(bikes >= capacity)
    return result


def simulate(settings, periods, station_map, seasonal, intervals, sample_count):
    snapshots = {}
    with closing(_read_only(settings.inventory_db)) as inventory:
        for slot, run in inventory.execute("SELECT slot, run_id FROM slots"):
            local = datetime.fromisoformat(slot).astimezone(KST)
            index = (local.hour * 60 + local.minute) // 5
            day = local.date().isoformat()
            if (not periods["testStart"] <= day <= periods["testEnd"]
                    or local.minute % 30 or local.second or index not in ORIGIN_INDEXES):
                continue
            rows = inventory.execute(
                """SELECT station_id, rack_count, current_bikes, latitude, longitude
                   FROM observations WHERE run_id=? AND rack_count>0 AND current_bikes>=0
                   AND latitude BETWEEN 37 AND 38 AND longitude BETWEEN 126 AND 128""", (run,))
            snapshots[day, index] = {str(sid): (cap, bikes, lat, lon) for sid, cap, bikes, lat, lon in rows}
    if not snapshots:
        return {"status": "no-overlap", "totals": [], "scenarios": []}
    origin_offsets = {origin: offset for offset, origin in enumerate(ORIGIN_INDEXES)}
    by_day = defaultdict(list)
    for day, index in sorted(snapshots):
        by_day[day].append(index)
    scenarios = defaultdict(dict)
    # Reuse build_datasets' station-day iteration order, with a count check before replay.
    position = 0
    with closing(_read_only(settings.db)) as db:
        for sid, day, rentals, returns in _station_days(db, periods["testStart"], periods["testEnd"]):
            for index in by_day.get(day, ()):
                observation = snapshots[day, index].get(sid)
                if not observation or sid not in station_map:
                    continue
                row = position + origin_offsets[index]
                actual = observation + (rentals[index:index + 6], returns[index:index + 6])
                prediction = {}
                for target, singular in (("rentals", "Rentals"), ("returns", "Returns")):
                    lower, median, upper = intervals[target]["calibrated"][:, row]
                    lower, median, upper = sorted((lower, median, upper))
                    for suffix, value in (("P10", lower), ("30m", median), ("P90", upper)):
                        prediction[f"expected{singular}{suffix}"] = round(float(value), 2)
                capacity, current, *_ = actual
                risk = risk_recommendation(current, capacity, prediction)
                shift = risk["recommendedQuantity"] * (1 if risk["recommendedAction"] == "replenish" else -1)
                baseline = current + seasonal["returns"][row] - seasonal["rentals"][row]
                scenarios[day, index][sid] = (actual, (0, fifty_percent(current, capacity, baseline),
                    fifty_percent(current, capacity, risk["expectedBikes30m"]), shift))
            position += len(ORIGIN_INDEXES)
    if position != sample_count:
        raise ValueError("Flow replay does not align with the evaluation sample")
    rows = []
    totals = defaultdict(lambda: defaultdict(float))
    for (day, origin), scenario in sorted(scenarios.items()):
        stations = {sid: value[0] for sid, value in scenario.items()}
        for index, policy in enumerate(POLICIES):
            stock, movement = allocate(stations, {sid: value[1][index] for sid, value in scenario.items()}, settings)
            for ordering in ("rentals-first", "returns-first"):
                result = replay(stations, stock, ordering == "returns-first") | movement
                rows.append(dict(day=day, kst=f"{origin * 5 // 60:02d}:{origin * 5 % 60:02d}",
                                 policy=policy, ordering=ordering, stations=len(stations), **result))
                for field, value in result.items():
                    totals[policy, ordering][field] += value
    return {"status": "evaluated" if rows else "no-overlap", "origins": len(scenarios),
            "days": sorted({day for day, _ in scenarios}),
            "totals": [dict(policy=p, ordering=o, **values) for (p, o), values in totals.items()],
            "scenarios": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--inventory-db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--weather-db", type=Path, default=DEFAULT_WEATHER_DB_PATH)
    parser.add_argument("--model-root", type=Path, default=ROOT / "models")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports" / "professor-feedback")
    parser.add_argument("--truck-capacity", type=int, default=10)
    parser.add_argument("--km-budget", type=float, default=5)
    parser.add_argument("--cost-per-km", type=float, default=1)
    parser.add_argument("--cost-per-trip", type=float, default=0)
    args = parser.parse_args()
    if args.truck_capacity < 1 or args.km_budget < 0 or min(args.cost_per_km, args.cost_per_trip) < 0:
        parser.error("capacity must be positive and budget/costs nonnegative")
    _, lgb, np = _imports()
    directories = [args.model_root / name for name in MODELS]
    calendar, weather, quantile = [
        json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
        for directory in directories
    ]
    periods = weather["periods"]
    calibration = json.loads((directories[2] / "calibration.json").read_text(encoding="utf-8"))
    if any(metadata["periods"] != periods for metadata in (calendar, quantile, calibration)):
        raise ValueError("Model and calibration periods differ")
    datasets, _, station_map, counts = build_datasets(args.db, splits=periods, weather_db=args.weather_db)
    if any(metadata["stationMapping"] != station_map or metadata["sampleCounts"] != counts
           for metadata in (calendar, weather, quantile)):
        raise ValueError("Source data do not match the saved models")
    test = datasets["test"]
    x = test["X"]
    point = {"seasonal": {t: _seasonal_predictions(np, datasets["train"], t, test) for t in TARGETS}}
    del datasets
    point["zero"] = {t: np.zeros(len(x)) for t in TARGETS}
    for name, directory, features in zip(("calendar", "weather"), directories, (x[:, :len(FEATURE_NAMES)], x)):
        point[name] = {t: np.maximum(0, lgb.Booster(
            model_str=(directory / f"{t}.txt").read_text(encoding="utf-8")
        ).predict(features, num_threads=4)) for t in TARGETS}
    with np.load(directories[2] / "distribution_features.npz") as tables:
        codes = _codes(np, x)
        history = [tables[t][codes] for t in TARGETS]
    quantile_x = np.column_stack((x, *history))
    intervals = {}
    for target, stats in zip(TARGETS, history):
        labels = ("q10", "q50", "q90")
        raw = np.vstack([lgb.Booster(
            model_str=(directories[2] / f"{target}-{label}.txt").read_text(encoding="utf-8")
        ).predict(quantile_x, num_threads=4) for label in labels])
        shifts = [calibration["calibration"][target][label]["additiveShift"] for label in labels]
        intervals[target] = {"historical": stats[:, 2:].T, "raw": np.maximum(0, raw),
                             "calibrated": np.maximum(0, raw + np.asarray(shifts)[:, None])}
    errors, deltas, coverage = forecast_diagnostics(np, x, test, point, intervals)
    simulation = simulate(args, periods, station_map, point["seasonal"], intervals, len(x))
    simulation["settings"] = {key: getattr(args, key) for key in (
        "truck_capacity", "km_budget", "cost_per_km", "cost_per_trip")}
    simulation["assumptions"] = [
        "Independent exact-start historical scenarios; completed flows proxy attempted demand.",
        "Capacity is proxied by rack count. Returns and rentals are replayed in both within-step orders.",
        "One truck, greedy direct loads, depot approach and return counted, straight-line distance.",
        "Transfers are applied upfront; no road travel time, passenger responses or carried-over inventory.",
        "Held-out historical weather inputs; costs are scenario units unless actual coefficients supplied.",
    ]
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in (("errors", errors), ("paired-error-deltas", deltas), ("intervals", coverage),
                       ("simulation-scenarios", simulation["scenarios"])):
        if rows:
            _write_csv(args.output_dir / f"{name}.csv", rows)
    (args.output_dir / "simulation.json").write_text(
        json.dumps({k: v for k, v in simulation.items() if k != "scenarios"}, indent=2), encoding="utf-8")
    (args.output_dir / "evaluation.json").write_text(json.dumps({
        "periods": periods, "testSamples": len(x),
        "overallErrors": [row for row in errors if row["dimension"] == "all"],
        "overallIntervals": [row for row in coverage if row["dimension"] == "all"],
    }, indent=2), encoding="utf-8")
    print(f"Evaluated {len(x):,} forecast samples. Simulation: {simulation['status']}.")


if __name__ == "__main__":
    main()

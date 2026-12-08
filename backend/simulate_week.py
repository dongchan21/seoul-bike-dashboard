"""Replay seven days of recorded Gangnam flows with three stock policies."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
import csv
from datetime import date, datetime, timedelta
from functools import lru_cache
import json
from math import cos, isfinite, pi, sin
from pathlib import Path

from backend.api import DEFAULT_DB_PATH, KST
from backend.evaluate_feedback import allocate, km
from backend.evaluate_inventory_comparison import fifty_percent
from backend.train_lightgbm import DEFAULT_DB, ORIGIN_INDEXES, _commute_type, _imports, _read_only
from backend.train_quantile_lightgbm import _codes

ROOT = Path(__file__).resolve().parents[1]
POLICIES = ("current-stock", "seasonal-mean", "calendar-lightgbm")
POLICY_NAMES = ("현재 재고", "과거 평균", "달력 LightGBM")
PLAN_STEPS = frozenset(ORIGIN_INDEXES)


def reference_layout(inventory_path, start):
    """Use recorded rack counts/locations. Stock is observed only at the exact start."""
    with closing(_read_only(inventory_path)) as db:
        slots = sorted((datetime.fromisoformat(slot).astimezone(KST), run)
                       for slot, run in db.execute("SELECT slot, run_id FROM slots"))
        prior = [pair for pair in slots if pair[0] <= start]
        if not slots:
            raise ValueError("No recorded inventory snapshots for station capacities")
        moment, run = prior[-1] if prior else slots[0]
        rows = db.execute(
            """SELECT station_id,rack_count,current_bikes,latitude,longitude
               FROM observations WHERE run_id=? AND rack_count>0
               AND latitude BETWEEN 37 AND 38 AND longitude BETWEEN 126 AND 128""", (run,))
        layout = {str(sid): (capacity, bikes, latitude, longitude)
                  for sid, capacity, bikes, latitude, longitude in rows}
    return moment, layout


def load_flows(days, candidates, periods, db_path):
    """Select common stations with historical training flows and every replay slot."""
    flows = {}
    expected = [(day.isoformat(), minute) for day in days for minute in range(0, 1440, 5)]
    with closing(_read_only(db_path)) as db:
        for sid in sorted(candidates):
            if db.execute(
                """SELECT 1 FROM flows_5m WHERE station_id=? AND service_date BETWEEN ? AND ? LIMIT 1""",
                (sid, periods["trainStart"], periods["trainEnd"]),
            ).fetchone() is None:
                continue
            rows = db.execute(
                """SELECT service_date,minute_of_day,rentals,returns FROM flows_5m
                   WHERE station_id=? AND service_date BETWEEN ? AND ?
                   ORDER BY service_date,minute_of_day""",
                (sid, days[0].isoformat(), days[-1].isoformat()),
            ).fetchall()
            if len(rows) == len(expected) and all(row[:2] == key for row, key in zip(rows, expected)):
                flows[sid] = [row[2:] for row in rows]
    return flows


def prepare_forecasts(np, days, station_ids, station_map, distributions, models, holidays):
    holiday_calendar = holidays.KR(years={day.year for day in days})
    times = [(day, index) for day in days for index in ORIGIN_INDEXES]
    examples = []
    for day, index in times:
        weekday = day.weekday()
        minute = index * 5
        angle = 2 * pi * day.timetuple().tm_yday / 366
        for sid in station_ids:
            examples.append([
                station_map[sid], weekday, minute // 30, day.month, sin(angle), cos(angle),
                int(weekday >= 5), int(day in holiday_calendar), _commute_type(minute),
            ])
    x = np.asarray(examples, dtype=np.float32)
    codes = _codes(np, x)
    with np.load(distributions) as history:
        # Column zero is the train-only historical mean for station, weekday and 30-minute slot.
        seasonal = history["returns"][codes, 0] - history["rentals"][codes, 0]
    rent, ret = [model.predict(x, num_threads=4).clip(min=0) for model in models]
    return {
        name: dict(zip(times, np.asarray(predictions).reshape(len(times), len(station_ids))))
        for name, predictions in (("seasonal-mean", seasonal), ("calendar-lightgbm", ret - rent))
    }


def step_flows(np, stock, capacity, rental, returned, returns_first):
    """Count unmet demand and carry end-of-step stock to the next step."""
    if returns_first:
        handled_returns = np.minimum(returned, capacity - stock)
        stock = stock + handled_returns
        handled_rentals = np.minimum(rental, stock)
        stock = stock - handled_rentals
    else:
        handled_rentals = np.minimum(rental, stock)
        stock = stock - handled_rentals
        handled_returns = np.minimum(returned, capacity - stock)
        stock = stock + handled_returns
    return stock, int((rental - handled_rentals).sum()), int((returned - handled_returns).sum())


def boundary_priority(stations, expected_stock):
    """Rank moves by predicted boundary relief per kilometre, then by cost per bike."""
    def score(donor, recipient, quantity, travel_km, stock):
        donor_capacity, donor_initial, *_ = stations[donor]
        _, recipient_initial, *_ = stations[recipient]
        expected_return_headroom = donor_capacity - expected_stock[donor] - (stock[donor] - donor_initial)
        expected_recipient = expected_stock[recipient] + stock[recipient] - recipient_initial
        rental_relief = min(quantity, max(0.0, 1 - expected_recipient))
        return_relief = min(quantity, max(0.0, 1 - expected_return_headroom))
        return -(rental_relief + return_relief) / max(travel_km, 0.05)
    return score


def diagnose_unserved(stations, requests, stock_after, depot, km_budget, distance):
    """Classify each wholly unserved request by its initial dispatch options."""
    donors = [sid for sid, request in requests.items() if request < 0 and stations[sid][1] > 0]
    counts = dict(noReceivingRoom=0, noDonor=0, outOfRange=0, competingRequests=0)
    approaches = {sid: distance(depot, stations[sid][2:4]) for sid in donors}
    for sid, request in requests.items():
        capacity, stock, *coords = stations[sid]
        if request <= 0 or stock_after[sid] > stock:
            continue
        if stock >= capacity:
            reason = "noReceivingRoom"
        elif not donors:
            reason = "noDonor"
        else:
            dropoff = tuple(coords)
            back = distance(dropoff, depot)
            reachable = any(
                approaches[donor] + distance(stations[donor][2:4], dropoff) + back <= km_budget
                for donor in donors
            )
            reason = "competingRequests" if reachable else "outOfRange"
        counts[reason] += 1
    return counts


def simulate(np, days, station_ids, layout, initial_stock, flows, forecasts, settings,
             *, routing="distance-per-bike", diagnostics=False, progress=True):
    if routing not in ("distance-per-bike", "boundary-risk"):
        raise ValueError(f"Unknown routing rule: {routing}")
    capacity = np.array([layout[sid][0] for sid in station_ids])
    locations = [layout[sid][2:4] for sid in station_ids]
    depot = tuple(sum(point[index] for point in locations) / len(locations) for index in range(2))
    # All scenarios use the same coordinates and depot, so reuse pair distances.
    distance = lru_cache(maxsize=65536)(km)
    results, daily = [], []
    for order in ("rentals-first", "returns-first"):
        for policy in POLICIES:
            stock = initial_stock.copy()
            totals = defaultdict(float)
            if progress:
                print(f"Replaying {policy}, {order}", flush=True)
            for day in days:
                values = dict.fromkeys((
                    "rentalAttempts", "returnAttempts", "unservedRentals", "unservedReturns",
                    "emptyStationMinutes", "fullStationMinutes", "bikesMoved", "trips", "vehicleKm",
                    "bikeKm", "cost", "dispatchWindows", "shortageRequests", "shortageStationsServed",
                ), 0)
                if diagnostics:
                    values.update(noReceivingRoom=0, noDonor=0, outOfRange=0, competingRequests=0)
                rentals, returns = flows[day]
                for index in range(288):
                    if index in PLAN_STEPS:
                        predicted = stock if policy == "current-stock" else stock + forecasts[policy][day, index]
                        requests = {
                            sid: fifty_percent(int(bikes), int(cap), float(expected))
                            for sid, bikes, cap, expected in zip(station_ids, stock, capacity, predicted)
                        }
                        values["dispatchWindows"] += 1
                        values["shortageRequests"] += sum(request > 0 for request in requests.values())
                        any_shortage = any(request > 0 for request in requests.values())
                        if any_shortage and (diagnostics or any(request < 0 for request in requests.values())):
                            stations = {
                                sid: (int(cap), int(bikes), *coords)
                                for sid, cap, bikes, coords in zip(station_ids, capacity, stock, locations)
                            }
                            priority = None
                            if routing == "boundary-risk":
                                expected_stock = dict(zip(station_ids, predicted))
                                priority = boundary_priority(stations, expected_stock)
                            moved_stock, movement = allocate(
                                stations, requests, settings, distance_fn=distance, priority=priority,
                            )
                            if diagnostics:
                                reasons = diagnose_unserved(
                                    stations, requests, moved_stock, depot, settings.km_budget, distance,
                                )
                                for reason, count in reasons.items():
                                    values[reason] += count
                            updated = np.array([moved_stock[sid] for sid in station_ids])
                            if updated.sum() != stock.sum() or ((updated < 0) | (updated > capacity)).any():
                                raise RuntimeError("Rebalancing violated stock conservation or capacity")
                            values["shortageStationsServed"] += int((updated > stock).sum())
                            stock = updated
                            for key, number in movement.items():
                                values[key] += number
                    incoming_rentals, incoming_returns = rentals[index], returns[index]
                    stock, missing_rentals, missing_returns = step_flows(
                        np, stock, capacity, incoming_rentals, incoming_returns,
                        returns_first=order == "returns-first",
                    )
                    values["rentalAttempts"] += int(incoming_rentals.sum())
                    values["returnAttempts"] += int(incoming_returns.sum())
                    values["unservedRentals"] += missing_rentals
                    values["unservedReturns"] += missing_returns
                    values["emptyStationMinutes"] += 5 * int((stock == 0).sum())
                    values["fullStationMinutes"] += 5 * int((stock == capacity).sum())
                for key, value in values.items():
                    totals[key] += value
                daily.append({"policy": policy, "ordering": order, "day": day.isoformat(),
                              "endingStock": int(stock.sum()), **values})
            results.append({"policy": policy, "ordering": order, "endingStock": int(stock.sum()), **totals})
    return results, daily


def write_summary(path, result):
    lines = [
        "# 강남구 일주일 연속 재배치 시뮬레이션", "",
        f"{result['startDate']}~{result['endDate']} (KST), 대여소 {result['stations']}곳.", "",
        f"시작 재고 {result['initialStockTotal']:,}대. 초기값 방식은 {result['initialStockSource']}이며, "
        f"거치대 수·위치 기준 스냅샷은 {result['layoutSnapshot']}이다.", "",
        f"세 운영안 모두 30분마다 같은 20%·80% 기준과 50% 목표를 사용한다. "
        f"차량 1대, 한 번에 {result['truckCapacity']}대 적재, 판단 시점당 차고지 왕복 직선거리 "
        f"{result['dispatchKmBudget']:g}km로 제한한다. 현재 재고 방식은 판단 시점에 부족하면 보충을 요청한다.", "",
        "아래 두 표의 재고 부족 시간은 5분마다 재고가 0대였던 대여소의 시간을 더한 값이다.", "",
    ]
    for order, title in (("rentals-first", "대여 먼저"), ("returns-first", "반납 먼저")):
        lines += [
            f"## 5분 구간에서 {title} 처리", "",
            "| 운영안 | 부족 시간 합계(대여소·시간) | 미처리 대여 | 미처리 반납 | 이동 자전거 | 운행 거리 | 비용 단위 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for name, row in zip(POLICY_NAMES, (row for row in result["results"] if row["ordering"] == order)):
            lines.append(
                f"| {name} | {row['emptyStationMinutes']/60:,.1f} | {row['unservedRentals']:,.0f} | "
                f"{row['unservedReturns']:,.0f} | {row['bikesMoved']:,.0f} | {row['vehicleKm']:,.2f} km | "
                f"{row['cost']:,.2f} |"
            )
        lines.append("")
    lines += [
        "실제로 완료된 대여·반납 건수를 각 운영안의 가상 시도량으로 사용했다. "
        "재고는 5분 단위로 갱신하며 자정에도 전날 재고를 이어받는다. 차량은 30분 판단 시점에 "
        "이동을 완료한 것으로 가정하며, 00:00에는 학습 모델의 시간 격자에 맞춰 세 운영안 모두 판단을 건너뛴다.", "",
        "보충은 거치대가 비어 있고 다른 대여소에서 공급할 수 있을 때만 가능하다. "
        "경로는 직선거리로 계산하며 차고지 왕복을 포함한다. 비용 계수는 시나리오 설정값이다. "
        "결과는 이 일주일과 시작 재고를 가정한 효과이며, 실제 운영에서 미처리 수요가 얼마나 감소하는지는 관측하지 않았다.", "",
        "```powershell", "cd D:\\졸업프로젝트",
        ".\\.venv\\Scripts\\python.exe -m backend.simulate_week", "```", "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def prepare_week(args):
    holidays, lgb, np = _imports()
    metadata = json.loads((args.model_dir / "metadata.json").read_text(encoding="utf-8"))
    periods = metadata["periods"]
    # Select the final seven held-out days before examining policy outcomes.
    start = args.start or date.fromisoformat(periods["testEnd"]) - timedelta(days=6)
    days = [start + timedelta(days=offset) for offset in range(7)]
    if start < date.fromisoformat(periods["testStart"]) or days[-1] > date.fromisoformat(periods["testEnd"]):
        raise ValueError("All seven days must be in the model's held-out test period")
    start_time = datetime.combine(start, datetime.min.time(), tzinfo=KST)
    timestamp, layout = reference_layout(args.inventory_db, start_time)
    mapping = metadata["stationMapping"]
    historical = json.loads((args.historical_dir / "metadata.json").read_text(encoding="utf-8"))
    if (historical["stationMapping"] != mapping or historical["periods"] != periods
            or historical["distributionFeatureSource"] != "train split only"):
        raise ValueError("Historical mean asset must match the calendar model's training period and station mapping")
    recorded = load_flows(days, layout.keys() & mapping.keys(), periods, args.db)
    station_ids = sorted(recorded)
    if not station_ids:
        raise ValueError("No stations with seven complete days and matching model and capacity records")
    flow_array = np.asarray([recorded[sid] for sid in station_ids], dtype=np.int64)
    flow_array = flow_array.reshape(len(station_ids), len(days), 288, 2)
    flows = {day: (flow_array[:, index, :, 0].T, flow_array[:, index, :, 1].T)
             for index, day in enumerate(days)}
    print(f"Predicting for {len(station_ids)} stations with the same training period.", flush=True)
    models = [lgb.Booster(model_str=(args.model_dir / f"{target}.txt").read_text(encoding="utf-8"))
              for target in ("rentals", "returns")]
    forecasts = prepare_forecasts(
        np, days, station_ids, mapping, args.historical_dir / "distribution_features.npz", models, holidays,
    )
    return np, days, station_ids, layout, timestamp, periods, flows, forecasts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--inventory-db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--model-dir", type=Path, default=ROOT / "models" / "calendar-lightgbm-v1")
    parser.add_argument("--historical-dir", type=Path, default=ROOT / "models" / "demand-quantile-lightgbm-v1")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports" / "weekly-rebalance")
    parser.add_argument("--start", type=date.fromisoformat, help="Start date within the model's held-out period")
    parser.add_argument("--initial-fill", type=float, default=0.5)
    parser.add_argument("--truck-capacity", type=int, default=10)
    parser.add_argument("--km-budget", type=float, default=5)
    parser.add_argument("--cost-per-km", type=float, default=1)
    parser.add_argument("--cost-per-trip", type=float, default=0)
    args = parser.parse_args()
    if (args.truck_capacity < 1 or not 0 <= args.initial_fill <= 1 or any(
        not isfinite(value) or value < 0 for value in (args.km_budget, args.cost_per_km, args.cost_per_trip)
    )):
        parser.error("Initial fill must be in [0, 1], capacity positive and distance/cost nonnegative")
    np, days, station_ids, layout, timestamp, periods, flows, forecasts = prepare_week(args)
    start = days[0]
    observed_start = timestamp == datetime.combine(start, datetime.min.time(), tzinfo=KST)

    def initial_bikes(sid):
        cap, observed, *_ = layout[sid]
        if observed_start and observed is not None:
            return max(0, min(cap, observed))
        return round(cap * args.initial_fill)

    initial_stock = np.asarray([initial_bikes(sid) for sid in station_ids])
    totals, daily = simulate(np, days, station_ids, layout, initial_stock, flows, forecasts, args)
    result = {
        "startDate": start.isoformat(), "endDate": days[-1].isoformat(),
        "trainStart": periods["trainStart"], "trainEnd": periods["trainEnd"],
        "stations": len(station_ids), "stationIds": station_ids,
        "layoutSnapshot": timestamp.isoformat(), "initialStockTotal": int(initial_stock.sum()),
        "initialStockSource": ("동시각 관측 재고(거치대 범위 적용, 누락 시 가정)" if observed_start
                               else f"거치대 수의 {args.initial_fill:.0%}로 가정"),
        "truckCapacity": args.truck_capacity, "dispatchKmBudget": args.km_budget,
        "costPerKm": args.cost_per_km, "costPerTrip": args.cost_per_trip, "results": totals,
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    with (args.output_dir / "daily.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(daily[0]))
        writer.writeheader()
        writer.writerows(daily)
    write_summary(args.output_dir / "SUMMARY.md", result)
    print(f"Completed {len(totals)} scenario runs. Results: {args.output_dir}", flush=True)


if __name__ == "__main__":
    main()

"""Compare inventory settings and routing rules on two nonoverlapping test weeks."""
from __future__ import annotations

import argparse
import csv
from datetime import date, timedelta
from itertools import product
import json
from pathlib import Path
from types import SimpleNamespace

from backend.simulate_week import DEFAULT_DB, DEFAULT_DB_PATH, POLICY_NAMES, POLICIES, ROOT, prepare_week, simulate

FILLS = (0.25, 0.50, 0.75)
BUDGETS = (2.5, 5.0, 7.5)
ROUTES = ("distance-per-bike", "boundary-risk")
REASONS = ("noReceivingRoom", "noDonor", "outOfRange", "competingRequests")
NAMES = dict(zip(POLICIES, POLICY_NAMES))


def unmet(row):
    return row["unservedRentals"] + row["unservedReturns"]


def validate(results, initial_total, budget):
    attempts = {(row["rentalAttempts"], row["returnAttempts"]) for row in results}
    if len(attempts) != 1:
        raise RuntimeError("Policies must see the same historical demand")
    for row in results:
        ending = initial_total + row["returnAttempts"] - row["unservedReturns"]
        ending -= row["rentalAttempts"] - row["unservedRentals"]
        unserved = row["shortageRequests"] - row["shortageStationsServed"]
        if (row["endingStock"] != ending
                or sum(row[key] for key in REASONS) != unserved
                or row["vehicleKm"] > budget * row["dispatchWindows"] + 1e-8):
            raise RuntimeError(f"Scenario accounting failed: {row}")


def differences(rows):
    matched = {}
    for row in rows:
        key = tuple(row[name] for name in ("start", "fill", "kmBudget", "policy", "ordering"))
        matched.setdefault(key, {})[row["routing"]] = row
    pairs = []
    for key, routes in matched.items():
        old, new = (routes[name] for name in ROUTES)
        pairs.append(dict(zip(("start", "fill", "kmBudget", "policy", "ordering"), key)) | {
            "deltaRentals": new["unservedRentals"] - old["unservedRentals"],
            "deltaReturns": new["unservedReturns"] - old["unservedReturns"],
            "deltaUnmet": unmet(new) - unmet(old),
            "deltaEmptyHours": (new["emptyStationMinutes"] - old["emptyStationMinutes"]) / 60,
            "deltaKm": new["vehicleKm"] - old["vehicleKm"],
        })
    return pairs


def write_report(path, rows, pairs):
    baseline = [row for row in rows if row["routing"] == ROUTES[0]]
    base_center = [row for row in baseline if row["fill"] == .5 and row["kmBudget"] == 5]
    wins = sum(row["deltaUnmet"] < 0 for row in pairs)
    both = sum(row["deltaUnmet"] < 0 and row["deltaKm"] <= 1e-8 for row in pairs)
    same = sum(row["deltaUnmet"] == 0 for row in pairs)
    settings = {}
    for row in baseline:
        key = tuple(row[name] for name in ("start", "fill", "kmBudget", "ordering"))
        settings.setdefault(key, {})[row["policy"]] = row
    prediction_wins = sum(unmet(group["calendar-lightgbm"]) < unmet(group["current-stock"])
                          for group in settings.values())
    prediction_ties = sum(unmet(group["calendar-lightgbm"]) == unmet(group["current-stock"])
                          for group in settings.values())
    reasons = {key: sum(row[key] for row in base_center) for key in REASONS}
    unmatched = sum(reasons.values())
    requested = sum(row["shortageRequests"] for row in base_center)
    dates = ", ".join(sorted({f"{row['start']}~{row['end']}" for row in rows}))
    lines = [
        "# 따릉이 재배치 추가 실험과 최종 발표 정리", "",
        f"테스트 구간의 연속된 두 주({dates})를 각각 재생했다. "
        "초기 거치율 25·50·75%, 판단 시점별 거리 한도 2.5·5·7.5 km, "
        "대여·반납 순서 두 가지에 세 가지 재고 판단 방식과 두 배차 규칙을 적용했다.", "",
        "기존 배차는 이동 거리 대비 옮기는 대수가 큰 조합을 우선한다. 변경 배차는 예상 재고와 "
        "예상 빈자리에서 1대 또는 1자리까지의 부족분을 얼마나 해소하는지를 거리로 나눠 우선한다. "
        "재고 판단 기준, 차량 한 대, 적재 한도 10대와 차고지 왕복 기준은 동일하다.", "",
        f"- 기존 배차에서 달력 LightGBM은 같은 조건의 현재 재고 방식보다 "
        f"미처리 합계가 {len(settings)}개 중 {prediction_wins}개에서 적었고, "
        f"{prediction_ties}개에서 같았다.",
        f"- 배차 우선순위 변경으로 미처리 합계가 줄어든 경우는 {len(pairs)}쌍 중 {wins}쌍이고, "
        f"{same}쌍에서 같았다. 미처리가 줄면서 실제 운행 거리도 늘지 않은 경우는 {both}쌍이었다.",
        "- 대여·반납을 같은 가중치로 합산했다. 같은 거리 한도가 주어져도 실제 운행 거리는 달라질 수 있으므로 두 지표를 함께 비교했다.", "",
        "## 조건별 재현성", "",
        "| 시작 거치율 | 거리 한도 | LightGBM이 현재 재고보다 미처리가 적은 조건 | 새 배차로 미처리가 줄고 거리도 늘지 않은 조건 |",
        "| ---: | ---: | ---: | ---: |",
    ]
    for fill, km in product(FILLS, BUDGETS):
        subset = [value for key, value in settings.items() if key[1:3] == (fill, km)]
        matched = [row for row in pairs if row["fill"] == fill and row["kmBudget"] == km]
        lower = sum(unmet(g["calendar-lightgbm"]) < unmet(g["current-stock"]) for g in subset)
        better = sum(row["deltaUnmet"] < 0 and row["deltaKm"] <= 1e-8 for row in matched)
        lines.append(f"| {fill:.0%} | {km:g} km | {lower}/{len(subset)} | {better}/{len(matched)} |")
    lines += [
        "", "## 기본 설정의 세부 비교", "",
        "초기 거치율 50%, 거리 한도 5km, 대여 먼저 처리한 예시다. 전체 처리 순서는 CSV에 있다.", "",
        "| 주 시작일 | 재고 판단 | 배차 규칙 | 미처리 대여 | 미처리 반납 | 0대 누적 대여소·시간 | 운행 거리 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        if row["fill"] == .5 and row["kmBudget"] == 5 and row["ordering"] == "rentals-first":
            label = "거리/대수" if row["routing"] == ROUTES[0] else "부족 완화/거리"
            lines.append(
                f"| {row['start']} | {NAMES[row['policy']]} | {label} | "
                f"{row['unservedRentals']:,.0f} | {row['unservedReturns']:,.0f} | "
                f"{row['emptyStationMinutes']/60:,.1f} | {row['vehicleKm']:,.2f} km |"
            )
    lines += ["", "## 보충 제약 분석", "",
              f"기존 배차 기본 설정에서 보충 요청 {requested:,.0f}건 중 "
              f"{unmatched:,.0f}건({unmatched/requested:.1%})은 해당 판단 시점에 한 대도 받지 못했다. "
              "같은 대여소가 여러 시점에 요청하면 각각 집계한다.", ""]
    labels = ("도착 대여소 빈자리 없음", "수거 가능한 대여소 없음",
              "단독 왕복으로도 거리 한도를 초과", "단독으로는 가능했으나 다른 요청과 함께 배정되지 않음")
    for key, label in zip(REASONS, labels):
        lines.append(f"- {label} {reasons[key]:,.0f}건({reasons[key]/unmatched:.1%})")
    lines += [
        "", "이 집계는 보충 요청을 실제 배차가 얼마나 소화했는지 보여준다. "
        "다른 요청과 함께 배정되지 않은 경우는 차량 거리·공급 재고·배차 순서가 함께 영향을 줄 수 있다.", "",
        "## 발표에서 구분할 내용", "",
        "- 실제 재고에서 부족 경보를 비교한 실험과, 주어진 재배치 규칙으로 이동했을 때의 시뮬레이션은 서로 다른 평가다.",
        "- 시작 재고는 가정값이고 완료된 대여·반납을 시도량으로 사용했다. 거치대 수를 수용량으로 보고 "
        "차고지 왕복 직선거리를 계산했다. 이동은 판단 시점에 반영했다.",
        "- 이 결과는 두 주의 조건별 비교다. 실제 품절·반납 실패 감소율이나 도로 운행 비용을 나타내려면 운영 자료가 필요하다.", "",
        "실행 명령은 `python -m backend.evaluate_rebalance_sensitivity`이다. "
        "전체 결과는 `scenarios.csv`, 규칙별 차이는 `routing-deltas.csv`에 있다.", "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--inventory-db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--model-dir", type=Path, default=ROOT / "models" / "calendar-lightgbm-v1")
    parser.add_argument("--historical-dir", type=Path, default=ROOT / "models" / "demand-quantile-lightgbm-v1")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports" / "rebalance-final")
    args = parser.parse_args()
    args.truck_capacity, args.cost_per_km, args.cost_per_trip = 10, 1, 0
    meta = json.loads((args.model_dir / "metadata.json").read_text(encoding="utf-8"))
    test_end = date.fromisoformat(meta["periods"]["testEnd"])
    rows = []
    for offset in (6, 13):
        args.start = test_end - timedelta(days=offset)
        np, days, station_ids, layout, timestamp, _, flows, forecasts = prepare_week(args)
        for fill, budget in product(FILLS, BUDGETS):
            initial = np.asarray([round(layout[sid][0] * fill) for sid in station_ids])
            settings = SimpleNamespace(truck_capacity=args.truck_capacity, km_budget=budget,
                                       cost_per_km=args.cost_per_km, cost_per_trip=args.cost_per_trip)
            print(f"{days[0]}: fill={fill:.0%}, budget={budget:g} km", flush=True)
            parameters = dict(start=days[0].isoformat(), end=days[-1].isoformat(),
                              stations=len(station_ids), layoutSnapshot=timestamp.isoformat(),
                              fill=fill, initialBikes=int(initial.sum()), kmBudget=budget)
            for route in ROUTES:
                totals, _ = simulate(np, days, station_ids, layout, initial, flows, forecasts,
                                     settings, routing=route, diagnostics=True, progress=False)
                validate(totals, int(initial.sum()), budget)
                rows.extend(parameters | {"routing": route} | row for row in totals)
    pairs = differences(rows)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for filename, records in (("scenarios.csv", rows), ("routing-deltas.csv", pairs)):
        with (args.output_dir / filename).open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(records[0]))
            writer.writeheader()
            writer.writerows(records)
    write_report(args.output_dir / "SUMMARY.md", rows, pairs)
    print(f"Completed {len(rows)} scenarios and {len(pairs)} paired comparisons.", flush=True)


if __name__ == "__main__":
    main()

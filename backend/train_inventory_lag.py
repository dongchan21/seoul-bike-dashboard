"""Train a 30-minute inventory model from recent 5/10/30-minute snapshots."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INVENTORY_DB = ROOT / "data" / "inventory" / "inventory.sqlite3"
DEFAULT_PREDICTION_DB = ROOT / "data" / "gangnam" / "gangnam.sqlite3"
DEFAULT_MODEL_DIR = ROOT / "models" / "inventory-lag-lightgbm-v1"
DEFAULT_REPORT_DIR = ROOT / "reports" / "inventory-lag-readiness"
OFFSETS = (-30, -10, -5, 0, 30)
FEATURE_NAMES = (
    "stationId", "weekday", "minuteOfDay", "currentBikes", "occupancyRatio",
    "bikes5mAgo", "bikes10mAgo", "bikes30mAgo", "change5m", "change10m", "change30m",
)


def _read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=60
    )
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=60000")
    return connection


def _parse_slot(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def inspect_inventory(
    inventory_db: Path,
    *,
    minimum_days: int = 14,
    minimum_origins: int = 200,
) -> dict:
    """Count exact lag/target windows without loading observation rows."""
    with closing(_read_only(inventory_db)) as db:
        rows = db.execute(
            """
            SELECT s.slot, s.run_id, count(o.station_id)
            FROM slots s
            LEFT JOIN observations o ON o.run_id=s.run_id
            GROUP BY s.slot, s.run_id
            ORDER BY s.slot
            """
        ).fetchall()

    slots = {_parse_slot(str(slot)): (str(run_id), int(count)) for slot, run_id, count in rows}
    origins = [
        moment for moment in slots
        if all(moment + timedelta(minutes=offset) in slots for offset in OFFSETS)
    ]
    origins.sort()
    per_day = Counter(moment.date().isoformat() for moment in origins)
    complete_days = sorted(per_day)
    ready = len(complete_days) >= minimum_days and len(origins) >= minimum_origins
    reasons = []
    if len(complete_days) < minimum_days:
        reasons.append(f"연속 표본 날짜 {len(complete_days)}일 / 최소 {minimum_days}일")
    if len(origins) < minimum_origins:
        reasons.append(f"학습 가능한 기준 시점 {len(origins)}개 / 최소 {minimum_origins}개")

    return {
        "status": "ready" if ready else "collecting",
        "readyToTrain": ready,
        "requirements": {
            "minimumDistinctDays": minimum_days,
            "minimumOriginSlots": minimum_origins,
            "requiredOffsetsMinutes": list(OFFSETS),
        },
        "inventory": {
            "firstSlot": min(slots).isoformat() if slots else None,
            "lastSlot": max(slots).isoformat() if slots else None,
            "totalSlots": len(slots),
            "eligibleOriginSlots": len(origins),
            "distinctEligibleDays": len(complete_days),
            "eligibleOriginsByUtcDate": dict(sorted(per_day.items())),
            "minimumStationRowsPerEligibleWindow": min(
                (min(slots[o + timedelta(minutes=x)][1] for x in OFFSETS) for o in origins),
                default=0,
            ),
        },
        "reasons": reasons,
        "nextAction": (
            "학습 명령을 실행할 수 있습니다."
            if ready
            else "5분 수집을 계속 실행한 뒤 이 준비도 검사를 다시 실행하세요."
        ),
    }


def write_report(result: dict, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "readiness.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    inventory = result["inventory"]
    reasons = "\n".join(f"- {reason}" for reason in result["reasons"]) or "- 기준 충족"
    summary = f"""# 최근 재고 변화 모델 준비도

- 상태: **{result['status']}**
- 전체 수집 시점: {inventory['totalSlots']:,}개
- 정확한 시차 조건을 만족한 기준 시점: {inventory['eligibleOriginSlots']:,}개
- 해당 날짜 수: {inventory['distinctEligibleDays']:,}일
- 확인 범위: {inventory['firstSlot']} ~ {inventory['lastSlot']}

## 판정 근거

{reasons}

각 표본은 동일 대여소의 `30분 전`, `10분 전`, `5분 전`, `현재`, `30분 후` 재고가 모두 있어야 합니다.
현재 재고와 최근 변화량을 입력값으로 사용하고, 30분 후 실제 재고를 정답으로 사용합니다.

## 다음 조치

{result['nextAction']}
"""
    (output_dir / "SUMMARY.md").write_text(summary, encoding="utf-8")


def _eligible_origins(db: sqlite3.Connection) -> tuple[list[datetime], dict[datetime, str]]:
    slot_runs = {
        _parse_slot(str(slot)): str(run_id)
        for slot, run_id in db.execute("SELECT slot, run_id FROM slots ORDER BY slot")
    }
    origins = sorted(
        moment for moment in slot_runs
        if all(moment + timedelta(minutes=x) in slot_runs for x in OFFSETS)
    )
    return origins, slot_runs


def _target_stations(prediction_db: Path) -> set[str]:
    with closing(_read_only(prediction_db)) as db:
        return {
            str(row[0])
            for row in db.execute("SELECT DISTINCT station_id FROM baseline_5m")
        }


def _load_samples(inventory_db: Path, prediction_db: Path):
    """Return dense feature rows for stations common to every required snapshot."""
    target_stations = _target_stations(prediction_db)
    if not target_stations:
        raise ValueError("prediction database has no baseline station IDs")
    with closing(_read_only(inventory_db)) as db:
        origins, slot_runs = _eligible_origins(db)
        required_runs = sorted({slot_runs[o + timedelta(minutes=x)] for o in origins for x in OFFSETS})
        observations: dict[str, dict[str, tuple[int, int]]] = {}
        stations = sorted(target_stations)
        station_marks = ",".join("?" for _ in stations)
        for start in range(0, len(required_runs), 500):
            chunk = required_runs[start:start + 500]
            run_marks = ",".join("?" for _ in chunk)
            for run_id, station_id, capacity, bikes in db.execute(
                f"""SELECT run_id, station_id, rack_count, current_bikes
                    FROM observations
                    WHERE run_id IN ({run_marks}) AND station_id IN ({station_marks})""",
                chunk + stations,
            ):
                observations.setdefault(str(run_id), {})[str(station_id)] = (int(capacity), int(bikes))

    station_ids = sorted(
        target_stations & {station for values in observations.values() for station in values}
    )
    station_map = {station: index for index, station in enumerate(station_ids)}
    rows = []
    for origin in origins:
        snapshots = {
            offset: observations.get(slot_runs[origin + timedelta(minutes=offset)], {})
            for offset in OFFSETS
        }
        common = set.intersection(*(set(snapshot) for snapshot in snapshots.values()))
        local = origin.astimezone(timezone(timedelta(hours=9)))
        for station in common:
            capacity, current = snapshots[0][station]
            b5 = snapshots[-5][station][1]
            b10 = snapshots[-10][station][1]
            b30 = snapshots[-30][station][1]
            future = snapshots[30][station][1]
            features = [
                station_map[station], local.weekday(), local.hour * 60 + local.minute,
                current, current / capacity if capacity else 0.0,
                b5, b10, b30, current - b5, current - b10, current - b30,
            ]
            rows.append((origin.date().isoformat(), station, features, float(future), float(current)))
    return rows, station_map


def _metrics(actual, predicted) -> dict:
    import numpy as np
    errors = np.asarray(predicted) - np.asarray(actual)
    return {
        "samples": int(len(errors)),
        "mae": float(np.mean(np.abs(errors))),
        "rmse": float(np.sqrt(np.mean(errors ** 2))),
        "bias": float(np.mean(errors)),
    }


def train_model(
    inventory_db: Path, prediction_db: Path, model_dir: Path, report_dir: Path
) -> dict:
    try:
        import lightgbm as lgb
        import numpy as np
    except ImportError as exc:
        raise RuntimeError(
            "ML dependencies are missing; install backend/requirements-ml.txt"
        ) from exc

    rows, station_map = _load_samples(inventory_db, prediction_db)
    days = sorted({row[0] for row in rows})
    train_end = max(1, int(len(days) * 0.7))
    validation_end = max(train_end + 1, int(len(days) * 0.85))
    validation_end = min(validation_end, len(days) - 1)
    day_split = {
        day: "train" if index < train_end else "validation" if index < validation_end else "test"
        for index, day in enumerate(days)
    }
    partitions = {}
    for name in ("train", "validation", "test"):
        selected = [row for row in rows if day_split[row[0]] == name]
        partitions[name] = (
            np.asarray([row[2] for row in selected], dtype=float),
            np.asarray([row[3] for row in selected], dtype=float),
            np.asarray([row[4] for row in selected], dtype=float),
        )
    if any(len(partitions[name][1]) == 0 for name in partitions):
        raise ValueError("time split produced an empty partition; collect more distinct dates")

    train_x, train_y, _ = partitions["train"]
    valid_x, valid_y, _ = partitions["validation"]
    model = lgb.LGBMRegressor(
        objective="regression_l1", n_estimators=500, learning_rate=0.04,
        num_leaves=31, min_child_samples=40, random_state=42, verbosity=-1,
    )
    model.fit(
        train_x, train_y,
        categorical_feature=[0, 1],
        eval_set=[(valid_x, valid_y)],
        callbacks=[lgb.early_stopping(40, verbose=False)],
    )
    metrics = []
    for split, (features, actual, current) in partitions.items():
        predicted = np.maximum(0.0, model.predict(features))
        metrics.append({"split": split, "model": "inventory-lag-lightgbm", **_metrics(actual, predicted)})
        metrics.append({"split": split, "model": "zero-change", **_metrics(actual, current)})

    model_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    model.booster_.save_model(str(model_dir / "model.txt"))
    result = {
        "status": "trained",
        "modelVersion": "inventory-lag-lightgbm-v1",
        "features": list(FEATURE_NAMES),
        "categoricalFeatures": ["stationId", "weekday"],
        "stationCount": len(station_map),
        "sampleCount": len(rows),
        "periods": {
            "train": [days[0], days[train_end - 1]],
            "validation": [days[train_end], days[validation_end - 1]],
            "test": [days[validation_end], days[-1]],
        },
        "bestIteration": int(model.best_iteration_),
        "metrics": metrics,
        "comparators": ["zero-change"],
        "limitations": [
            "Continuous collection over only a small number of dates may not represent seasons or holidays.",
            "The first version compares against persistence; seasonal-mean comparison remains in the separate inventory evaluation report.",
        ],
    }
    (model_dir / "metadata.json").write_text(
        json.dumps(result | {"stationMapping": station_map}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (report_dir / "evaluation.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory-db", type=Path, default=DEFAULT_INVENTORY_DB)
    parser.add_argument("--prediction-db", type=Path, default=DEFAULT_PREDICTION_DB)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_REPORT_DIR)
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    parser.add_argument("--minimum-days", type=int, default=14)
    parser.add_argument("--minimum-origins", type=int, default=200)
    parser.add_argument("--readiness-only", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = inspect_inventory(
        args.inventory_db,
        minimum_days=args.minimum_days,
        minimum_origins=args.minimum_origins,
    )
    write_report(result, args.output_dir)
    if result["readyToTrain"] and not args.readiness_only:
        result = train_model(
            args.inventory_db, args.prediction_db, args.model_dir, args.output_dir
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(result, ensure_ascii=False, indent=2))
    # Data insufficiency is an expected collection state, not a program failure.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

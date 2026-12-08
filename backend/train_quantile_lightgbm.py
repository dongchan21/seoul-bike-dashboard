"""Train calibrated rental/return quantile models for risk-aware rebalancing."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from backend.prepare_gangnam_year import DEFAULT_DB
from backend.train_lightgbm import (
    CATEGORICAL_FEATURES,
    FEATURE_NAMES,
    WEATHER_CATEGORICAL_FEATURES,
    WEATHER_FEATURE_NAMES,
    _imports,
    _load_weather,
    _metrics,
    build_datasets,
)


ROOT = Path(__file__).resolve().parents[1]
MODEL_VERSION = "demand-quantile-lightgbm-v1"
DEFAULT_WEATHER_DB = ROOT / "data" / "weather" / "weather.sqlite3"
DEFAULT_MODEL_DIR = ROOT / "models" / MODEL_VERSION
DEFAULT_REPORT_DIR = ROOT / "reports" / MODEL_VERSION
QUANTILES = (0.1, 0.5, 0.9)
STAT_NAMES = ("mean", "std", "q10", "q50", "q90")
DIST_FEATURE_NAMES = tuple(
    f"historical{target.title()}{stat.title()}"
    for target in ("rentals", "returns")
    for stat in STAT_NAMES
)


def _codes(np, x):
    return (
        x[:, 0].astype(np.int64) * 7 * 48
        + x[:, 1].astype(np.int64) * 48
        + x[:, 2].astype(np.int64)
    )


def _distribution_table(np, codes, values, size: int):
    """Create train-only station/weekday/30-minute-slot distribution statistics."""
    fallback = np.asarray(
        [values.mean(), values.std(), *np.quantile(values, QUANTILES)], dtype=np.float32
    )
    table = np.repeat(fallback[None, :], size, axis=0)
    order = np.argsort(codes, kind="stable")
    sorted_codes = codes[order]
    sorted_values = values[order]
    boundaries = np.flatnonzero(np.diff(sorted_codes)) + 1
    starts = np.r_[0, boundaries]
    ends = np.r_[boundaries, len(order)]
    for start, end in zip(starts, ends):
        group = sorted_values[start:end]
        table[sorted_codes[start], :] = (
            group.mean(), group.std(), *np.quantile(group, QUANTILES)
        )
    return table


def add_distribution_features(datasets):
    """Append distributions learned exclusively from the chronological train split."""
    _holidays, _lgb, np = _imports()
    maximum_code = max(int(_codes(np, data["X"]).max()) for data in datasets.values()) + 1
    train_codes = _codes(np, datasets["train"]["X"])
    tables = {
        target: _distribution_table(
            np, train_codes, datasets["train"][target], maximum_code
        )
        for target in ("rentals", "returns")
    }
    for data in datasets.values():
        codes = _codes(np, data["X"])
        additions = np.hstack([tables[target][codes] for target in ("rentals", "returns")])
        data["X"] = np.hstack((data["X"], additions.astype(np.float32, copy=False)))
    return tables


def _train_one(lgb, train, validation, target, alpha, feature_names, categorical, rounds, early):
    train_set = lgb.Dataset(
        train["X"], label=train[target], feature_name=list(feature_names),
        categorical_feature=list(categorical), free_raw_data=False,
    )
    validation_set = lgb.Dataset(
        validation["X"], label=validation[target], reference=train_set,
        feature_name=list(feature_names), categorical_feature=list(categorical),
        free_raw_data=False,
    )
    return lgb.train(
        {
            "objective": "quantile", "alpha": alpha, "metric": "quantile",
            "learning_rate": 0.05, "num_leaves": 31, "min_data_in_leaf": 100,
            "feature_fraction": 0.9, "bagging_fraction": 0.9, "bagging_freq": 1,
            "lambda_l2": 1.0, "max_bin": 127, "force_col_wise": True,
            "seed": 42, "verbosity": -1,
        },
        train_set, num_boost_round=rounds, valid_sets=[validation_set],
        valid_names=["validation"],
        callbacks=[lgb.early_stopping(early, verbose=False), lgb.log_evaluation(50)],
    )


def _pinball(np, actual, predicted, alpha):
    error = actual - predicted
    return float(np.mean(np.maximum(alpha * error, (alpha - 1) * error)))


def _interval_metrics(np, actual, lower, median, upper):
    ordered = np.sort(np.vstack((lower, median, upper)), axis=0)
    lower, median, upper = ordered
    inside = (actual >= lower) & (actual <= upper)
    return {
        "coverage80": round(float(inside.mean()), 6),
        "targetCoverage": 0.8,
        "averageWidth": round(float((upper - lower).mean()), 6),
        "belowIntervalRate": round(float((actual < lower).mean()), 6),
        "aboveIntervalRate": round(float((actual > upper).mean()), 6),
        "pinballQ10": round(_pinball(np, actual, lower, 0.1), 6),
        "pinballQ50": round(_pinball(np, actual, median, 0.5), 6),
        "pinballQ90": round(_pinball(np, actual, upper, 0.9), 6),
        "medianMetrics": _metrics(np, actual, median),
    }


def _write_csv(path: Path, rows: list[dict]):
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def train_and_evaluate(
    db_path: Path,
    weather_db: Path,
    model_dir: Path,
    report_dir: Path,
    *,
    rounds: int = 250,
    early_stopping: int = 30,
):
    _holidays, lgb, np = _imports()
    datasets, periods, station_map, counts = build_datasets(db_path, weather_db=weather_db)
    distribution_tables = add_distribution_features(datasets)
    feature_names = FEATURE_NAMES + WEATHER_FEATURE_NAMES + DIST_FEATURE_NAMES
    categorical = CATEGORICAL_FEATURES + WEATHER_CATEGORICAL_FEATURES
    model_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        model_dir / "distribution_features.npz",
        rentals=distribution_tables["rentals"],
        returns=distribution_tables["returns"],
    )

    models = {}
    for target in ("rentals", "returns"):
        for alpha in QUANTILES:
            label = f"q{int(alpha * 100):02d}"
            print(f"Training {target} {label} on {counts['train']:,} samples...", flush=True)
            model = _train_one(
                lgb, datasets["train"], datasets["validation"], target, alpha,
                feature_names, categorical, rounds, early_stopping,
            )
            models[(target, alpha)] = model
            model.save_model(str(model_dir / f"{target}-{label}.txt"))

    evaluations = []
    flat_rows = []
    for split in ("validation", "test"):
        data = datasets[split]
        for target, stat_offset in (("rentals", 0), ("returns", 5)):
            empirical = tuple(data["X"][:, -(10 - stat_offset) + index] for index in (2, 3, 4))
            machine = tuple(
                np.maximum(0.0, models[(target, alpha)].predict(
                    data["X"], num_iteration=models[(target, alpha)].best_iteration
                ))
                for alpha in QUANTILES
            )
            for name, predictions in (("historical-distribution", empirical), (MODEL_VERSION, machine)):
                metrics = _interval_metrics(np, data[target], *predictions)
                evaluations.append({
                    "split": split, "model": name, "target": f"{target}30m", **metrics
                })
                flat_rows.append({
                    "split": split, "model": name, "target": f"{target}30m",
                    "coverage80": metrics["coverage80"], "averageWidth": metrics["averageWidth"],
                    "pinballQ10": metrics["pinballQ10"], "pinballQ50": metrics["pinballQ50"],
                    "pinballQ90": metrics["pinballQ90"],
                    "medianMAE": metrics["medianMetrics"]["mae"],
                    "medianRMSE": metrics["medianMetrics"]["rmse"],
                })

    result = {
        "modelVersion": MODEL_VERSION,
        "sourceDatabase": str(db_path.resolve()),
        "weatherDatabase": str(weather_db.resolve()),
        "periods": periods,
        "sampleCounts": counts,
        "stationCount": len(station_map),
        "features": list(feature_names),
        "distributionFeatureSource": "train split only",
        "quantiles": list(QUANTILES),
        "nominalIntervalCoverage": 0.8,
        "bestIterations": {
            f"{target}-q{int(alpha * 100):02d}": model.best_iteration
            for (target, alpha), model in models.items()
        },
        "evaluations": evaluations,
        "riskUse": {
            "shortageConservativeDemand": "rentals q90 - returns q10",
            "returnFailureConservativeFlow": "returns q90 - rentals q10",
            "note": "Combine these flows with current inventory at API inference time; do not infer historical stockout without historical inventory.",
        },
        "limitations": [
            "Historical distributions are target encodings learned from the train period only.",
            "ERA5 reanalysis is used offline; production inference must use forecast weather.",
            "The 10th and 90th quantile models are independently trained and are sorted at evaluation time if they cross.",
        ],
    }
    (report_dir / "evaluation.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (model_dir / "metadata.json").write_text(
        json.dumps(result | {"stationMapping": station_map}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _write_csv(report_dir / "overall.csv", flat_rows)
    return result


def export_inference_assets(
    db_path: Path,
    weather_db: Path,
    model_dir: Path,
) -> dict:
    """Export train-only lookup tables and validation quantile calibration shifts."""
    _holidays, lgb, np = _imports()
    datasets, periods, station_map, counts = build_datasets(db_path, weather_db=weather_db)
    tables = add_distribution_features(datasets)
    model_dir.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        model_dir / "distribution_features.npz",
        rentals=tables["rentals"],
        returns=tables["returns"],
    )
    export_weather_climatology(np, weather_db, model_dir / "weather_climatology.json")
    calibration = {}
    validation = datasets["validation"]
    for target in ("rentals", "returns"):
        calibration[target] = {}
        for alpha in QUANTILES:
            label = f"q{int(alpha * 100):02d}"
            model_path = model_dir / f"{target}-{label}.txt"
            if not model_path.is_file():
                raise FileNotFoundError(model_path)
            model = lgb.Booster(model_str=model_path.read_text(encoding="utf-8"))
            predicted = model.predict(validation["X"], num_iteration=model.best_iteration)
            residual = validation[target] - predicted
            shift = float(np.quantile(residual, alpha, method="higher"))
            calibrated = np.maximum(0.0, predicted + shift)
            calibration[target][label] = {
                "additiveShift": round(shift, 8),
                "validationBelowRate": round(float((validation[target] < calibrated).mean()), 6),
                "validationAtOrBelowRate": round(float((validation[target] <= calibrated).mean()), 6),
            }
    result = {
        "modelVersion": MODEL_VERSION,
        "periods": periods,
        "sampleCounts": counts,
        "stationCount": len(station_map),
        "calibrationMethod": "validation residual empirical quantile additive shift",
        "calibration": calibration,
    }
    (model_dir / "calibration.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def export_weather_climatology(np, weather_db: Path, output_path: Path) -> dict:
    grouped_weather = {}
    for (service_date, hour), values in _load_weather(weather_db).items():
        key = f"{int(service_date[5:7]):02d}-{hour:02d}"
        grouped_weather.setdefault(key, []).append(values)
    climatology = {}
    for key, rows in grouped_weather.items():
        averages = np.nanmean(np.asarray(rows, dtype=float), axis=0)
        climatology[key] = [
            *[round(float(value), 6) for value in averages[:6]],
            int(round(float(averages[6]))),
            int(float(averages[7]) >= 0.5),
        ]
    output_path.write_text(
        json.dumps(climatology, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return climatology


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--weather-db", type=Path, default=DEFAULT_WEATHER_DB)
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    parser.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR)
    parser.add_argument("--rounds", type=int, default=250)
    parser.add_argument("--early-stopping", type=int, default=30)
    parser.add_argument("--export-assets-only", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.export_assets_only:
        result = export_inference_assets(args.db, args.weather_db, args.model_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    result = train_and_evaluate(
        args.db, args.weather_db, args.model_dir, args.report_dir,
        rounds=args.rounds, early_stopping=args.early_stopping,
    )
    print(json.dumps({
        "modelVersion": result["modelVersion"], "periods": result["periods"],
        "sampleCounts": result["sampleCounts"],
        "test": [row for row in result["evaluations"] if row["split"] == "test"],
        "reportDir": str(args.report_dir.resolve()),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

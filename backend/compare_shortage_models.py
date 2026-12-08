"""Train CatBoost and Poisson regression, then compare real-stock shortage alerts."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
from math import ceil, cos, pi, sin
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.api import DEFAULT_DB_PATH, DEFAULT_WEATHER_DB_PATH, KST, quantile_predictions
from backend.evaluate_inventory import _binary_result, _read_only
from backend.train_lightgbm import (
    CATEGORICAL_FEATURES, DEFAULT_DB, FEATURE_NAMES, ORIGIN_INDEXES,
    WEATHER_CATEGORICAL_FEATURES, WEATHER_FEATURE_NAMES, _commute_type,
    _imports, _metrics, _seasonal_predictions, build_datasets,
)

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ("rentals", "returns")
FEATURES = FEATURE_NAMES + WEATHER_FEATURE_NAMES
CATEGORICAL = CATEGORICAL_FEATURES + WEATHER_CATEGORICAL_FEATURES
CAT_COLUMNS = [FEATURES.index(name) for name in CATEGORICAL]


def cat_pool(features, labels=None):
    import pandas as pd
    from catboost import Pool

    frame = pd.DataFrame({
        name: features[:, index].astype("int32") if name in CATEGORICAL else features[:, index]
        for index, name in enumerate(FEATURES)
    })
    return Pool(frame, label=labels, cat_features=list(CATEGORICAL), thread_count=4)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def dump_json(path, result):
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def flow_metrics(np, actual, predicted):
    return {
        **{target: _metrics(np, actual[target], predicted[target]) for target in TARGETS},
        "netChange": _metrics(np, actual["returns"] - actual["rentals"],
                              predicted["returns"] - predicted["rentals"]),
    }


def load_snapshots(path, station_map, cutoff):
    with closing(_read_only(path)) as db:
        slots = {datetime.fromisoformat(slot).astimezone(KST): run
                 for slot, run in db.execute("SELECT slot,run_id FROM slots")}
        for origin, run in sorted(slots.items()):
            minute = origin.hour * 60 + origin.minute
            if (origin.date().isoformat() <= cutoff or origin.second
                    or minute % 30 or minute // 5 not in ORIGIN_INDEXES):
                continue
            future_run = slots.get(origin + timedelta(minutes=30))
            if future_run is None:
                continue
            for sid, current, future in db.execute(
                """SELECT a.station_id,a.current_bikes,b.current_bikes
                   FROM observations a JOIN observations b ON a.station_id=b.station_id
                   WHERE a.run_id=? AND b.run_id=? ORDER BY a.station_id""", (run, future_run)
            ):
                if sid in station_map and min(current, future) >= 0:
                    yield origin, sid, current, future


def snapshot_features(np, holidays, rows, station_map, climatology):
    holidays_kr = holidays.KR(years={origin.year for origin, *_ in rows})
    features = []
    for origin, sid, *_ in rows:
        minute = origin.hour * 60 + origin.minute
        day = origin.date()
        angle = 2 * pi * day.timetuple().tm_yday / 366
        weather = climatology[f"{origin.month:02d}-{origin.hour:02d}"]
        features.append([
            station_map[sid], day.weekday(), minute // 30, day.month, sin(angle), cos(angle),
            int(day.weekday() >= 5), int(day in holidays_kr), _commute_type(minute),
            *weather[:6], round(weather[6]), int(weather[7] >= 0.5),
        ])
    return np.asarray(features, dtype=np.float32)


def compare_alerts(np, rows, scores, alert_fraction):
    from sklearn.metrics import average_precision_score

    actual = np.array([future == 0 for _, _, _, future in rows])
    origin_slices = {}
    for index, (origin, *_rest) in enumerate(rows):
        origin_slices.setdefault(origin, []).append(index)

    def counts(selected):
        return _binary_result({
            "truePositive": int((actual & selected).sum()),
            "falsePositive": int((~actual & selected).sum()),
            "falseNegative": int((actual & ~selected).sum()),
            "trueNegative": int((~actual & ~selected).sum()),
        }) | {"alerts": int(selected.sum())}

    result = {}
    for name, score in scores.items():
        selected = np.zeros(len(rows), dtype=bool)
        for indexes in origin_slices.values():
            # Station IDs are already ordered, which makes ties reproducible.
            ordered = np.asarray(indexes)[np.argsort(-score[indexes], kind="stable")]
            selected[ordered[:ceil(len(ordered) * alert_fraction)]] = True
        result[name] = {
            "averagePrecision": float(average_precision_score(actual, score)) if actual.any() else None,
            "sameAlertBudget": counts(selected),
            "zeroStockThreshold": counts(score >= 0),
        }
    return {
        "samples": len(rows), "emptyCases": int(actual.sum()), "origins": len(origin_slices),
        "datesKst": sorted({origin.date().isoformat() for origin in origin_slices}),
        "alertFractionPerOrigin": alert_fraction, "models": result,
    }


def main():
    import joblib
    from catboost import CatBoostRegressor
    from sklearn.linear_model import PoissonRegressor
    from sklearn.preprocessing import OneHotEncoder, StandardScaler
    from scipy.sparse import csr_matrix, hstack

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--weather-db", type=Path, default=DEFAULT_WEATHER_DB_PATH)
    parser.add_argument("--inventory-db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--model-root", type=Path, default=ROOT / "models")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports" / "shortage-models")
    parser.add_argument("--rounds", type=int, default=150)
    parser.add_argument("--alert-fraction", type=float, default=0.10)
    args = parser.parse_args()
    if args.rounds < 1 or not 0 < args.alert_fraction <= 1:
        parser.error("rounds must be positive and alert fraction must be in (0, 1]")
    holidays, lgb, np = _imports()
    calendar_dir, weather_dir, quantile_dir = (args.model_root / name for name in (
        "calendar-lightgbm-v1", "weather-lightgbm-v1", "demand-quantile-lightgbm-v1"))
    metadata = [read_json(p / "metadata.json") for p in (calendar_dir, weather_dir, quantile_dir)]
    periods = metadata[1]["periods"]
    if any(item["periods"] != periods for item in metadata):
        raise ValueError("Saved models must use the same periods")
    print("Reading chronological demand splits.", flush=True)
    datasets, _, mapping, counts = build_datasets(args.db, splits=periods, weather_db=args.weather_db)
    if any(item["stationMapping"] != mapping or item["sampleCounts"] != counts for item in metadata):
        raise ValueError("Training input does not match the saved models")
    train, valid, test = (datasets[name] for name in ("train", "validation", "test"))
    float_columns = [index for index in range(len(FEATURES)) if index not in CAT_COLUMNS]
    # Keep the one-hot matrix sparse at training scale.
    encoder = OneHotEncoder(handle_unknown="ignore", dtype=np.float32).fit(train["X"][:, CAT_COLUMNS])
    scaler = StandardScaler().fit(train["X"][:, float_columns])

    def glm_features(x):
        return hstack((encoder.transform(x[:, CAT_COLUMNS]),
                       csr_matrix(scaler.transform(x[:, float_columns]))), format="csr")

    glm_train = glm_features(train["X"])
    glm_test = glm_features(test["X"])
    glm, cat, lightgbm = {}, {}, {}
    out = {name: {} for name in ("seasonal", "calendar-lightgbm", "weather-lightgbm", "catboost", "poisson-glm")}
    for target in TARGETS:
        out["seasonal"][target] = _seasonal_predictions(np, train, target, test)
        for name, directory, width in (
            ("calendar-lightgbm", calendar_dir, len(FEATURE_NAMES)),
            ("weather-lightgbm", weather_dir, len(FEATURES)),
        ):
            model = lgb.Booster(model_str=(directory / f"{target}.txt").read_text(encoding="utf-8"))
            lightgbm[name, target] = model
            out[name][target] = model.predict(test["X"][:, :width], num_threads=4).clip(min=0)
        print(f"Training CatBoost for {target}.", flush=True)
        cat[target] = CatBoostRegressor(
            loss_function="Poisson", eval_metric="Poisson", iterations=args.rounds, depth=6,
            learning_rate=0.08, random_seed=42, thread_count=4, allow_writing_files=False,
        )
        cat[target].fit(cat_pool(train["X"], train[target]),
                        eval_set=cat_pool(valid["X"], valid[target]),
                        early_stopping_rounds=20, verbose=25)
        out["catboost"][target] = cat[target].predict(
            cat_pool(test["X"]), prediction_type="Exponent", thread_count=4,
        )
        print(f"Training Poisson regression for {target}.", flush=True)
        glm[target] = PoissonRegressor(alpha=0.001, max_iter=300, tol=1e-5).fit(glm_train, train[target])
        out["poisson-glm"][target] = glm[target].predict(glm_test)
    del glm_train, glm_test

    for model_name, models in (("weather-catboost-v1", cat), ("weather-poisson-v1", glm)):
        destination = args.model_root / model_name
        destination.mkdir(parents=True, exist_ok=True)
        if models is cat:
            with TemporaryDirectory() as temp:
                for target, model in models.items():
                    source = Path(temp) / f"{target}.cbm"
                    model.save_model(str(source))
                    (destination / source.name).write_bytes(source.read_bytes())
        else:
            joblib.dump({"encoder": encoder, "scaler": scaler, "models": glm,
                         "categoricalColumns": CAT_COLUMNS, "numericColumns": float_columns},
                        destination / "models.joblib")
        dump_json(destination / "metadata.json", {
            "modelVersion": model_name, "periods": periods, "features": list(FEATURES),
            "stationMapping": mapping, "sampleCounts": counts,
        })

    args.output_dir.mkdir(parents=True, exist_ok=True)
    dump_json(args.output_dir / "flow-metrics.json", {
        "periods": periods, "samples": counts["test"],
        "weatherInput": "historical reanalysis",
        "catboostTrees": {target: model.tree_count_ for target, model in cat.items()},
        "poissonIterations": {target: model.n_iter_ for target, model in glm.items()},
        "models": {name: flow_metrics(np, test, data) for name, data in out.items()},
    })
    # The existing API climatology was built through the held-out demand period.
    # Use only inventory snapshots after that period for the operational comparison.
    cutoff = periods["testEnd"]
    climatology = read_json(quantile_dir / "weather_climatology.json")
    rows = list(load_snapshots(args.inventory_db, mapping, cutoff))
    quantile = {}
    for origin in dict.fromkeys(row[0] for row in rows):
        quantile[origin] = quantile_predictions(origin, model_dir=quantile_dir, weather_db=args.weather_db)
    rows = [row for row in rows if row[1] in quantile[row[0]]]
    if not rows:
        dump_json(args.output_dir / "shortage-metrics.json", {"status": "no-common-snapshots", "cutoff": cutoff})
        return
    x = snapshot_features(np, holidays, rows, mapping, climatology)
    now = np.asarray([current for _, _, current, _ in rows], dtype=float)
    forecasts = {"persistence": now, "seasonal": now + (
        _seasonal_predictions(np, train, "returns", {"X": x})
        - _seasonal_predictions(np, train, "rentals", {"X": x})
    )}
    for name, width in (("calendar-lightgbm", len(FEATURE_NAMES)), ("weather-lightgbm", len(FEATURES))):
        rent, ret = [lightgbm[name, t].predict(x[:, :width], num_threads=4).clip(min=0) for t in TARGETS]
        forecasts[name] = now + ret - rent
    pool = cat_pool(x)
    rent, ret = [cat[t].predict(pool, prediction_type="Exponent", thread_count=4) for t in TARGETS]
    forecasts["catboost"] = now + ret - rent
    encoded = glm_features(x)
    forecasts["poisson-glm"] = now + glm["returns"].predict(encoded) - glm["rentals"].predict(encoded)
    quantile_rows = [quantile[origin][sid] for origin, sid, *_ in rows]
    forecasts["quantile-lightgbm-central"] = now + np.asarray([
        item["expectedReturns30m"] - item["expectedRentals30m"] for item in quantile_rows])
    result = compare_alerts(np, rows, {name: -values for name, values in forecasts.items()}, args.alert_fraction)
    dump_json(args.output_dir / "shortage-metrics.json", result | {
        "cutoffExclusiveKst": cutoff, "label": "exact 30-minute endpoint stock equals zero",
        "weatherInput": "same historical month-hour climatology for weather models",
        "interpretation": "Exploratory retrospective snapshot comparison; no live intervention",
    })
    print(f"Compared shortage alerts on {len(rows):,} observations.", flush=True)


if __name__ == "__main__":
    main()

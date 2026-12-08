"""Read-only API for the collected Seoul bike inventory."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
from math import ceil, cos, pi, sin
import os
from pathlib import Path
import sqlite3

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "data" / "inventory" / "inventory.sqlite3"
DEFAULT_PREDICTION_DB_PATH = ROOT / "data" / "gangnam" / "gangnam.sqlite3"
DEFAULT_QUANTILE_MODEL_DIR = ROOT / "models" / "demand-quantile-lightgbm-v1"
DEFAULT_WEATHER_DB_PATH = ROOT / "data" / "weather" / "weather.sqlite3"
MODEL_VERSION = "seasonal-mean-v1"
RISK_MODEL_VERSION = "demand-quantile-lightgbm-v1"
KST = timezone(timedelta(hours=9))


def database_path() -> Path:
    return Path(os.getenv("INVENTORY_DB_PATH", DEFAULT_DB_PATH)).resolve()


def prediction_database_path() -> Path:
    return Path(os.getenv("PREDICTION_DB_PATH", DEFAULT_PREDICTION_DB_PATH)).resolve()


def quantile_model_directory() -> Path:
    return Path(os.getenv("QUANTILE_MODEL_DIR", DEFAULT_QUANTILE_MODEL_DIR)).resolve()


def weather_database_path() -> Path:
    return Path(os.getenv("WEATHER_DB_PATH", DEFAULT_WEATHER_DB_PATH)).resolve()


def quantile_model_status(path: Path | None = None) -> dict | None:
    selected = path or quantile_model_directory()
    metadata_path = selected / "metadata.json"
    calibration_path = selected / "calibration.json"
    assets_path = selected / "distribution_features.npz"
    weather_path = selected / "weather_climatology.json"
    if not all(item.is_file() for item in (metadata_path, calibration_path, assets_path, weather_path)):
        return None
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    return {
        "modelVersion": metadata.get("modelVersion", RISK_MODEL_VERSION),
        "trainingStart": metadata["periods"]["trainStart"],
        "trainingEnd": metadata["periods"]["trainEnd"],
        "trainingRows": metadata["sampleCounts"]["train"],
        "stationCount": metadata["stationCount"],
        "horizonMinutes": 30,
        "predictionResolutionMinutes": 30,
        "method": "calibrated-q10-q50-q90-lightgbm",
        "weatherSource": "historical-month-hour-climatology",
    }


@contextmanager
def read_connection(path: Path | None = None):
    selected = path or database_path()
    if not selected.is_file():
        raise FileNotFoundError(selected)
    connection = sqlite3.connect(
        f"{selected.as_uri()}?mode=ro",
        uri=True,
        timeout=5,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    try:
        yield connection
    finally:
        connection.close()


def prediction_model_status(path: Path | None = None) -> dict | None:
    selected = path or prediction_database_path()
    if not selected.is_file():
        return None
    with read_connection(selected) as db:
        row = db.execute(
            """SELECT model_version, trained_at, training_start, training_end,
                      training_rows, station_count
               FROM baseline_models WHERE model_version=?""",
            (MODEL_VERSION,),
        ).fetchone()
    if row is None:
        return None
    return {
        "modelVersion": row["model_version"],
        "trainedAt": row["trained_at"],
        "trainingStart": row["training_start"],
        "trainingEnd": row["training_end"],
        "trainingRows": row["training_rows"],
        "stationCount": row["station_count"],
        "horizonMinutes": 30,
        "method": "station-weekday-5minute-mean",
    }


def baseline_predictions(as_of: datetime, path: Path | None = None) -> dict[str, dict]:
    selected = path or prediction_database_path()
    if not selected.is_file():
        return {}
    moment = as_of.astimezone(KST) if as_of.tzinfo else as_of.replace(tzinfo=KST)
    slot = moment.replace(minute=(moment.minute // 5) * 5, second=0, microsecond=0)
    requested = [slot + timedelta(minutes=offset) for offset in range(0, 30, 5)]
    values = ",".join("(?,?)" for _ in requested)
    params: list[int | str] = []
    for item in requested:
        params.extend([item.weekday(), item.hour * 60 + item.minute])
    params.append(MODEL_VERSION)
    with read_connection(selected) as db:
        rows = db.execute(
            f"""WITH requested(weekday, minute_of_day) AS (VALUES {values})
                SELECT b.station_id, m.district, m.address,
                       sum(b.expected_rentals) AS rentals,
                       sum(b.expected_returns) AS returns,
                       count(*) AS slot_count
                FROM baseline_5m b
                JOIN requested r ON r.weekday=b.weekday
                                AND r.minute_of_day=b.minute_of_day
                LEFT JOIN station_master m ON m.station_id=b.station_id
                WHERE b.model_version=?
                GROUP BY b.station_id, m.district, m.address
                HAVING count(*)=6""",
            params,
        ).fetchall()
    return {
        row["station_id"]: {
            "district": row["district"],
            "address": row["address"],
            "expectedRentals30m": round(float(row["rentals"]), 2),
            "expectedReturns30m": round(float(row["returns"]), 2),
            "predictionAsOf": slot.isoformat(),
            "modelVersion": MODEL_VERSION,
        }
        for row in rows
    }


@lru_cache(maxsize=2)
def _quantile_assets(model_dir_text: str, weather_db_text: str):
    try:
        import holidays
        import lightgbm as lgb
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("quantile model dependencies are not installed") from exc

    model_dir = Path(model_dir_text)
    metadata = json.loads((model_dir / "metadata.json").read_text(encoding="utf-8"))
    calibration = json.loads((model_dir / "calibration.json").read_text(encoding="utf-8"))
    distributions_file = np.load(model_dir / "distribution_features.npz")
    distributions = {
        "rentals": distributions_file["rentals"],
        "returns": distributions_file["returns"],
    }
    models = {}
    for target in ("rentals", "returns"):
        for label in ("q10", "q50", "q90"):
            # model_str avoids LightGBM's Windows Unicode-path limitation.
            text = (model_dir / f"{target}-{label}.txt").read_text(encoding="utf-8")
            models[(target, label)] = lgb.Booster(model_str=text)

    saved_weather = json.loads(
        (model_dir / "weather_climatology.json").read_text(encoding="utf-8")
    )
    weather_rows = {
        tuple(int(value) for value in key.split("-")): tuple(row)
        for key, row in saved_weather.items()
    }
    return np, holidays, metadata, calibration, distributions, models, weather_rows


def quantile_predictions(
    as_of: datetime,
    model_dir: Path | None = None,
    weather_db: Path | None = None,
) -> dict[str, dict]:
    selected_model = model_dir or quantile_model_directory()
    selected_weather = weather_db or weather_database_path()
    if quantile_model_status(selected_model) is None:
        return {}
    np, holidays, metadata, calibration, distributions, models, weather_rows = _quantile_assets(
        str(selected_model.resolve()), str(selected_weather.resolve())
    )
    moment = as_of.astimezone(KST) if as_of.tzinfo else as_of.replace(tzinfo=KST)
    slot = moment.replace(minute=(moment.minute // 30) * 30, second=0, microsecond=0)
    station_map = metadata["stationMapping"]
    korean_holidays = holidays.KR(years=[slot.year])
    minute = slot.hour * 60 + slot.minute
    origin_slot = minute // 30
    day_angle = 2 * pi * slot.timetuple().tm_yday / 366
    commute = 1 if 420 <= minute < 600 else 2 if 1020 <= minute < 1260 else 0
    weather = weather_rows.get((slot.month, slot.hour))
    if weather is None:
        weather = (float("nan"),) * 6 + (-1.0, -1.0)
    else:
        weather = (*weather[:6], round(weather[6]), int(weather[7] >= 0.5))

    station_ids = []
    feature_rows = []
    for station_id, station_code_value in station_map.items():
        station_code = int(station_code_value)
        distribution_code = station_code * 7 * 48 + slot.weekday() * 48 + origin_slot
        if distribution_code >= len(distributions["rentals"]):
            continue
        feature_rows.append([
            station_code, slot.weekday(), origin_slot, slot.month,
            sin(day_angle), cos(day_angle), int(slot.weekday() >= 5),
            int(slot.date() in korean_holidays), commute,
            *weather,
            *distributions["rentals"][distribution_code],
            *distributions["returns"][distribution_code],
        ])
        station_ids.append(station_id)
    if not feature_rows:
        return {}
    features = np.asarray(feature_rows, dtype=np.float32)
    predictions_by_target = {}
    for target in ("rentals", "returns"):
        values = []
        for label in ("q10", "q50", "q90"):
            raw = models[(target, label)].predict(features)
            shift = float(calibration["calibration"][target][label]["additiveShift"])
            values.append(np.maximum(0.0, raw + shift))
        predictions_by_target[target] = np.sort(np.vstack(values), axis=0)

    output = {}
    for index, station_id in enumerate(station_ids):
        predicted = {
            target: predictions_by_target[target][:, index]
            for target in ("rentals", "returns")
        }
        output[station_id] = {
            "expectedRentalsP10": round(predicted["rentals"][0], 2),
            "expectedRentals30m": round(predicted["rentals"][1], 2),
            "expectedRentalsP90": round(predicted["rentals"][2], 2),
            "expectedReturnsP10": round(predicted["returns"][0], 2),
            "expectedReturns30m": round(predicted["returns"][1], 2),
            "expectedReturnsP90": round(predicted["returns"][2], 2),
            "predictionAsOf": slot.isoformat(),
            "modelVersion": RISK_MODEL_VERSION,
            "weatherSource": "historical-month-hour-climatology",
            "predictionResolutionMinutes": 30,
        }
    return output


def risk_recommendation(current: int, capacity: int, prediction: dict) -> dict:
    central = current + prediction["expectedReturns30m"] - prediction["expectedRentals30m"]
    lower = current + prediction["expectedReturnsP10"] - prediction["expectedRentalsP90"]
    upper = current + prediction["expectedReturnsP90"] - prediction["expectedRentalsP10"]
    low_threshold, high_threshold = capacity * 0.2, capacity * 0.8
    replenish = max(0.0, low_threshold - lower)
    collect = max(0.0, upper - high_threshold) if capacity > 0 else 0.0
    if replenish >= collect and replenish > 0:
        status, action, quantity = "shortage", "replenish", ceil(replenish)
        risk_level = "critical" if lower <= 0 else "high"
    elif collect > 0:
        status, action, quantity = "surplus", "collect", ceil(collect)
        risk_level = "critical" if upper >= capacity else "high"
    else:
        status, action, quantity, risk_level = "normal", "none", 0, "low"
    target = capacity * 0.5
    legacy_quantity = (
        max(0, ceil(target - central)) if central <= low_threshold
        else max(0, ceil(central - target)) if capacity > 0 and central >= high_threshold
        else 0
    )
    return {
        "expectedBikes30m": round(central, 2),
        "expectedBikesLow": round(lower, 2),
        "expectedBikesHigh": round(upper, 2),
        "forecastStatus": status,
        "riskLevel": risk_level,
        "recommendedAction": action,
        "recommendedQuantity": quantity,
        "legacyRecommendedQuantity": legacy_quantity,
        "recommendationMethod": "quantile-risk-band-20-80",
    }


def inventory_status(
    path: Path | None = None,
    prediction_path: Path | None = None,
    *,
    now: datetime | None = None,
) -> dict:
    checked_at = now or datetime.now(timezone.utc)
    checked_slot = checked_at.astimezone(timezone.utc).replace(
        minute=(checked_at.minute // 5) * 5, second=0, microsecond=0
    )
    coverage_start = checked_slot - timedelta(minutes=5 * 287)
    with read_connection(path) as db:
        latest = db.execute(
            """
            SELECT r.id, r.slot, r.started_at, r.finished_at, r.row_count
            FROM runs r JOIN slots s ON s.run_id = r.id
            ORDER BY s.slot DESC LIMIT 1
            """
        ).fetchone()
        recent = db.execute(
            "SELECT status, error, started_at FROM runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        successful_slots_24h = db.execute(
            "SELECT count(*) FROM slots WHERE slot BETWEEN ? AND ?",
            (coverage_start.isoformat(), checked_slot.isoformat()),
        ).fetchone()[0]
    if latest is None:
        raise LookupError("no_successful_collection")
    slot = datetime.fromisoformat(latest["slot"])
    age_seconds = max(0, int((checked_at - slot).total_seconds()))
    expected_slots_24h = 288
    coverage_24h = successful_slots_24h / expected_slots_24h
    data_quality = (
        "delayed" if age_seconds > 600
        else "incomplete" if coverage_24h < 0.95
        else "normal"
    )
    result = {
        "runId": latest["id"],
        "slot": latest["slot"],
        "startedAt": latest["started_at"],
        "finishedAt": latest["finished_at"],
        "stationCount": latest["row_count"],
        "ageSeconds": age_seconds,
        "dataQuality": data_quality,
        "collectionCoverage24h": round(coverage_24h, 4),
        "successfulSlots24h": successful_slots_24h,
        "expectedSlots24h": expected_slots_24h,
        "lastRunStatus": recent["status"] if recent else None,
        "lastRunError": recent["error"] if recent else None,
    }
    selected_prediction = prediction_path if prediction_path is not None else (
        prediction_database_path() if path is None else None
    )
    result["predictionModel"] = (
        prediction_model_status(selected_prediction) if selected_prediction else None
    )
    result["riskModel"] = quantile_model_status() if path is None else None
    return result


def latest_stations(
    path: Path | None = None,
    prediction_path: Path | None = None,
    as_of: datetime | None = None,
    quantile_path: Path | None = None,
    weather_path: Path | None = None,
) -> list[dict]:
    with read_connection(path) as db:
        rows = db.execute(
            """
            SELECT station_id, name, rack_count, current_bikes, shared,
                   latitude, longitude, fetched_at, slot
            FROM latest_inventory
            ORDER BY station_id
            """
        ).fetchall()
    selected_prediction = prediction_path if prediction_path is not None else (
        prediction_database_path() if path is None else None
    )
    prediction_time = as_of or datetime.fromisoformat(rows[0]["slot"]) if rows else None
    predictions = (
        baseline_predictions(prediction_time, selected_prediction)
        if prediction_time is not None and selected_prediction is not None
        else {}
    )
    risk_predictions = (
        quantile_predictions(
            prediction_time,
            quantile_path or quantile_model_directory(),
            weather_path or weather_database_path(),
        )
        if prediction_time is not None and (path is None or quantile_path is not None)
        else {}
    )
    result = []
    for row in rows:
        station = {
            "stationId": row["station_id"],
            "stationName": row["name"],
            "capacity": row["rack_count"],
            "currentBikes": row["current_bikes"],
            "occupancyRate": row["shared"],
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "fetchedAt": row["fetched_at"],
            "slot": row["slot"],
        }
        capacity = max(0, row["rack_count"])
        prediction = predictions.get(row["station_id"])
        if prediction is None:
            station.update(
                {
                    "predictionAvailable": False,
                    "district": None,
                    "address": None,
                    "expectedRentals30m": None,
                    "expectedReturns30m": None,
                    "expectedBikes30m": None,
                    "forecastStatus": None,
                    "recommendedAction": None,
                    "recommendedQuantity": 0,
                    "priority": None,
                    "predictionAsOf": None,
                    "modelVersion": None,
                    "riskPredictionAvailable": False,
                    "expectedRentalsP10": None,
                    "expectedRentalsP90": None,
                    "expectedReturnsP10": None,
                    "expectedReturnsP90": None,
                    "expectedBikesLow": None,
                    "expectedBikesHigh": None,
                    "riskLevel": None,
                    "legacyRecommendedQuantity": 0,
                    "recommendationMethod": None,
                    "weatherSource": None,
                    "predictionResolutionMinutes": None,
                }
            )
        else:
            expected = round(
                row["current_bikes"]
                + prediction["expectedReturns30m"]
                - prediction["expectedRentals30m"],
                2,
            )
            low, high, target = capacity * 0.2, capacity * 0.8, capacity * 0.5
            if expected <= low:
                forecast_status, action = "shortage", "replenish"
                quantity = max(0, ceil(target - expected))
            elif capacity > 0 and expected >= high:
                forecast_status, action = "surplus", "collect"
                quantity = max(0, ceil(expected - target))
            else:
                forecast_status, action, quantity = "normal", "none", 0
            station.update(
                {
                    "predictionAvailable": True,
                    **prediction,
                    "expectedBikes30m": expected,
                    "forecastStatus": forecast_status,
                    "recommendedAction": action,
                    "recommendedQuantity": quantity,
                    "priority": None,
                    "riskPredictionAvailable": False,
                    "expectedRentalsP10": None,
                    "expectedRentalsP90": None,
                    "expectedReturnsP10": None,
                    "expectedReturnsP90": None,
                    "expectedBikesLow": None,
                    "expectedBikesHigh": None,
                    "riskLevel": None,
                    "legacyRecommendedQuantity": quantity,
                    "recommendationMethod": "capacity-target-50",
                    "weatherSource": None,
                    "predictionResolutionMinutes": 5,
                }
            )
        risk = risk_predictions.get(row["station_id"])
        if risk is not None:
            station.update(risk)
            station.update(risk_recommendation(row["current_bikes"], capacity, risk))
            station["riskPredictionAvailable"] = True
        result.append(station)

    predicted = [station for station in result if station["predictionAvailable"]]
    predicted.sort(
        key=lambda station: (
            0 if station["forecastStatus"] == "shortage" else 1 if station["forecastStatus"] == "surplus" else 2,
            0 if station.get("riskLevel") == "critical" else 1,
            -station["recommendedQuantity"],
            station["expectedBikes30m"],
        )
    )
    for priority, station in enumerate(predicted, start=1):
        station["priority"] = priority
    return result


def station_history(station_id: str, limit: int, path: Path | None = None) -> list[dict]:
    with read_connection(path) as db:
        rows = db.execute(
            """
            SELECT o.current_bikes, o.shared, o.fetched_at, r.slot
            FROM observations o JOIN runs r ON r.id = o.run_id
            WHERE o.station_id = ? AND r.status = 'success'
            ORDER BY r.slot DESC LIMIT ?
            """,
            (station_id, limit),
        ).fetchall()
    return [
        {
            "currentBikes": row["current_bikes"],
            "occupancyRate": row["shared"],
            "fetchedAt": row["fetched_at"],
            "slot": row["slot"],
        }
        for row in reversed(rows)
    ]


app = FastAPI(title="따릉이 실시간 재고 API", version="0.1.0")
origins = [
    item.strip()
    for item in os.getenv(
        "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",")
    if item.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)


def unavailable(exc: Exception) -> HTTPException:
    detail = "수집 데이터베이스가 없습니다." if isinstance(exc, FileNotFoundError) else "정상 수집 결과가 없습니다."
    return HTTPException(status_code=503, detail=detail)


@app.get("/health")
def health():
    try:
        return {"status": "ok", "inventory": inventory_status()}
    except (FileNotFoundError, sqlite3.Error, LookupError) as exc:
        raise unavailable(exc) from exc


@app.get("/api/status")
def status():
    try:
        return inventory_status()
    except (FileNotFoundError, sqlite3.Error, LookupError) as exc:
        raise unavailable(exc) from exc


@app.get("/api/stations")
def stations():
    try:
        rows = latest_stations()
    except (FileNotFoundError, sqlite3.Error) as exc:
        raise unavailable(exc) from exc
    if not rows:
        raise HTTPException(status_code=503, detail="최신 대여소 데이터가 비어 있습니다.")
    return rows


@app.get("/api/stations/{station_id}/history")
def history(station_id: str, limit: int = Query(default=13, ge=1, le=288)):
    try:
        rows = station_history(station_id, limit)
    except (FileNotFoundError, sqlite3.Error) as exc:
        raise unavailable(exc) from exc
    if not rows:
        raise HTTPException(status_code=404, detail="대여소 이력을 찾을 수 없습니다.")
    return rows

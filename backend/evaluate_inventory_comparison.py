"""Compare frozen models on common real snapshots; policy replay is hypothetical only."""
from __future__ import annotations
import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
from math import ceil
from pathlib import Path
from backend.api import (
    DEFAULT_DB_PATH, DEFAULT_PREDICTION_DB_PATH, DEFAULT_QUANTILE_MODEL_DIR,
    KST, quantile_predictions, risk_recommendation,
)
from backend.evaluate_baseline import Metrics
from backend.evaluate_inventory import (
    _read_only, _load_model, _prediction_30m, _binary_event, _binary_result,
)

ROOT = Path(__file__).resolve().parents[1]

def fifty_percent(current, capacity, expected):
    if expected <= .2 * capacity:
        return ceil(max(0, .5 * capacity - expected))
    if expected >= .8 * capacity:
        return -ceil(max(0, expected - .5 * capacity))
    return 0

def feasible_shift(current, capacity, requested):
    """Use capacity as an explicitly hypothetical bound, never collect absent bikes."""
    return max(-current, min(max(0, capacity - current), requested))

def evaluate(inventory, prediction_db, model_dir, output):
    mean, metadata = _load_model(prediction_db, 'seasonal-mean-v1')
    quantile_meta = json.loads((model_dir / 'metadata.json').read_text(encoding='utf-8'))
    calibration = json.loads((model_dir / 'calibration.json').read_text(encoding='utf-8'))
    # Climatology was built from the full historical weather year: exclude that too.
    cutoff = max(metadata['trainingEnd'], quantile_meta['periods']['testEnd'],
                 calibration['periods']['validationEnd'])
    names = ('persistence', 'seasonal-mean', 'quantile-central')
    metrics = {name: Metrics() for name in names}
    empty_events = {name: dict.fromkeys(('truePositive','falsePositive','falseNegative','trueNegative'), 0)
                    for name in (*names, 'quantile-lower-alert')}
    policy_names = ('no-move', 'mean-50', 'quantile-50', 'quantile-risk')
    policies = {name: dict(samples=0, movedBikes=0, replenishedBikes=0, collectedBikes=0,
                           endpointNonpositive=0, endpointAboveCapacity=0,
                           endpointBelow20Pct=0, endpointAbove80Pct=0, boundedActions=0)
                for name in policy_names}
    origins_used = []
    station_ids = set()
    missing = conflicts = 0
    with closing(_read_only(inventory)) as db:
        slots = {datetime.fromisoformat(slot): str(run) for slot, run in db.execute('SELECT slot,run_id FROM slots')}
        for origin in sorted(slots):
            local = origin.astimezone(KST)
            # Match the trained origin grid and avoid rounding 08:25 to 08:00.
            if local.minute not in (0,30) or local.second or local.date().isoformat() <= cutoff:
                continue
            target = origin + timedelta(minutes=30)
            if target not in slots: continue
            q = quantile_predictions(origin, model_dir=model_dir)
            rows = db.execute('''SELECT a.station_id,a.rack_count,a.current_bikes,b.current_bikes
              FROM observations a JOIN observations b ON a.station_id=b.station_id
              WHERE a.run_id=? AND b.run_id=?''', (slots[origin],slots[target]))
            used = False
            for sid, capacity, current, future in rows:
                base = _prediction_30m(mean, str(sid), origin)
                if str(sid) not in q or base is None or capacity <= 0:
                    missing += 1; continue
                risk = risk_recommendation(current, capacity, q[str(sid)])
                forecasts = {'persistence': current, 'seasonal-mean': current+base[1]-base[0],
                             'quantile-central': risk['expectedBikes30m']}
                for name, value in forecasts.items():
                    metrics[name].add(future, value)
                    _binary_event(future <= 0, value <= 0, empty_events[name])
                _binary_event(future <= 0, risk['expectedBikesLow'] <= 0, empty_events['quantile-lower-alert'])
                if risk['expectedBikesLow'] < .2*capacity and risk['expectedBikesHigh'] > .8*capacity:
                    conflicts += 1
                requested = {'no-move': 0,
                    'mean-50': fifty_percent(current, capacity, forecasts['seasonal-mean']),
                    'quantile-50': fifty_percent(current, capacity, forecasts['quantile-central']),
                    'quantile-risk': risk['recommendedQuantity'] * (1 if risk['recommendedAction']=='replenish' else -1)}
                for name, request in requested.items():
                    shift = feasible_shift(current, capacity, request)
                    endpoint = future + shift
                    values = policies[name]
                    values['samples'] += 1
                    values['movedBikes'] += abs(shift)
                    values['replenishedBikes'] += max(0,shift)
                    values['collectedBikes'] += max(0,-shift)
                    values['boundedActions'] += int(shift != request)
                    values['endpointNonpositive'] += int(endpoint <= 0)
                    values['endpointAboveCapacity'] += int(endpoint > capacity)
                    values['endpointBelow20Pct'] += int(endpoint < .2*capacity)
                    values['endpointAbove80Pct'] += int(endpoint > .8*capacity)
                used = True
                station_ids.add(str(sid))
            if used: origins_used.append(origin)
    result = {
        'status': 'evaluated' if origins_used else 'insufficient-data',
        'excludedThroughDateKst': cutoff,
        'originGridMinutes': 30,
        'originSlots': len(origins_used), 'stationCount': len(station_ids),
        'distinctDays': len({x.astimezone(KST).date() for x in origins_used}),
        'firstOrigin': origins_used[0].isoformat() if origins_used else None,
        'lastOrigin': origins_used[-1].isoformat() if origins_used else None,
        'unmatchedOrInvalidStationPairs': missing,
        'inventoryMetrics': {name: value.as_dict() for name,value in metrics.items()},
        'endpointEmptyDetection': {name: _binary_result(value) for name,value in empty_events.items()},
        'hypotheticalPolicyReplay': policies, 'infeasibleRiskBands': conflicts,
        'weatherInput': 'saved month/hour climatology, not observed future weather',
        'limitations': [
            'Only existing real exact 30-minute snapshot pairs; hourly backfill is excluded.',
            'This evaluates frozen predictors after all fitting/calibration/weather-source periods, but models were developed after some snapshots existed: retrospective, not prospective.',
            'quantile-central is current plus return median minus rental median, not the median of inventory.',
            'Policy replay adds a hypothetical initial move to observed future stock; demand and recorded operator moves are held fixed.',
            'Each station-origin is an independent scenario; totals are not a route or daily transport estimate.',
            'Infinite external supply, no vehicle/routes/costs; capacity is only a hypothetical proxy.',
            'Endpoint emptiness is not a lost rental or within-horizon stockout measurement.',
            'Do not claim real failure reduction or automatically promote a model from this small sample.'
        ]}
    output.mkdir(parents=True,exist_ok=True)
    (output/'evaluation.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    lines = ['# 실제 재고 예측 및 권장량 비교', '',
        f"동일 표본: {len(origins_used)}개 기준 시점, {len(station_ids)}개 대여소, {result['distinctDays']}일", '',
        '| 모델 | MAE | RMSE | 표본 |','|---|---:|---:|---:|']
    for name,m in result['inventoryMetrics'].items():
        lines.append(f"| {name} | {m.get('mae')} | {m.get('rmse')} | {m.get('samples')} |")
    lines += ['', '## 가상 권장량 비교 (실제 운영 효과가 아님)', '',
        '같은 분위수 중심 예측을 사용한 quantile-50과 quantile-risk를 비교하면 권장 규칙의 차이를 볼 수 있습니다.', '',
        '| 정책 | 이동량 합계 | 종료 재고 0 이하 | 종료 재고 용량 초과 |', '|---|---:|---:|---:|']
    for name,p in policies.items():
        lines.append(f"| {name} | {p['movedBikes']} | {p['endpointNonpositive']} | {p['endpointAboveCapacity']} |")
    lines += ['', '서로 독립적인 시점·대여소별 가정 실험입니다. 위 이동량을 하루 운송량으로 해석하면 안 됩니다.',
              '실제 반납 실패·품절 감소율은 계산하지 않았습니다. 차량·공급·경로 제약과 수요 변화도 반영하지 않았습니다.',
              '적은 날짜의 회고 평가이므로 모델 교체 근거로 단독 사용하지 않습니다.']
    (output/'SUMMARY.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    return result

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--inventory-db',type=Path,default=DEFAULT_DB_PATH)
    p.add_argument('--prediction-db',type=Path,default=DEFAULT_PREDICTION_DB_PATH)
    p.add_argument('--model-dir',type=Path,default=DEFAULT_QUANTILE_MODEL_DIR)
    p.add_argument('--output-dir',type=Path,default=ROOT/'reports'/'inventory-comparison')
    a=p.parse_args()
    r=evaluate(a.inventory_db,a.prediction_db,a.model_dir,a.output_dir)
    print(json.dumps({k:r[k] for k in ('status','originSlots','distinctDays','inventoryMetrics','hypotheticalPolicyReplay')},indent=2))
    return 0

if __name__=='__main__': raise SystemExit(main())

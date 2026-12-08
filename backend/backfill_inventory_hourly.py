"""Archive OA-20447 recent hourly inventory without fabricating five-minute snapshots."""
from __future__ import annotations
import argparse
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import quote
from urllib.request import Request, urlopen
from backend.collect import load_env, normalize as normalize_row, CollectionError

ROOT = Path(__file__).resolve().parents[1]
KST = timezone(timedelta(hours=9))
SERVICE = 'bikeListHist'

def requested_hours(now, days=7):
    if not 1 <= days <= 7:
        raise ValueError('days must be between 1 and 7 (provider retention limit)')
    end = now.astimezone(KST).replace(minute=0, second=0, microsecond=0)
    # Exclude current incomplete hour and the possibly expired boundary hour.
    return [(end - timedelta(hours=i)).strftime('%Y%m%d%H')
            for i in range(1, days * 24)]

def parse_page(payload, hour):
    node = payload.get('getStationListHist', payload.get(SERVICE, payload.get('rentBikeStatus', payload)))
    if not isinstance(node, dict):
        raise CollectionError('invalid_history_response')
    code = node.get('RESULT', payload.get('RESULT', {})).get('CODE')
    if code == 'INFO-200':
        return [], 0
    if code != 'INFO-000':
        safe = code if isinstance(code, str) and code.replace('-', '').isalnum() else 'unknown'
        raise CollectionError('history_api_' + safe)
    rows = node.get('row')
    if not isinstance(rows, list):
        raise CollectionError('missing_history_rows')
    total = int(node['list_total_count'])
    for row in rows:
        if str(row.get('stationDt', '')) != hour:
            raise CollectionError('history_hour_mismatch')
        normalize_row(row)
    return rows, total

def fetch_page(key, hour, start, archive):
    end = start + 999
    url = f'http://openapi.seoul.go.kr:8088/{quote(key, safe="")}/json/{SERVICE}/{start}/{end}/{hour}'
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers={'User-Agent': 'bike-hourly-backfill/1.0'}), timeout=25) as response:
                data = response.read(10_000_001)
            if len(data) > 10_000_000:
                raise CollectionError('history_response_too_large')
            with gzip.open(archive / f'{hour}-{start}-{attempt}.json.gz', 'wb') as output:
                output.write(data.replace(key.encode(), b'[REDACTED]'))
            return parse_page(json.loads(data), hour)
        except CollectionError:
            raise
        except Exception:
            if attempt == 2:
                # URL exceptions can contain API keys: never expose their message.
                raise CollectionError('history_request_failed') from None
            time.sleep(2 ** attempt)

def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript('''
      CREATE TABLE IF NOT EXISTS hourly_runs(
        source_hour TEXT PRIMARY KEY, fetched_at TEXT, status TEXT,
        row_count INTEGER, error TEXT);
      CREATE TABLE IF NOT EXISTS hourly_inventory(
        source_hour TEXT, station_id TEXT, name TEXT, capacity INTEGER,
        bikes INTEGER, occupancy REAL, latitude REAL, longitude REAL,
        fetched_at TEXT, source TEXT DEFAULT 'OA-20447',
        resolution_minutes INTEGER DEFAULT 60,
        PRIMARY KEY(source_hour, station_id));
    ''')
    return db

def download_hour(db, hour, fetch):
    existing = db.execute('SELECT status FROM hourly_runs WHERE source_hour=?', (hour,)).fetchone()
    if existing and existing[0] == 'success':
        return {'hour': hour, 'status': 'skipped'}
    stamp = datetime.now(timezone.utc).isoformat()
    try:
        collected = []
        # Actual service reports page length as list_total_count; paginate to short page.
        for start in range(1, 20001, 1000):
            page, _count = fetch(hour, start)
            collected.extend(page)
            if len(page) < 1000:
                break
        else:
            raise CollectionError('history_page_limit_exceeded')
        total = len(collected)
        if len({r['stationId'] for r in collected}) != total:
            raise CollectionError('history_incomplete_or_duplicate')
        # All pages validated before the atomic write. No partial hour is usable.
        with db:
            for row in collected:
                if str(row.get('stationDt')) != hour:
                    raise CollectionError('history_hour_mismatch')
                db.execute('INSERT OR REPLACE INTO hourly_inventory VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (hour, *normalize_row(row), stamp, 'OA-20447', 60))
            status = 'success' if total else 'empty'
            db.execute('INSERT OR REPLACE INTO hourly_runs VALUES(?,?,?,?,?)',
                       (hour, stamp, status, total, None))
        return {'hour': hour, 'status': status, 'rows': total}
    except Exception as exc:
        error = str(exc) if isinstance(exc, CollectionError) else type(exc).__name__
        with db:
            db.execute('INSERT OR REPLACE INTO hourly_runs VALUES(?,?,?,?,?)',
                       (hour, stamp, 'failed', 0, error))
        return {'hour': hour, 'status': 'failed', 'error': error}

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--days', type=int, default=7)
    p.add_argument('--output-dir', type=Path, default=ROOT / 'data' / 'inventory_hourly')
    p.add_argument('--report-dir', type=Path, default=ROOT / 'reports' / 'inventory-recovery')
    p.add_argument('--max-hours', type=int)
    args = p.parse_args()
    load_env()
    key = os.getenv('SEOUL_API_KEY', '').strip()
    if not key or key in ('sample', 'YOUR_API_KEY'):
        print('Set SEOUL_API_KEY in .env'); return 2
    hours = requested_hours(datetime.now(timezone.utc), args.days)
    if args.max_hours is not None:
        if args.max_hours < 1: p.error('--max-hours must be positive')
        hours = hours[:args.max_hours]
    archive = args.output_dir / 'raw'
    archive.mkdir(parents=True, exist_ok=True)
    results = []
    with connect(args.output_dir / 'hourly.sqlite3') as db:
        for hour in hours:
            result = download_hour(db, hour, lambda h, s: fetch_page(key, h, s, archive))
            results.append(result)
            print(json.dumps(result), flush=True)
            if result.get('error') in ('history_api_INFO-100', 'history_request_failed'):
                break
            time.sleep(0.15)
    summary = {
        'source': 'https://data.seoul.go.kr/dataList/OA-20447/A/1/datasetView.do',
        'retrievedAt': datetime.now(timezone.utc).isoformat(),
        'requestedHours': len(hours), 'attemptedHours': len(results),
        'counts': {s: sum(r['status'] == s for r in results) for s in ('success','skipped','empty','failed')},
        'results': results, 'exactFiveMinuteSlotsRecovered': 0,
        'limitations': ['Only the last 7 days are published.',
                       'The source labels hours, not exact observation minutes.',
                       'Never merge this data into inventory.slots or interpolate 5-minute targets.']}
    args.report_dir.mkdir(parents=True, exist_ok=True)
    (args.report_dir / 'hourly-backfill.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    return 1 if summary['counts']['failed'] else 0

if __name__ == '__main__':
    raise SystemExit(main())

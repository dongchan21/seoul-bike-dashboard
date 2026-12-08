"""One-command limited backfill, gap audit, readiness and common-sample evaluation."""
from __future__ import annotations
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from backend.evaluate_inventory import _read_only
from backend.api import DEFAULT_DB_PATH

ROOT=Path(__file__).resolve().parents[1]

def audit_gaps(path, now):
    with closing(_read_only(path)) as db:
        slots=sorted({datetime.fromisoformat(r[0]).astimezone(timezone.utc)
                      for r in db.execute('SELECT slot FROM slots')})
    end=now.astimezone(timezone.utc).replace(second=0,microsecond=0)
    end=end.replace(minute=end.minute//5*5)
    slots=[s for s in slots if s<=end]
    gaps=[]
    for previous,next_slot in zip(slots,slots[1:]+[end+timedelta(minutes=5)]):
        start=previous+timedelta(minutes=5)
        if next_slot>start:
            gaps.append({'start':start.isoformat(),
                         'end':(next_slot-timedelta(minutes=5)).isoformat(),
                         'missingFiveMinuteSlots':int((next_slot-start).total_seconds()/300)})
    return {'asOf':end.isoformat(),'storedSlots':len(slots),
            'latestStoredSlot':slots[-1].isoformat() if slots else None,
            'auditStartsAt':slots[0].isoformat() if slots else None,
            'missingFiveMinuteSlots':sum(g['missingFiveMinuteSlots'] for g in gaps),
            'missingRanges':gaps,
            'exactBackfillAvailable':False,
            'alternative':'OA-20447 offers recent 7-day hourly labels only; stored separately.',
            'emptyDatabase':not bool(slots)}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--skip-download',action='store_true',help='Audit and evaluate already stored data only')
    p.add_argument('--collect-now',action='store_true',help='Also collect ONE new real snapshot; not a continuous service')
    p.add_argument('--report-dir',type=Path,default=ROOT/'reports'/'inventory-recovery')
    args=p.parse_args()
    args.report_dir.mkdir(parents=True,exist_ok=True)
    jobs=[]
    if not args.skip_download:
        jobs.append(['backend.backfill_inventory_hourly','--report-dir',str(args.report_dir)])
    if args.collect_now: jobs.append(['backend.collect','--once'])
    jobs += [
        ['backend.train_inventory_lag','--readiness-only','--output-dir',str(args.report_dir/'readiness')],
        ['backend.evaluate_inventory_comparison','--output-dir',str(args.report_dir/'comparison')]]
    outcomes=[]
    for job in jobs:
        result=subprocess.run([sys.executable,'-m',*job],cwd=ROOT,check=False)
        outcomes.append({'module':job[0],'exitCode':result.returncode})
    report=audit_gaps(DEFAULT_DB_PATH,datetime.now(timezone.utc))
    report['jobs']=outcomes
    (args.report_dir/'gap-audit.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps({k:report[k] for k in ('storedSlots','latestStoredSlot','missingFiveMinuteSlots','jobs')},indent=2))
    return int(any(r['exitCode'] for r in outcomes))

if __name__=='__main__': raise SystemExit(main())

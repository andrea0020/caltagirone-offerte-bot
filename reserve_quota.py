"""Reserve capacity before paid-capable work; atomically persist reservation in Git first."""
import os,sys
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
import scan
from national_scan import scheduler,quota_day,daily_cap

def reserve(cache,lease_id,requested,now=None):
    day=quota_day(now); cap=daily_cap(now); today=datetime.now(ZoneInfo('Europe/Rome')).date()
    s=scheduler(cache,today,day)
    slots=0 if s.get('haltAI') else min(max(0,int(requested)),50,max(0,cap-int(s.get('dailyBatchesUsed',0))))
    s['dailyBatchesUsed']=int(s.get('dailyBatchesUsed',0))+slots
    s['activeLease']={'id':lease_id,'day':day,'slots':slots}
    return slots

def consume(s,lease_id,day):
    lease=s.get('activeLease',{})
    if lease.get('id')!=lease_id or lease.get('day')!=day or lease.get('started'):raise ValueError('missing or stale durable AI reservation')
    slots=int(lease['slots']);assert 0<=slots<=50 and int(s['dailyBatchesUsed'])>=slots
    s['dailyBatchesUsed']-=slots;lease['started']=True
    return slots

if __name__=='__main__':
    if len(sys.argv)!=3:raise SystemExit('reserve_quota.py lease-id requested')
    cache=scan.read_json(scan.CACHE,{})
    slots=reserve(cache,sys.argv[1],int(sys.argv[2]));scan.write_json(scan.CACHE,cache)
    print('Reserved requests',slots,'quota day',cache['_scheduler_v1']['budgetDay'],'total reserved',cache['_scheduler_v1']['dailyBatchesUsed'])

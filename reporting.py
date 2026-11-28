"""Sample-based availability; outage timestamps are observations, not inferred uptime."""
import math
import time
import json
import storage


def report(site_id,args):
    now=time.time()
    try:
        end=float(args.get('end',now))
        start=float(args.get('start',end-86400))
        page=int(args.get('page',1))
    except (ValueError,TypeError):
        raise ValueError('时间范围或页码无效')
    if not all(math.isfinite(v) for v in (start,end)) or start>=end or end-start>30*86400 or page<1 or end>now+60:
        raise ValueError('请选择不超过 30 天的有效时间范围')
    status=args.get('status','all')
    if status not in ('all','good','bad'):
        raise ValueError('检测状态无效')
    with storage.connect() as db:
        if not db.execute('SELECT 1 FROM sites WHERE id=?',(site_id,)).fetchone():
            raise ValueError('任务不存在')
        where='site_id=? AND time>=? AND time<=?'
        params=(site_id,start,end)
        summary=dict(db.execute('SELECT count(*) total, sum(json_extract(result,\'$.ok\')) successful, avg(json_extract(result,\'$.elapsed\')) average FROM checks WHERE '+where,params).fetchone())
        buckets=[]
        width=(end-start)/60
        for row in db.execute("SELECT min(time) time,count(*) total,sum(json_extract(result,'$.ok')) successful,avg(json_extract(result,'$.elapsed')) elapsed FROM checks WHERE "+where+" GROUP BY min(59,cast((time-?)/? AS INTEGER)) ORDER BY time",params+(start,width)):
            r=dict(row);r['availability']=round(100*r['successful']/r['total'],2);buckets.append(r)
        filtered=where+({'all':'','good':" AND json_extract(result,'$.ok')=1",'bad':" AND json_extract(result,'$.ok')=0"}[status])
        count=db.execute('SELECT count(*) FROM checks WHERE '+filtered,params).fetchone()[0]
        rows=[dict(r,result=json.loads(r['result'])) for r in db.execute('SELECT * FROM checks WHERE '+filtered+' ORDER BY time DESC,id DESC LIMIT 50 OFFSET ?',params+((page-1)*50,))]
        outages=[dict(r) for r in db.execute('SELECT * FROM outages WHERE site_id=? AND started<=? AND (ended IS NULL OR ended>=?) ORDER BY started DESC',(site_id,end,start))]
    for r in outages:
        r['duration']=(r['ended'] or now)-r['started']
    summary['availability']=round(100*summary['successful']/summary['total'],2) if summary['total'] else None
    return dict(start=start,end=end,summary=summary,buckets=buckets,rows=rows,count=count,page=page,outages=outages)

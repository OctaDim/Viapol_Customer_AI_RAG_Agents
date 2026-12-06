from datetime import datetime,timedelta,time
from zoneinfo import ZoneInfo

DAYS=('monday','tuesday','wednesday','thursday','friday','saturday','sunday')


def intervals(cal,day):
    override=cal['exceptions'].get(day.isoformat())
    slots=cal['weekly'][DAYS[day.weekday()]] if override is None else override.get('hours',[]) if isinstance(override,dict) else override
    tz=ZoneInfo(cal['timezone'])
    return [(datetime.combine(day,time.fromisoformat(a),tz),datetime.combine(day,time.fromisoformat(b),tz))
            for a,b in (s.split('-') for s in slots)]


def deadlines(cfg,now):
    cal=cfg['work_calendar'];opts=cfg['handoff']; now=now.astimezone(ZoneInfo(cal['timezone']))
    minutes=lambda k:timedelta(minutes=opts[k])
    warn=minutes('admin_alert_minutes');wait=minutes('quoted_wait_minutes');extra=minutes('after_hours_extra_wait_minutes')
    early=None;remaining=None
    ends=[datetime.fromisoformat(d).date() for d in cal['exceptions']]
    last=max([now.date(),*ends])+timedelta(weeks=1)
    day=now.date()
    while day<=last:
        for start,end in sorted(intervals(cal,day)):
            if now>=end:continue
            if start<=now:
                if now+wait<=end:return now+warn,now+wait,None
                remaining=int((end-now).total_seconds()//60)
                if opts['alert_before_closing'] and now+warn<=end:early=now+warn
            elif remaining is None or day>now.date():
                return early or start+warn+extra,start+wait+extra,remaining
        day+=timedelta(days=1)
    return early,None,remaining

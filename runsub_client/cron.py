"""Five-field cron matching using local timezone rules; no cloud time dependency."""
from datetime import datetime,timezone
from zoneinfo import ZoneInfo


def field(source,low,high):
    found=set()
    for part in source.split(','):
        value,sep,step=part.partition('/')
        increment=int(step) if sep else 1
        if increment<1:raise ValueError('Invalid cron step')
        if value=='*':start,end=low,high
        elif '-' in value:start,end=map(int,value.split('-',1))
        else:start=end=int(value)
        if start<low or end>high or start>end:raise ValueError('Cron field out of range')
        found.update(range(start,end+1,increment))
    return found


class Cron:
    def __init__(self,expression,zone='UTC'):
        parts=expression.split()
        if len(parts)!=5:raise ValueError('Cron requires five fields')
        self.parts=parts
        self.fields=[field(p,*bounds) for p,bounds in zip(parts,[(0,59),(0,23),(1,31),(1,12),(0,7)])]
        self.zone=timezone.utc if zone=='UTC' else ZoneInfo(zone)

    def matches(self,timestamp):
        value=datetime.fromtimestamp(timestamp,self.zone)
        minute,hour,dom,month,dow=self.fields
        weekday=(value.weekday()+1)%7
        day=value.day in dom
        week=weekday in dow or (weekday==0 and 7 in dow)
        daymatch=(day or week) if self.parts[2]!='*' and self.parts[4]!='*' else day and week
        return value.minute in minute and value.hour in hour and value.month in month and daymatch

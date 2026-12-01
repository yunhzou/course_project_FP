"""Independent public-contract oracle; no generated payroll code is imported."""
from collections import defaultdict
from fractions import Fraction
import random

def key(row):
    return row.get('site','HQ'), row['id']

def winners(events, stage):
    latest = {}
    counts = defaultdict(int)
    for event in events:
        identity = key(event) if stage >= 7 else ('HQ',event['id'])
        counts[identity] += 1
        old = latest.get(identity)
        if stage < 10 or old is None or event.get('rev', 0) >= old.get('rev', 0):
            latest[identity] = event
    return latest, counts

def nearest(value, even=False):
    return round(value) if even else int(value + Fraction(1,2))

def price(events, stage):
    latest, counts = winners(events, stage)
    audit, rows, components = [], [], []
    budgets = defaultdict(lambda:[0,Fraction(0),Fraction(0)])
    for (site, ident), event in latest.items():
        active = not (stage >= 3 and event.get('void',False))
        site_info = {'site':site} if stage >= 7 else {}
        audit.append(dict(site_info,id=ident,versions=counts[(site,ident)],active=active))
        if not active:
            continue
        minutes = event['minutes']
        rate = event['rate']
        paid = stage < 16 or event.get('paid',True)
        budget = budgets[event['worker'],event['day']]
        limit = event.get('dailyLimit',480) if stage >= 18 else 480
        regular = min(max(0,limit-budget[0]),minutes) if stage >= 4 else minutes
        premium = minutes - regular
        if not paid:
            regular = premium = 0
        a,b = Fraction(regular*rate,60),Fraction(premium*rate,40)
        even = stage >= 25 and event['day'] >= '2027-01-01'
        if stage >= 13:
            rp = nearest(budget[1]+a,even)-nearest(budget[1],even)
            pp = nearest(budget[2]+b,even)-nearest(budget[2],even)
        elif stage >= 6:
            rp,pp = nearest(a),nearest(b)
        else:
            rp,pp = nearest(a+b),0
        budget[0] += regular+premium
        budget[1] += a
        budget[2] += b
        rows.append(dict(site_info,id=ident,worker=event['worker'],day=event['day'],minutes=minutes,rate=rate,pay=rp+pp))
        components.append(dict(site_info,id=ident,regularMinutes=regular,premiumMinutes=premium,regularPay=rp,premiumPay=pp))
    return rows,components,audit

def statement(rows): return {'rows':rows,'total':sum(r['pay'] for r in rows)}

def selected(rows,period): return [r for r in rows if r['day'][:7] == period]

def group(rows, fields):
    buckets=defaultdict(lambda:[0,0])
    for row in rows:
        bucket=buckets[tuple(row[f] for f in fields)]
        bucket[0]+=row['minutes']
        bucket[1]+=row['pay']
    return [dict(zip(fields,k),minutes=m,pay=p) for k,(m,p) in sorted(buckets.items())]

def difference(old,new):
    before={key(r):r['pay'] for r in old}
    after={key(r):r['pay'] for r in new}
    changes=[]
    for site,ident in sorted(before.keys()|after.keys()):
        a,b=before.get((site,ident)),after.get((site,ident))
        if a!=b:
            changes.append(dict(site=site,id=ident,oldPay=a,newPay=b,delta=(b or 0)-(a or 0)))
    return dict(changes=changes,deltaTotal=sum(c['delta'] for c in changes))

def card(row):
    fields={'id':'ticket','worker':'person','day':'date','minutes':'duration','rate':'hourly','void':'void',
            'site':'location','rev':'amendment','paid':'payable','dailyLimit':'regularLimit'}
    return {fields[k]:v for k,v in row.items()}

def version(stage): return 3 if stage>=13 else 2 if stage>=7 else 1

def scenarios(stage):
    def row(ident,minutes,rate=60,worker='Sam',day='2026-12-01',**kw):
        return dict(id=ident,worker=worker,day=day,minutes=minutes,rate=rate,**kw)
    yield 'empty',[]
    yield 'rounding', [row('anchor',479,60),row('cross',2,20),row('third',1,20),row('another',1,20,worker='Bea')]
    yield 'pennies', [row(str(n),1,20) for n in range(6)] + [row('next-day',1,20,day='2026-12-02')]
    if stage >= 3:
        yield 'reinstatement', [row('a',480),row('b',3),row('a',480,void=True),row('c',1),
                                row('a',479),row('d',0),row('gone',0,void=True)]
        yield 'month-move',[row('x',480),row('y',2),row('x',480,day='2027-01-01'),row('z',0)]
    if stage >= 4:
        yield 'split-round', [row('a',479,60),row('b',2,15)]
    if stage >= 7:
        yield 'site-collision',[row('p|q',479,site='a'),row('q',2,site='a|p'),row('p|q',3,site='HQ'),
                                row('p|q',479,site='a',void=True),row('p|q',479,site='a'),
                                row('p|q',1,worker='Bea',site='else')]
        yield 'default-site',[row('same',20),row('same',30,site='HQ'),row('same',40,site='REMOTE')]
    if stage >= 10:
        yield 'revision',[row('a',479,rev=2),row('b',2),row('a',1,rev=1),row('b',2,rev=3,void=True),
                          row('b',3,rev=2),row('c',5,rev=1),row('b',2,rev=3)]
    if stage >= 16:
        yield 'unpaid',[row('a',480,rev=2,paid=False),row('b',2,20),row('a',480,rev=1,paid=True),row('c',1,20)]
    if stage >= 18:
        yield 'changing-limit',[row('a',30,120,dailyLimit=15),row('b',30,120,dailyLimit=35),
                                row('c',40,120,dailyLimit=10),row('d',20,120,dailyLimit=110)]
    if stage >= 21:
        yield 'short-void',[{'id':'a','rev':1,'void':True}, row('b',2),row('a',480,rev=2),
                            {'id':'a','rev':1,'void':True}]
    if stage >= 25:
        yield 'year-boundary',[row('old',1,30,day='2026-12-31'),row('even',1,30,day='2027-01-01'),
                               row('even2',2,30,day='2027-01-01')]

    if stage >= 10:
        # Fixed mixtures exercise correction order and allocation together.
        for seed in (23, 71):
            rng=random.Random(seed)
            events=[]
            for ix in range(42):
                kw=dict(site=rng.choice(['HQ','HQ','A:B','Ω']),rev=rng.randrange(3))
                if stage>=16:kw['paid']=rng.randrange(4)!=0
                if stage>=18:kw['dailyLimit']=rng.choice([0,25,480,520])
                events.append(row('k:'+str(rng.randrange(6)),rng.choice([0,1,2,479,481]),
                                  rate=rng.choice([0,1,15,20,31,61,2399]),worker=rng.choice(['Li','Jo']),
                                  day=rng.choice(['2026-12-01','2026-12-01','2026-12-02','2027-01-01']),
                                  void=rng.randrange(5)==0,**kw))
            yield 'mixed-'+str(seed), events

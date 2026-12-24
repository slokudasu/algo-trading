import upstox_dashboard as u, nifty, strategy, inspect, csv
from replay_indices import ReplayFeed, StrikeScan, ROOT, datetime, IST
from datetime import timedelta
from collections import Counter
now=datetime(2026,12,24,11,53,tzinfo=IST)
day=now.date()
folder=ROOT/str(day)
feed=ReplayFeed()
m=feed.market
inputs={}
sources={}
for n,k in u.INDICES.items():
    exp,contracts=m.contracts(day,k)
    _,data,strike=u.load_session(m,k,contracts,now)
    data[0].preopen_range=None
    data[0].previous_close=m._last_close(k,day-timedelta(days=1))
    inputs[n]=data
    sources[n]=str(exp),strike,data
    print(n,exp,strike,max(data[0]))
mods=(strategy,nifty)
src=[inspect.getsource(x).replace('PACED_MAX_ATR = 6', 'PACED_MAX_ATR = 4') for x in mods]
changes={'sideways':('if sideways_market(', 'if False and sideways_market('),'trend':('elif one <= 0 or five <= 0:', 'elif one <= 0:'),'levels':('headroom < typical:', 'headroom < typical * .5:'),'volume':('1.25 * math.fsum(volumes','1.0 * math.fsum(volumes'),'RSI':('lower, upper = rsi_range','lower, upper = 50, 85'),'ATR':('PACED_MAX_ATR = 4', 'PACED_MAX_ATR = 6'),'multi':('else (1, 5, 15)','else (1, 5)')}
import sys
for case in (sys.argv[1:] or ['baseline',*changes,'combined']):
    for mod,s in zip(mods,src):
        for key,(a,b) in changes.items():
            assert any(a in t for t in src),a
            if case in (key,'combined'):s=s.replace(a,b)
        exec(compile(s,mod.__file__,'exec'),mod.__dict__)
    scan=StrikeScan(folder,feed,day,require_verified=True)
    scan.sources.update(sources)
    sessions=nifty.simulate_indices(inputs,40,.05,as_of=now,filtered=True,enhanced=True,rupee_exits=True,scan=scan,rolling=True,active_from=now.replace(hour=9,minute=0),paced=True,strategies=u.STRATEGIES)
    print(case,Counter(t['status'] for d in sessions.values() for t in d.skipped))
    for n,d in sessions.items():
        for t in d.trades:print(case,n,{k:str(t.get(k)) for k in 'entry_bar side strike entry exit exit_bar reason net_inr setup'.split()})

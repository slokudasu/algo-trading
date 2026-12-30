"""Dashboard and offline trade ledger for independent EMA paper experiments."""
import csv
import json
from datetime import datetime
from html import escape

from ema_strategy import INDEX_SETUPS

HEADERS = ('Strategy','Index','Strike','Side','Lot','Cross IST','Confirmation IST','Entry IST','Buy','Initial SL',
           'Active SL','Target','Premium support','5m bias','Exit bar IST','Sell','Exit reason','Net INR')
STYLE = """
.ema-compare{background:white;color:#172b46;padding:12px;border:1px solid #dae1eb;border-radius:10px;margin:8px 0;min-width:0}
.ema-compare summary{font-weight:650;cursor:pointer}
.ema-compare h3{font-size:14px;margin:14px 0 5px}
.ema-compare .scroll-ledger{overflow:auto}
.ema-compare table{width:100%;border-collapse:collapse;font-size:12px;white-space:nowrap;font-variant-numeric:tabular-nums}
.ema-compare th,.ema-compare td{padding:7px 9px;text-align:right;border-bottom:1px solid #e4e9f0}
.ema-compare th{background:#eef3f9;color:#405575}
.ema-compare p{color:#50627c;font-size:13px;line-height:1.5}
.ema-compare .gain{color:#007553}.ema-compare .cost{color:#ae2943}
"""


def entries(days):
    return sorted(((name,t) for name,d in days.items() for t in d.trades),
                  key=lambda pair:pair[1]['entry_bar'])


def distinct_entries(rows):
    """Merge matching B/C executions for display, leaving both strategy ledgers intact."""
    result, pending = [], {}
    for name,trade in sorted(rows,key=lambda pair:pair[1]['entry_bar']):
        mode = trade.get('mode')
        if mode not in INDEX_SETUPS:
            result.append((name,trade))
            continue
        identity = (name, json.dumps({k:v for k,v in trade.items()
            if k not in ('mode','setup','signal_no')},sort_keys=True,default=datetime.isoformat))
        previous = pending.get(identity)
        if previous is not None and previous['mode'] != mode:
            previous['strategy_label'] = 'B + C | Next candle break + Retest rejection'
            previous['setup'] = 'EMA 200 '+previous['strategy_label']
            del pending[identity]
        else:
            display = trade.copy()
            pending[identity] = display
            result.append((name,display))
    return result


def display_rows(results):
    return distinct_entries(row for days in results.values() for row in entries(days))


def fields(name,t):
    return (t.get('strategy_label',INDEX_SETUPS[t['mode']]),name,f"{t['strike']:g}",t['side'],t['lot'],
            t['cross_bar'].strftime('%H:%M'), t['signal_bar'].strftime('%H:%M'), t['entry_bar'].strftime('%H:%M'),
            *(f"{t[key]:.2f}" for key in ('entry','stop','active_stop')), 'Unlimited' if t.get('dynamic_exit') else format(t['target'],'.2f'),'Yes' if t['premium_confirmed'] else 'No',t['five_minute'],
            t['exit_bar'].strftime('%H:%M') if 'exit_bar' in t else '',
            f"{t['exit']:.2f}" if 'exit' in t else '',t.get('reason','open'),
            f"{t['net_inr']:.2f}" if 'net_inr' in t else '')


def comparison(results, day, fees, slip):
    if not results:
        return ''
    parts = [f'<p>{day} &middot; IST &middot; Independent paper tests. Each uses one position at a time. '
             'B requires the next candle to break the crossover extreme and close on the new side. '
             'C requires the first touch and rejection within three bars. '
             'The bought premium must close above its EMA 200 and the opposite premium below its EMA 200 at the same strike. Five-minute direction is informational. '
             'Only B drives the primary paper alerts.</p>']
    for mode,days in results.items():
        trades = entries(days)
        net = sum(d.net for d in days.values())
        wins = sum(t.get('net_inr',0)>0 for _,t in trades)
        tone = 'gain' if net>=0 else 'cost'
        parts.append(f'<h3>{INDEX_SETUPS[mode]} &middot; {len(trades)} entries &middot; {wins} wins '
                     f'<span class="{tone}"> &middot; Closed INR {net:+,.2f}</span></h3>')
    rows = display_rows(results)
    if rows:
        parts.append(f'<h3>{len(rows)} distinct trades &middot; Matching B and C entries appear once</h3>')
        parts.append('<div class="scroll-ledger"><table><thead><tr>'+
                     ''.join(f'<th>{h}</th>' for h in HEADERS)+'</tr></thead><tbody>')
        for name,t in rows:
            parts.append('<tr>'+''.join(f'<td>{escape(str(v))}</td>' for v in fields(name,t))+'</tr>')
        parts.append('</tbody></table></div>')
        for name,t in rows:
            if t.get('dynamic_exit') and t['stop_changes']:
                steps = ', '.join(f'{stamp:%H:%M} bar to INR {value:.2f}' for stamp,value in t['stop_changes'])
                parts.append(f'<p>{name} {t["strike"]:g} {t["side"]} &middot; Stop changes effective next candle &middot; {steps}</p>')
    parts.append(f'<p>Signal and exit times label the start of the candle. Entries use the next open. '
                 f'Fees INR {fees:.2f} per round trip and slippage INR {slip:.2f} per unit per fill. '
                 'Entries stop at 15:20 IST. Results overlap and should be evaluated separately.</p>')
    return ''.join(parts)


def export(folder):
    from backtest_ema import replay
    with (folder/'sessions.csv').open(encoding='utf8') as f:
        costs = next(csv.DictReader(f))
    results = {mode:replay(folder, mode) for mode in INDEX_SETUPS}
    base = 'ema_BC_trailing_'+folder.name
    with open(base+'.csv','w',newline='',encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(('Date',*HEADERS))
        for name,t in display_rows(results):
            writer.writerow((folder.name,*fields(name,t)))
    report = comparison(results,folder.name,float(costs['fees']),float(costs['slip']))
    with open(base+'.html','w',encoding='utf8') as f:
        f.write('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                '<title>EMA 200 paper replay</title><style>body{font:14px system-ui;background:#f5f7fb;'
                'margin:3vw}h1{font-size:22px}'+STYLE+'</style><main class="ema-compare">'
                '<h1>EMA 200 &middot; Historical replay</h1>'+report+'</main>')


def insert_replay(folder):
    """Persist an isolated, reproducible replay. Never write to the live ledger."""
    from backtest_ema import replay
    from paper_history import save_json
    trades = []
    for mode in INDEX_SETUPS:
        for name, trade in entries(replay(folder,mode)):
            if str(trade['entry_bar'].date()) != folder.name or 'exit_bar' not in trade:
                raise ValueError('Expected a closed trade for the requested date')
            trades.append(dict(trade,index=name))
    trades.sort(key=lambda t:t['entry_bar'])
    record = dict(day=folder.name, source='ema_replay', trades=trades)
    save_json(folder/'replay_BC_trailing.json',json.loads(json.dumps(record,default=datetime.isoformat)))
    return len(distinct_entries((t["index"],t) for t in trades))


def saved_replay(folder):
    from nifty import Session
    path = folder/'replay_BC_trailing.json'
    if not path.exists():
        path = folder/'replay_BC_premium.json'
    if not path.exists():
        path = folder/'replay_index_BC.json'
    if not path.exists():
        path = folder/'replay_confirmed.json'
    if not path.exists():
        path = folder/'replay.json'
    if not path.exists():
        return {}
    record = json.loads(path.read_text(encoding='utf8'))
    if record['day'] != folder.name or record['source'] != 'ema_replay':
        raise ValueError('Replay date or source mismatch')
    sessions = {}
    for t in record['trades']:
        for field in ('signal_bar','entry_bar','exit_bar'):
            t[field] = datetime.fromisoformat(t[field])
        t['replay'] = True
    for name,t in distinct_entries((t['index'],t) for t in record['trades']):
        sessions.setdefault(name,Session()).trades.append(t)
    return sessions


def filter_audit(root, through):
    """Compare both rules on the same data, counting overlapping trades only once."""
    from backtest_ema import replay
    folders = {m.parent.name:m.parent for m in root.glob('*/sessions.csv')}
    folders.update({m.parent.name:m.parent for m in (root/'ema200').glob('*/sessions.csv')})
    with open(f'ema_filter_audit_{through}.csv','w',newline='',encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(('Session','Archive','Premium confirmation','Distinct trades','Wins','Losses','Net INR'))
        for day,folder in sorted(folders.items()):
            if day > through:
                continue
            archive = 'EMA seeds and wings' if (folder/'ema.json').exists() else 'Opening ATM only, cold EMA'
            for enabled in (False,True):
                trades = display_rows({m:replay(folder,m,protected=enabled) for m in INDEX_SETUPS})
                net = [t['net_inr'] for _,t in trades]
                writer.writerow((day,archive,'Required' if enabled else 'Preferred',len(net),
                                 sum(x>0 for x in net),sum(x<0 for x in net),f'{sum(net):.2f}'))


if __name__ == '__main__':
    import sys
    from datetime import date
    from paper_history import ROOT
    folder = ROOT/'ema200'/date.fromisoformat(sys.argv[1]).isoformat()
    export(folder)
    if '--audit' in sys.argv[2:]:
        filter_audit(ROOT,folder.name)
    if '--insert' in sys.argv[2:]:
        print(insert_replay(folder), 'distinct replay trades for',folder.name)

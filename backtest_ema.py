"""Replay saved opening ATM pairs with no network or notification side effects."""
import csv
import json
from datetime import datetime

from ema_strategy import simulate, EXPERIMENTS, INDEX_SETUPS
from nifty import IST, read
from paper_history import ROOT


def replay(folder, mode, *, protected=True, dynamic=True, swing_trail=False):
    with (folder/'sessions.csv').open(encoding='utf8') as f:
        manifest = next(csv.DictReader(f))
    inputs, strikes = {}, {}
    meta = folder/'ema.json'
    state = json.loads(meta.read_text(encoding='utf8')) if meta.exists() else {}
    for name, prefix in [('NIFTY',''), ('SENSEX','sensex_')]:
        bars = [read(folder/manifest[prefix+k]) for k in ('spot','ce','pe')]
        inputs[name] = (*bars, int(manifest[prefix+'lot']))
        if state:
            strikes[name] = state['strikes'][name]
        else:
            contract, = folder.glob(name+'-????-??-??-*.json')
            strikes[name] = float(contract.stem.split('-')[-1])
    seeds = state.get('seeds', {n:[None]*3 for n in inputs})
    cutoff = datetime.fromisoformat(folder.name+'T15:30').replace(tzinfo=IST)
    wings = {}
    if mode == 'mtf' or mode in EXPERIMENTS or mode in INDEX_SETUPS:
        if not state.get('higher') and mode not in INDEX_SETUPS:
            raise ValueError('Replay requires archived five-minute EMA seeds')
        for name, pairs in state.get('wings',{}).items():
            wings[name] = [(strike, read(folder/f'{name}-{strike:g}-CE.json'),
                            read(folder/f'{name}-{strike:g}-PE.json'), initial)
                           for strike, initial in pairs]
    return simulate(inputs, strikes, seeds, cutoff, float(manifest['fees']), float(manifest['slip']),
                    mode, higher=state.get('higher'), wings=wings, protected=protected, dynamic=dynamic, swing_trail=swing_trail)


if __name__ == '__main__':
    for mode in ('crossover','retest','combined','mtf'):
        rows = []
        for manifest in sorted(ROOT.glob('*/sessions.csv')):
            folder = manifest.parent
            if (ROOT/'ema200'/folder.name/'sessions.csv').exists():
                continue
            rows.append(folder)
        rows.extend(sorted(p.parent for p in (ROOT/'ema200').glob('*/sessions.csv')))
        trades = []
        for folder in rows:
            if mode == 'mtf' and (not (folder/'ema.json').exists() or
                                  not json.loads((folder/'ema.json').read_text()).get('higher')):
                continue
            days = replay(folder, mode)
            trades.extend(t for day in days.values() for t in day.trades)
            print(folder.name, mode, 'seeded' if (folder/'ema.json').exists() else 'cold',
                  sum(len(day.trades) for day in days.values()), round(sum(d.net for d in days.values()),2))
        if mode == 'mtf' and not any((f/'ema.json').exists() and
                                     json.loads((f/'ema.json').read_text()).get('higher') for f in rows):
            print('mtf: no archived sessions with 5m history')
            continue
        print(mode, len(trades), 'entries', sum(t['net_inr']>0 for t in trades), 'wins',
              round(sum(t['net_inr'] for t in trades),2), 'INR net')

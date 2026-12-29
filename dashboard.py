"""Generate a self-contained NIFTY signal report from demo or Kite candles."""
import argparse
import math
import webbrowser
from datetime import datetime, date
from pathlib import Path

from nifty import IST, MAX_SETUPS, MINUTE, SESSION_MINUTES, read, simulate


def demo(direction, premium=24):
    start = datetime(2026, 1, 5, 9, 15, tzinfo=IST)
    spot, option = {}, {}
    for i in range(SESSION_MINUTES):
        t = start + i * MINUTE
        s = 25000 + 9 * math.sin(i) if i < 20 else 25000 + direction * 20
        spot[t] = (s, s+1, s-1, s)
        def price(k):
            if k < 21:
                return premium + math.sin(k * 1.4) - (21-k)*.13
            return premium + min(8, k-21) * (1.75 if direction == 1 else -1.5)
        o, c = price(i), price(i+1)
        option[t] = (o, max(o,c)+.18, min(o,c)-.18, c)
    return spot, option, option


def demo_limit():
    """Fictional breakouts in ten windows exercise the ten-entry cap."""
    spot, _, _ = demo(0)
    times = sorted(spot)
    ce = dict.fromkeys(times, (24, 24.5, 23.5, 24))
    pe = ce.copy()
    for n, i in enumerate(range(16, 360, 36)):
        close = 25020 if n % 2 == 0 else 24980
        spot[times[i]] = (25000, max(close, 25000), min(close, 25000), close)
        option = ce if n % 2 == 0 else pe
        option[times[i+1]] = (24, 38, 23, 24) if n not in (0, 3) else (24, 25, 19, 24)
    return spot, ce, pe


def chart(series, trade):
    a, b = trade['entry_bar'], trade['exit_bar']
    bars = [(t, series[t]) for t in sorted(series) if a-10*MINUTE <= t <= b+3*MINUTE]
    entry = trade['entry']
    levels = [('Target', trade['initial_target'], '#087c66'), ('Stop', trade['stop'], '#bd4552')]
    low = min(trade['exit'], levels[1][1], *(bar[2] for _, bar in bars))
    high = max(trade['target'], *(bar[1] for _, bar in bars))
    def y(p):
        return 255-195*(p-low)/(high-low)
    def x(i):
        return 60 + i*690/max(1,len(bars)-1)
    svg = ['<svg viewBox="0 0 900 310" role="img" aria-label="Option candles with simulated buy and sell markers">']
    label_y = []
    for label, p, _ in levels:
        changes = trade[label.lower() + '_changes']
        label_y.append(y(changes[-1][1] if changes else p))
    for n in range(6):
        level = low + (high-low)*n/5
        py = y(level)
        svg.append(f'<path d="M20 {py}H775" stroke="#f1f2f4"/>')
        if all(abs(py-pos) > 18 for pos in label_y):
            svg.append(f'<text class="axis" x="782" y="{py+4}" fill="#535b72">{level:,.2f}</text>')
    tick = max(3, math.ceil(len(bars)/9))
    for i in range(0,len(bars),tick):
        svg.append(f'<path d="M{x(i)} 40V265" stroke="#f1f2f4"/>')
    positions = {t: x(i) for i, (t, _) in enumerate(bars)}
    for label, p, color in levels:
        line = f'M20 {y(p)}'
        for when, p in trade[label.lower() + '_changes']:
            line += f'H{positions[when]}V{y(p)}'
        svg.append(f'<path d="{line}H775" fill="none" stroke="{color}" stroke-width="2" stroke-dasharray="5 5"/>'
                   f'<text class="axis" x="782" y="{y(p)+5}" fill="{color}">{label} {p:.2f}</text>')
    for i,(t,(o,h,l,c)) in enumerate(bars):
        color = '#00b386' if c>=o else '#ff5630'
        svg.append(f'<g stroke="{color}"><title>{t:%H:%M} O {o:.2f} H {h:.2f} L {l:.2f} C {c:.2f}</title><path d="M{x(i)} {y(h)}V{y(l)}"/><path d="M{x(i)} {y(o)}V{y(c) if c!=o else y(o)+1}" stroke-width="{max(1,min(18,440/len(bars)))}" stroke-linecap="butt"/></g>')
        if i%tick==0:
            svg.append(f'<text x="{x(i)}" y="298" text-anchor="middle" fill="#627184">{t:%H:%M}</text>')
        for time,p,label,col,cy in [(a,entry,'BUY','#087c66',23),(b,trade['exit'],'SELL','#a23e51',278)]:
            if time == t:
                svg.append(f'<g fill="{col}"><path d="M{x(i)} {cy}V{y(p)}" stroke="{col}" stroke-dasharray="3 3"/><circle cx="{x(i)}" cy="{y(p)}" r="6" stroke="white"/><text x="{x(i)}" y="{cy}" text-anchor="middle" font-weight="bold">{label}</text></g>')
    return ''.join(svg) + '</svg>'


def panel(data, strike, expiry, lot, fees, slip):
    spot, ce, pe = data
    session = simulate(*data, lot, fees, slip)
    day = min(spot).date()
    if expiry < day or not math.isfinite(strike) or strike <= 0:
        raise ValueError("Check strike and expiry")
    info = f'<p>{day:%d %b %Y} &nbsp; / &nbsp; {lot} units · ₹{fees:.2f} round-trip charges · ₹{slip:.2f} slippage per unit per fill</p>'
    info += f'<p>{len(session.trades)}/{MAX_SETUPS} setups · Session net ₹{session.net:+,.2f}</p>'
    if session.status:
        info += f'<p>{session.status}</p>'
    if not session.latest:
        return info + '<h2>No trade</h2>No qualifying breakout in the replay window.'
    return info + ''.join(trade_panel(data, strike, expiry, trade)
                          for trade in session.trades or [session.latest])


def trailing_display(trade):
    if not trade["stop_changes"]:
        return "—", "Not raised"
    timestamp, price = trade["stop_changes"][-1]
    return f"₹{price:.2f}", f"Raised {timestamp:%H:%M}"


def trade_panel(data, strike, expiry, r):
    spot, ce, pe = data
    side = r['side']
    contract = f'NIFTY {strike:,.2f} {side} · {expiry:%d %b %Y} expiry'
    if 'status' in r:
        cost = f' Full premium plus fees would cost ₹{r["exposure_inr"]:,.2f}.' if "exposure_inr" in r else ""
        return f'<h2>No trade · {contract}</h2>{r["status"]}.' + cost
    a,b = r['entry_bar'], r['exit_bar']
    opening = [spot[t] for t in sorted(spot) if (t.hour==9 and 15<=t.minute<30)]
    boundary = max(v[1] for v in opening) if side=='CE' else min(v[2] for v in opening)
    signal = a-MINUTE
    why = 'above the opening high' if side=='CE' else 'below the opening low'
    reason = dict(target='Target reached',stop='Stop hit',trailing='Raised stop hit',timeout='10-minute exit')[r['reason']]
    net = r['net_inr']
    trail, raised = trailing_display(r)
    return f'''
    <h2>{contract}</h2>
    <p>The {signal:%H:%M} NIFTY candle closed at {spot[signal][3]:,.2f}, {why} of {boundary:,.2f}.</p>
    <div class="tiles">
    <div>BUY {side} · {a:%H:%M}<strong>₹{r['entry']:.2f}</strong>One lot</div>
    <div class="initial">Initial SL<strong>₹{r['stop']:.2f}</strong>−{r['stop_points']:g} pts</div>
    <div class="trailing">Trailing SL<strong>{trail}</strong>{raised}</div>
    <div>SELL {side} · {b:%H:%M}<strong>₹{r['exit']:.2f}</strong>{reason}</div>
    <div>NET P&amp;L<strong style="color:{'#087c66' if net>=0 else '#bd4552'}">₹{net:+,.2f}</strong>After charges</div></div>
    <h3>Option premium · ₹ per unit</h3>
    <div class="plot">{chart(ce if side=='CE' else pe,r)}</div>
    <p>Target ₹{r['target']:.2f} · Planned loss ₹{r['planned_loss']:.2f}</p>
    <p>5-bar ATR {r['atr']:.2f} · Planned net reward/risk {r['net_ratio']:.2f} to 1 · Win probability unknown</p>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--files', nargs=3, type=read, metavar=('SPOT','CE','PE'))
    parser.add_argument('--strike', type=float)
    parser.add_argument('--expiry', type=date.fromisoformat)
    parser.add_argument('--lot', type=int)
    parser.add_argument('--fees', type=float)
    parser.add_argument('--slip', type=float)
    parser.add_argument('--open', action='store_true')
    args = parser.parse_args()
    params = args.strike,args.expiry,args.lot,args.fees,args.slip
    if args.files:
        if None in params:
            parser.error('Supply --strike --expiry --lot --fees --slip for historical files')
        panels = {'Session':panel(args.files,*params)}
        mode = 'Historical replay · Manual contract labels'
    else:
        if any(p is not None for p in params):
            parser.error('Use --files with contract details')
        mode = 'Synthetic demo · Fictional prices and lot size'
        panels = {name:panel(d,25000,date(2026,1,6),50,40,.05) for name,d in
                  [('Call breakout',demo(1)),('Put breakdown',demo(-1)),('Ten windows',demo_limit()),
                   ('Budget skip',demo(1,45)),('No breakout',demo(0))]}
    options = ''.join(f'<option>{name}</option>' for name in panels)
    content = ''.join(f'<section {"" if i==0 else "hidden"}>{body}</section>' for i,body in enumerate(panels.values()))
    page = Path(__file__).with_name('signals.template.html').read_text(encoding='utf-8')
    output = Path('replay.html' if args.files else 'signals.html').resolve()
    output.write_text(page.replace('@MODE',mode).replace('@OPTIONS',options).replace('@CONTENT',content),encoding='utf-8')
    print(output)
    if args.open:
        webbrowser.open(output.as_uri())


if __name__ == '__main__':
    main()

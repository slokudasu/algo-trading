# NIFTY and SENSEX scheduled breakout experiment

Run from PowerShell with Python 3.13. No keys or network access needed.

Save three raw Kite Connect historical API JSON responses for the same single trading day at minute interval. Use NIFTY 50 spot and one NIFTY call and put of the same expiry and strike. Pick a listed strike nearest the 09:15 spot open, using the lower strike on ties. Choose the nearest listed expiry before replay. This selection is manual. Verify the instrument identities and lot size independently because the candle payload does not identify the contract.

Supply 09:15 through 15:10 IST inclusive for a complete day. Replays ending at 10:30 only cover the morning. The simulator checks for missing candles as it uses them. It cannot detect an incorrect interval if the timestamps happen to match.

https://kite.trade/docs/connect/v3/historical/
https://kite.trade/docs/connect/v3/market-quotes/

Example with illustrative costs and quantity only. Replace 10 with the contract lot size, 60 with estimated total round-trip charges in INR and 0.5 with estimated adverse premium points per unit on each fill.

    python nifty.py spot.json ce.json pe.json --lot 10 --fees 60 --slip 0.5
    python -m unittest

The index high and low from 09:15 through 09:29 define the range. Scan one-minute bars starting from 09:30 through 15:25 IST for entries through 15:26 IST. A qualifying close must clear the range by at least 10% of its width. Select CE above or PE below. This buffer is experimental. Buy one lot at the following minute open plus slippage if the checks pass.

The browser returns from /demo to the live dashboard at 08:57 by the computer's local clock. Opening /demo from 08:57 until midnight returns immediately. A suspended tab checks again on resume. The standalone breakout_demo.html remains offline. The simulator blocks entries through 09:20 IST even if a setup is otherwise ready.

Background quote, depth and strike checks begin at 09:00 IST. Pre-open checks cannot generate entries. The rolling scanner builds 15 minutes of history starting at 09:15. The earliest simulated entry is 09:31 after the 09:30 candle closes.

The default monitor samples timestamped index quotes from 09:00 until just before 09:15 IST. The pre-open chart uses sampled one-minute bars, so it can miss moves between polls. Each index has a separate file under paper_history/YYYY-MM-DD. Quotes older than a minute and future quotes are ignored. With prices from at least two distinct minutes and a non-flat range, the first window requires both breakout and retest closes above the pre-open high for CE or below the pre-open low for PE. Each subsequent break is evaluated independently. Missing or flat samples leave the regular filters in effect. No filter eliminates stop losses.

Expand the counts on each window to see directional breakouts, the subset beyond the previous ten candles, and option checks by index. Each option check is one signal minute reaching contract selection, regardless of the number of strikes available.

The first of ten paper signal windows runs from 09:00 to 09:51 IST. The remaining nine windows run from 09:51 to 15:26 IST. The final window runs from 14:43 to 15:26. Late trades have a shortened holding period. If a 15:26 entry times out after four minutes, the simulation uses the final 15:29 candle close at 15:30 IST. The signal candle start determines the window, including a 10:29 candle with a 10:30 entry. Live rolling mode seeks ten qualifying trades across both indices. After a position closes and any cooldown ends, the next independent setup can enter immediately, including in the same window. Scanning for entries stops at ten or earlier if a loss halt is triggered. No entry is forced. NEXT means scheduled, WATCH means scanning and SKIP means no qualifying entry or a pause. Trades cannot overlap. Pending setups expire at window boundaries. The opening-range replay baseline still expires unused slots and requires a reset. The scanner cannot know the ten best trades in advance.

For the selected option, average the last five completed one-minute true ranges, including gaps from the previous close. This requires six candles ending with the breakout minute. Skip a flat market or an average above 4 points. Fix the initial distances at entry.

* Stop distance is twice this average, rounded up to the next half point with a 4-point minimum and an 8-point maximum.
* Target distance is 13 plus 1.25 times the amount by which the stop distance exceeds 4. Round to the nearest half point, with ties to even. This gives 13–18 points.
* Skip nonpositive stops. Skip if the net target gain divided by the planned stop loss is below 1.5. Both figures allow for exit slippage and round-trip fees. The buy price includes entry slippage. This comparison measures payoff size and says nothing about the probability of reaching either level.

The default paper strategy applies three additional experimental safeguards.

* Skip trades whose planned loss at the initial stop, including costs, exceeds 2.5% of the smaller of starting and current capital. This starts at ₹250 on ₹10,000. A gap or worse fill can exceed this amount.
* When a completed candle closes above entry by at least the initial stop distance, raise the next minute's stop to the higher of estimated cost recovery and the close minus that distance. Only move it higher and keep it below the close. The calculator previews initial levels. The chart shows subsequent changes.
* Continue scanning after consecutive losses while capital and daily loss limits permit.

Both calls and puts must close the breakout minute at or above the mean of their preceding five closes. If the initial target is still untouched, it may be raised once by half the initial stop distance. This requires a rising candle in the first eight held minutes closing in its top quarter, at least 80% of the way to the target, with the new stop covering estimated costs. The change is effective next minute. A reversal can give back gains. None of these filters guarantees fewer stop hits or higher profits.

Exit at the stop, target or the open after ten held bars. A gap below the stop uses the lower open. A gap above target uses the target. Otherwise a bar touching both uses the stop first. Deduct exit slippage and round-trip costs. Exit timestamps identify bars, not exact intrabar fill times.

Defaults are --capital 10000 and --daily-loss 2000 in INR. Each run reconstructs one day. For each long trade, the entire premium including entry slippage plus estimated round-trip fees must fit available capital and the remaining loss budget. Closed losses reduce the daily budget. Profits change the simulated balance but never replenish that budget. The simulator uses the opening fill price for this check. It does not monitor a broker account or enforce live limits.

These are unvalidated parameters. Candle fills omit latency, bid/ask dynamics and liquidity constraints. Evaluate many sessions and reserve unseen dates for validation before considering deployment.

## Compare paper exits

Add `--previous` to the nifty.py command for the earlier adaptive rules without these three safeguards, or `--fixed` for the 10/12 baseline. Use --morning-only to reproduce the earlier unscheduled 09:30–10:19 scanner. The report also shows losing stop exits and days reaching all ten trades. Create a CSV with one row per trading day. File paths are relative to the CSV. Use the same contract selection method across dates, include losing and no-trade sessions and supply realistic costs and lot sizes.

    spot,ce,pe,lot,fees,slip
    day1/spot.json,day1/ce.json,day1/pe.json,50,40,0.05

Append columns `sensex_spot,sensex_ce,sensex_pe,sensex_lot` for a combined replay with synchronized sessions. Both use the same costs. Run `python compare_exits.py sessions.csv`. Each day starts with the same simulated budget. Win rate counts only trades with positive net results divided by all completed trades. Mean daily profit includes no-trade days. The report separates exits at the initial and raised stops, including profitable trailing exits in the stop-hit rate. Compare the Adaptive row against Risk controls only on unseen dates. Inspect average profit per trade, worst day and losing days alongside the daily mean.

## Signal dashboard

Run `python dashboard.py --open` for synthetic scenarios. Select **Ten windows** to see a fifth entry after two losses. The generated signals.html works offline.

To generate replay.html from a saved session, replace the example contract details and costs below with the actual inputs. The chart labels use your strike and expiry and cannot verify them from candles.

    python dashboard.py --files spot.json ce.json pe.json --strike 25000 --expiry 2026-01-06 --lot 50 --fees 40 --slip 0.05 --open

The chart shows the selected option around the simulated trade. Hover over candles for OHLC. Times identify bar starts. The report is static and must be regenerated when inputs change.

## Upstox NIFTY and SENSEX monitor

### Save and reopen a daily breakdown

Use a local MySQL database named algo_trading on 127.0.0.1 port 3306. Set MYSQL_USER, MYSQL_DATABASE and MYSQL_PASSWORD as needed. The password can also be stored in the ignored file mysql.password.local.

    python -m pip install -r requirements.txt
    python upstox_dashboard.py --demo --mysql

The demo writes the fictional 5 January 2026 session once when Python generates the page. Refreshing the static HTML does not write anything. Every run that produces a complete breakdown saves it automatically, including a plain `--demo` run; only `--history` skips MySQL. To reopen the saved demo without a broker token, use

    python upstox_dashboard.py --saved 2026-01-05 --demo

For Upstox paper signals, run the following command. The standard monitor also enables saving automatically when `mysql.local.json` exists.

    python upstox_dashboard.py --mysql

Keep the server and dashboard open. A complete refresh saves four rows together, one for each index and CE or PE combination. Check the header for the save status. Feed failures or missing signal windows leave the previous breakdown intact. A failed write is retried with the next complete refresh. A saved day reflects its last successful snapshot and can include an open paper trade.

Each IST date has separate `demo` and `paper` rows. Repeated saves update the day's breakdown, including recalculations after a change in fees or slippage. The table stores expiry, strike, lot, entry count, initial and trailing SL, target and time-exit counts and points, net INR, and individual trade details in `trades_json`. Calculator edits stay in the browser. To see a saved Upstox breakdown, substitute its trading date below. Each report is a local HTML file.

    python upstox_dashboard.py --saved 2026-01-05

### Run the monitor

Use the NIFTY and SENSEX buttons on the same page. Switching the view leaves the simulation unchanged. Each index uses its own spot candles, nearest listed expiry, opening strike, option prices and lot size. The dashboard uses both feeds and shares the ₹10,000 capital, ₹5,000 daily loss budget, ten-setup cap and single open position. If either feed fails, shared paper signals pause. Simultaneous qualifying breakouts give NIFTY first consideration. After a position closes, each index must return inside its own opening range before qualifying again.

SENSEX uses the same experimental thresholds as NIFTY. Neither has been validated using real trading sessions. On phones the option chain starts collapsed. Tap its heading to expand it.

Run `python upstox_dashboard.py --demo` for a sample session. The option price calculator uses the distances from the qualifying signal. Enter another fill to preview those distances at a different premium. For example, an average true range of 3 and buy price of ₹100 give a ₹94 stop and ₹115.50 target. An edited price only changes the calculator and stays in the browser tab for that session date. Paper trades always use their own simulated buy price, including entry slippage.

Set UPSTOX_TOKEN or save your read-only Analytics Token in upstox.token.local beside the script. Keep both credential files private.

As of December 2026 that token is only accepted by the v3 historical candle API; the v2 option contract and option chain endpoints answer 401 (`UDAPI100050`). The monitor therefore reads contract metadata (expiry, strike, lot size, instrument key) from Upstox's public BOD instrument file at `assets.upstox.com`, which needs no token, and builds chain premiums and signals from 1-minute candles. The file downloads once and caches as `instruments.local.json` for 12 hours, and chain premiums cache for 10 seconds so every page refresh shows fresh quotes while staying well under the rate limit. If Upstox restores token access to the contract endpoints, the original v2 path is tried first and the fallback only runs on a 401 or 403.

On a day with no session — weekends and exchange holidays — the monitor keeps showing real quotes and the option chain from the last session, with `Waiting for a regular session` in the signal panel and `No session` in the window list. It never claims to have checked a day the market was closed, and it never saves such a day to MySQL. On a trading day it reads the live intraday feed first and falls back to the dated feed for the same day, so the session still loads after the market closes.

    python upstox_dashboard.py

The browser opens a local address printed in your terminal. The page refreshes every 20 seconds while open. Stop the process with Ctrl+C. On an API error, refresh manually after resolving it.

To check a past NIFTY index session, use a past trading date.

    python upstox_dashboard.py --history 2026-01-05
    python upstox_dashboard.py --history 2026-01-05 --index SENSEX

The monitor polls the nearest listed expiry and shows seven strikes near spot when available. The highlighted row follows spot. The paper strategy uses the listed strike closest to the 09:15 index open. It uses the rules above with estimated round-trip fees of INR 40 and slippage of 0.05 premium points per fill by default. Change these to reflect actual costs with --fees and --slip.

The monitor reconstructs the session each time. The upcoming minute's opening price is only displayed when the bar arrives. Stops and targets are evaluated on completed bars so exits are delayed. A start after the trading window can show an earlier simulated trade. Request time is not a guarantee of quote freshness. Do not use these paper fills as executable quotes. The monitor does not connect to Groww or track real trades. Historical mode summarizes one index day and does not fetch expired contracts.

## Experimental paper monitor

Run `python upstox_dashboard.py --mysql --port 53917` after stopping the previous monitor. Look for "Experimental trend + volume". The optional --confirmed switch selects the earlier premium breakout filter alone. Keep one mode per day because the journal replaces that day's paper breakdown.

The new monitor checks the last one-minute change and two completed five-minute index closes in the breakout direction. Over ten minutes, directional progress must cover at least 35% of absolute close changes. The breakout candle must move in that direction and close in the outer quarter of its range.

Both bought options need a rising close above the previous five highs and regular-session VWAP (volume-weighted typical price), volume above the previous five-minute average and a simple 14-change RSI between 55 and 80. Missing option minutes or volume since 09:15 block entry. These experimental thresholds retain the existing ten-entry limit and exposure limits.

Compare the Trend, volume and momentum row with Adaptive using python compare_exits.py sessions.csv. Include volume immediately after close in each option candle. For forward validation, run the monitor throughout new sessions and compare saved paper breakdowns with same-date replays after fees and slippage. Include zero-entry days. No trades means the win rate is unknown.

## Rolling paper dashboard

Run the monitor with `python upstox_dashboard.py --mysql --port 8765`. The default dashboard uses rolling levels. A local rolling-start.json records the first monitored minute for each date so switching versions cannot create earlier trades. The offline demo and --confirmed preserve their earlier rules.

The paper dashboard budgets ₹5,000 in combined daily losses and plans up to ₹500 risk per trade. The initial ₹700 net target can extend once toward ₹1,000 after a strong close reaches 80% of the initial move and the trailing stop covers costs. Prices are rounded to tradable ticks after modeled charges and slippage. Ten target exits would total approximately ₹7,000–₹10,000. Gaps, early exits, skipped signals and the loss halt can change the result.

Each completed one-minute close is compared with the prior 5, 10 and 15 bars. A candle counts once per index using the longest level crossed. Strong candles can qualify directly, including a continuation after a pullback or a reversal with two confirming closes against the previous trend. Other breaks require a directional retest of the level within five minutes in the same window. Fresh breakouts can qualify without revisiting the morning range. Strong moves take priority over pending touches. A prior swing needs two completed candles on each side and is retired after a close breaks it. The previous close is also checked. The other index must confirm over five minutes. Reversals check one and five minute direction while other setups also check fifteen minutes. A gap of at least 1% blocks entries before 10:00 IST. Premium VWAP uses the matching rolling period. The rolling model replaces the fixed opening-range and sideways tests. Compare with Retest v2 using python compare_exits.py paper_history. Archived opening-strike results do not represent the full live chain.

Entry requires a positive two-sided quote from the signal minute with spread at most 1% of bid and volume of at least five lots. The last observed quote for each minute is stored locally. Missing historical quotes prevent retrospective entries. The candle-only fallback cannot qualify. A score of 85/100 is required. A rejected setup does not block the next independent signal. The score is a rule total, not a probability. Simultaneous candidates are ranked by score.

Losing stops pause both indices for five minutes, then thirty minutes after a second consecutive losing stop. A third ends the session. Other exits reset the streak. The trailing distance uses recent option ranges and is bounded by half to one initial risk distance. Entry uses the higher of the next open and observed ask plus slippage. Exit fills are candle simulations. If a candle touches both levels with no clear order, the stop is assumed. Gross unrealized excursions in trades_json use completed bars and conservative exit-bar bounds. Intrabar ordering and actual fills remain unknown.

### Evaluation

Leave the monitor running through 15:30 IST to archive both indices and quotes under paper_history/YYYY-MM-DD. These files are excluded from Git. Run the following after collecting more than five sessions.

    python compare_exits.py paper_history --holdout 5

Choose the holdout before tuning. Compare Retest v2 with Trend, volume and momentum using identical days, contracts, fees and slippage. Review coverage, trade counts, net INR, closed-trade drawdown and win rate. Days with partial quote coverage can undercount eligible entries. The comparison omits Retest v2 if required paired data is absent. Historical simulations and synthetic fixtures cannot establish future returns.

## Live market flow

The local dashboard subscribes to the Upstox V3 full feed for the two selected expiries. The checked-in upstox_flow.proto is the wire-compatible subset used for read-only depth and trade observations. Install requirements.txt before launching on a new machine.

- A sweep crosses the preceding 15 completed index candles' high or low and closes back inside the range with a reversal body. A candle that sweeps both sides is ignored. The latest sweep within five completed bars is used for confirmation. A sweep alone does not create a trade.
- Book imbalance uses the difference between total quoted bid and ask quantities across up to five levels divided by their sum. Top denotes a one-level snapshot fallback. OFI sums changes in best bid and ask price and size over 60 seconds, normalized by absolute best-quote changes.
- Estimated signed volume classifies the last print relative to the preceding bid and ask, then uses the tick rule inside the spread. Only the smaller of last-trade size and the increase in cumulative volume can be classified. Classified shows the fraction of observed volume assigned a side in 60 seconds. The rest stays unclassified. Estimated CVD sums observed signed volume from monitoring start, with same-day checkpoints. Disconnects, shutdowns and late starts leave gaps. This is not exchange-reported aggressor volume.
- OI change is current chain OI minus previous OI. Increasing OI adds a ranking point only alongside positive estimated delta and OFI. Missing metrics contribute no points. Delta and CVD require at least 10% classified volume to affect ranking or veto a signal.
- An opposing sweep, or combined book imbalance at or below -20%, OFI at or below -10%, estimated delta at or below -20% of classified volume and negative estimated CVD, blocks an entry. Otherwise flow points break ties among equal strategy scores. These experimental thresholds have no measured profitability guarantee.
- Minute snapshots are in paper_history/YYYY-MM-DD/chain. Signal-level measurements are in trades_json and signal_details.sql. Standard candle-only comparisons lack live order-book history and cannot measure the new flow rules.

### Offline scalp research

Run `python compare_exits.py paper_history --scalps` to compare the opening-range retest baseline with EMA 9/21 crosses, option VWAP pullbacks, index sweep reversals and volume-backed bursts. Each setup and their combined portfolio run separately with 1, 2 and 3 minute timeouts. Add `--holdout N` to reserve the last N days once more sessions are archived.

The replay uses the archived opening-strike CE/PE pair for each index, with no all-strike or depth reconstruction. Missing quotes cannot authorize an entry. It uses completed candles, prior-close, spread, trend, volume, RSI and sideways checks. The simulation enters on the next minute using the higher of its open and the observed ask plus slippage. Stops and targets take priority over timeouts. Losing scalp timeouts count toward cooldowns and the three-loss halt. Each run shares ten slots across indices and includes modeled fees and slippage. Planned INR 500 risk is not a guaranteed cap on gap losses.

These experiments have no live alert, order or MySQL write path. A zero-trade run supplies no win-rate estimate. Compare outcomes and drawdowns on separate later sessions before considering activation.

## Offline signal experiments

Run `python smart_replay.py` to compare the same opening-strike archive and
session costs under five entry rules. No broker connection is required.
The simulator keeps its rolling portfolio limits, entry checks and exits.
Candidate counts are before the final trade checks and can differ across
runs because an open position changes later opportunities.

- Baseline records scores without filtering.
- Regime requires directional movement of at least 45% of the total absolute
  close-to-close movement over 15 minutes. A range spike above three times
  the previous 13-bar median in the last three bars blocks entry.
- Premium requires a close above the previous five option highs and a lower
  opposite premium than five minutes ago.
- Score requires 80/100. Completed five-minute EMA 9/21 alignment and a
  retest earn 20 each. Premium breakout, relative volume above 1.5 and
  aligned regime earn 15 each. Opposite weakness earns 10 and a valid
  spread up to 1% earns 5. EMA points require 21 complete five-minute bars.
- Combined requires all three filters.

The score is experimental and separate from the existing scanner score.
Drawdown uses realized net results. A dash indicates an undefined metric.
Opening-strike results are separate from verified adjacent-strike replays.

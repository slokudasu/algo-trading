SELECT trade_date, SUM(entry_count) AS signals,
       SUM(entry_count - target_hits - initial_sl_hits - trailing_sl_hits - time_exits) AS open_positions,
       SUM(target_hits) AS targets, SUM(initial_sl_hits) AS initial_stops,
       SUM(trailing_sl_hits) AS trailing_stops, SUM(time_exits) AS timed_exits,
       ROUND(SUM(net_inr), 2) AS closed_net_inr, MAX(as_of_ist) AS updated_ist
FROM algo_trading.algo_paper_breakdown
WHERE feed = 'paper' AND entry_count > 0
GROUP BY trade_date
ORDER BY trade_date DESC;

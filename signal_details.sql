SELECT b.trade_date, t.signal_no,
       CONCAT_WS(' ', b.index_name, b.option_side, CONCAT(NULLIF(t.lookback_minutes, 0), 'm'),
                 NULLIF(t.setup_name, '')) AS `Signal`,
       b.index_name, b.option_side, COALESCE(t.strike,b.strike_price) AS strike_price,
       t.entry_ist, t.buy_price, t.initial_sl, t.active_sl,
       IF(t.active_sl > t.initial_sl, t.active_sl, NULL) AS trailing_sl,
       t.target_price, COALESCE(t.reason,'open') AS trade_status, t.exit_ist,
       t.exit_price, t.net_inr, b.as_of_ist, t.sweep_side, t.sweep_level,
       t.book_pct, t.flow_pct, t.estimated_delta, t.estimated_cvd, t.coverage_pct,
       t.oi_change, t.flow_score
FROM algo_trading.algo_paper_breakdown b
CROSS JOIN JSON_TABLE(b.trades_json, '$[*]' COLUMNS (
    lookback_minutes INT PATH '$.lookback',
    setup_name VARCHAR(100) PATH '$.setup',
    sweep_side VARCHAR(2) PATH '$.liquidity_sweep.side',
    sweep_level DECIMAL(16,4) PATH '$.liquidity_sweep.level',
    book_pct DECIMAL(8,2) PATH '$.flow.book_pct',
    flow_pct DECIMAL(8,2) PATH '$.flow.flow_pct',
    estimated_delta BIGINT PATH '$.flow.est_delta_60s',
    estimated_cvd BIGINT PATH '$.flow.estimated_cvd',
    coverage_pct DECIMAL(8,2) PATH '$.flow.coverage_pct',
    oi_change BIGINT PATH '$.flow.oi_change',
    flow_score INT PATH '$.flow_score',
    strike DECIMAL(16,4) PATH '$.strike',
    signal_no INT PATH '$.signal_no',
    entry_ist VARCHAR(40) PATH '$.entry_bar',
    buy_price DECIMAL(16,4) PATH '$.entry',
    initial_sl DECIMAL(16,4) PATH '$.stop',
    active_sl DECIMAL(16,4) PATH '$.active_stop',
    target_price DECIMAL(16,4) PATH '$.target',
    reason VARCHAR(20) PATH '$.reason',
    exit_ist VARCHAR(40) PATH '$.exit_bar',
    exit_price DECIMAL(16,4) PATH '$.exit',
    net_inr DECIMAL(18,6) PATH '$.net_inr'
)) AS t
WHERE b.feed='paper' AND b.trade_date=DATE(UTC_TIMESTAMP() + INTERVAL 330 MINUTE)
ORDER BY t.entry_ist;

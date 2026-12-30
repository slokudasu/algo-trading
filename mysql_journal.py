"""Optional MySQL persistence for paper breakdowns. All times use IST."""
import json
import math
import os
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from nifty import IST, Session

MINI_SCHEMA = """CREATE TABLE IF NOT EXISTS crude_mini_paper_trades (
    trade_date DATE NOT NULL,
    signal_no TINYINT UNSIGNED NOT NULL,
    instrument_key VARCHAR(64) NOT NULL,
    side ENUM('CE','PE') NOT NULL,
    strike DECIMAL(14,4) NOT NULL,
    lot_size INT UNSIGNED NOT NULL,
    setup VARCHAR(32) NOT NULL,
    lookback_minutes SMALLINT UNSIGNED NOT NULL,
    entry_time DATETIME(6) NOT NULL,
    entry_price DECIMAL(14,4) NOT NULL,
    initial_sl DECIMAL(14,4) NOT NULL,
    active_sl DECIMAL(14,4) NOT NULL,
    target DECIMAL(14,4) NOT NULL,
    fees DECIMAL(14,4) NOT NULL,
    slippage DECIMAL(14,4) NOT NULL,
    exit_time DATETIME(6),
    exit_price DECIMAL(14,4),
    exit_reason VARCHAR(32),
    net_inr DECIMAL(14,2),
    PRIMARY KEY (trade_date, signal_no)
) ENGINE=InnoDB"""

MINI_INSERT = """INSERT INTO crude_mini_paper_trades
    (trade_date, signal_no, instrument_key, side, strike, lot_size, setup, lookback_minutes,
     entry_time, entry_price, initial_sl, active_sl, target, fees, slippage,
     exit_time, exit_price, exit_reason, net_inr)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON DUPLICATE KEY UPDATE
    active_sl=IF(exit_time IS NULL, VALUES(active_sl), active_sl),
    exit_price=IFNULL(exit_price, VALUES(exit_price)),
    exit_reason=IFNULL(exit_reason, VALUES(exit_reason)),
    net_inr=IFNULL(net_inr, VALUES(net_inr)),
    exit_time=IFNULL(exit_time, VALUES(exit_time))"""


def mini_row(t):
    def local(stamp):
        return datetime.fromisoformat(stamp).astimezone(IST).replace(tzinfo=None)
    entry = local(t["entry_bar"])
    return (entry.date(), t["signal_no"], t["token"], t["side"], t["strike"], t["lot"],
            t["setup"], t["lookback"], entry, t["entry"], t["stop"], t["active_stop"],
            t["target"], t["fees"], t["slip"], local(t["exit_bar"]) if "exit_bar" in t else None,
            t.get("exit"), t.get("reason"), t.get("net_inr"))


class MiniArchive:
    """Mirror the durable scanner files, including missed writes after downtime."""
    def __init__(self, root, journal=None):
        self.root = root
        self.journal = journal
        self.prepared = False
        self.synced = {}
        self.day = None

    def sync(self, day):
        if self.journal is None:
            self.journal = _configured_journal()
        if not self.prepared:
            self.journal._run(lambda cur: cur.execute(MINI_SCHEMA))
            self.prepared = True
        filename = "crude-mini-paper.json"
        paths = (self.root.glob("*/" + filename) if day != self.day else
                 [self.root / day.isoformat() / filename])
        for path in paths:
            if not path.exists():
                continue
            trades = json.loads(path.read_text(encoding="utf8"))["trades"]
            if trades and trades != self.synced.get(path):
                rows = [mini_row(t) for t in trades]
                self.journal._run(lambda cur: cur.executemany(MINI_INSERT, rows))
                self.synced[path] = trades
        self.day = day

CONFIG = Path(__file__).with_name("mysql.local.json")
# Local defaults so setup never prompts. MYSQL_DATABASE / MYSQL_USER /
# MYSQL_PASSWORD and mysql.local.json still override these values.
DEFAULT_CONFIG = {"host": "127.0.0.1", "port": 3306,
                  "database": "algo_trading", "user": "root", "password": ""}
TABLE = "algo_paper_breakdown"
REASONS = ("stop", "trailing", "target", "timeout")
COLUMNS = ("feed", "trade_date", "index_name", "option_side", "expiry", "strike_price", "lot_size",
           "entry_count", "initial_sl_hits", "initial_sl_points", "trailing_sl_hits",
           "trailing_sl_points", "target_hits", "target_points", "time_exits", "time_points",
           "net_inr", "trades_json", "as_of_ist")
# Signal zero preserves legacy daily summaries and the offline demo.
LEGACY_KEYS = [("PRIMARY", "sl_no"),
               ("uq_breakdown_day", "feed"), ("uq_breakdown_day", "trade_date"),
               ("uq_breakdown_day", "index_name"), ("uq_breakdown_day", "option_side")]
EXPECTED_KEYS = LEGACY_KEYS + [("uq_breakdown_day", "signal_no")]
SIGNAL_LABEL = """signal_label VARCHAR(160) GENERATED ALWAYS AS (
    CASE WHEN entry_count = 1 THEN CONCAT_WS(' ', index_name, option_side,
        CONCAT(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(trades_json, '$[0].lookback')), '0'), 'm'),
        NULLIF(JSON_UNQUOTE(JSON_EXTRACT(trades_json, '$[0].setup')), ''))
    END) VIRTUAL"""
SIGNAL_FIELDS = [
    SIGNAL_LABEL,
    "signal_no SMALLINT UNSIGNED NOT NULL DEFAULT 0",
    *[f"{column} DECIMAL(16,4) GENERATED ALWAYS AS "
      f"(JSON_UNQUOTE(JSON_EXTRACT(trades_json, '$[0].{field}'))) VIRTUAL"
      for column, field in (("buy_price","entry"), ("initial_sl","stop"),
                            ("active_sl","active_stop"), ("target_price","target"),
                            ("exit_price","exit"))],
    "trailing_sl DECIMAL(16,4) GENERATED ALWAYS AS (IF(active_sl>initial_sl,active_sl,NULL)) VIRTUAL",
    "trade_status VARCHAR(16) GENERATED ALWAYS AS "
    "(CASE WHEN entry_count=0 THEN NULL WHEN entry_count>1 THEN 'summary' "
    "ELSE COALESCE(JSON_UNQUOTE(JSON_EXTRACT(trades_json, '$[0].reason')), 'open') END) VIRTUAL",
]
UNIQUE_KEY = "UNIQUE KEY uq_breakdown_day (feed, trade_date, index_name, option_side, signal_no)"
SCHEMA = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    sl_no INT UNSIGNED NOT NULL AUTO_INCREMENT,
    feed ENUM('demo','paper') NOT NULL,
    trade_date DATE NOT NULL,
    index_name ENUM('NIFTY','SENSEX') NOT NULL,
    option_side ENUM('CE','PE') NOT NULL,
    expiry DATE NOT NULL,
    strike_price DECIMAL(16,4) NOT NULL,
    lot_size INT UNSIGNED NOT NULL,
    entry_count SMALLINT UNSIGNED NOT NULL,
    initial_sl_hits SMALLINT UNSIGNED NOT NULL,
    initial_sl_points DECIMAL(16,6) NOT NULL,
    trailing_sl_hits SMALLINT UNSIGNED NOT NULL,
    trailing_sl_points DECIMAL(16,6) NOT NULL,
    target_hits SMALLINT UNSIGNED NOT NULL,
    target_points DECIMAL(16,6) NOT NULL,
    time_exits SMALLINT UNSIGNED NOT NULL,
    time_points DECIMAL(16,6) NOT NULL,
    net_inr DECIMAL(18,6) NOT NULL,
    trades_json JSON NOT NULL,
    as_of_ist DATETIME(6) NOT NULL,
    PRIMARY KEY (sl_no),
    {", ".join(SIGNAL_FIELDS)},
    {UNIQUE_KEY}
) ENGINE=InnoDB"""
# Assign the timestamp last so all comparisons use the previous snapshot time.
UPSERT = (f"INSERT INTO {TABLE} ({','.join(COLUMNS)}) VALUES ("
          + ",".join(["%s"] * len(COLUMNS)) + ") AS incoming ON DUPLICATE KEY UPDATE "
          + ", ".join(f"{c}=IF(incoming.as_of_ist >= {TABLE}.as_of_ist, incoming.{c}, {TABLE}.{c})"
                      for c in COLUMNS[4:]))


class JournalError(Exception):
    pass


def breakdown_rows(feed, now, sessions, contracts):
    if feed not in ("demo", "paper") or set(sessions) != {"NIFTY", "SENSEX"}:
        raise ValueError("A complete two-index snapshot is required.")
    rows = []
    for index in sorted(sessions):
        expiry, strike, lot = contracts[index]
        for side in ("CE", "PE"):
            trades = [t for t in sessions[index].trades if t["side"] == side]
            groups = [[trade] for trade in trades] if feed == "paper" else [trades]
            for trades in groups:
                closed = [t for t in trades if "exit" in t]
                totals = []
                for reason in REASONS:
                    moves = [Decimal(str(t["exit"])) - Decimal(str(t["entry"]))
                             for t in closed if t["reason"] == reason]
                    totals.extend((len(moves), sum(moves, Decimal(0))))
                net = sum((Decimal(str(t["net_inr"])) for t in closed), Decimal(0))
                details = json.dumps(trades, default=datetime.isoformat, allow_nan=False)
                latest = trades[-1] if trades else {}
                rows.append((feed, now.date(), index, side, expiry, latest.get("strike", strike),
                             latest.get("lot_size", lot), len(trades),
                             *totals, net, details, now.replace(tzinfo=None)))
    return rows


def write_signals(cur, rows):
    """Lock the day and only advance the same confirmed position."""
    cur.execute(f"SELECT sl_no,signal_no,index_name,option_side,expiry,strike_price,lot_size,"
                f"trades_json,as_of_ist FROM {TABLE} WHERE feed='paper' AND trade_date=%s "
                "AND entry_count>0 FOR UPDATE", (rows[0][1],))
    saved = cur.fetchall()
    existing = {r[1]: r for r in saved}
    if len(saved) != len(existing):
        raise JournalError("Duplicate signal numbers in journal. Original entries retained.")
    ordered = sorted(rows, key=lambda r: json.loads(r[-2])[0]["signal_no"])
    for number, row in enumerate(ordered, 1):
        trade = json.loads(row[-2])[0]
        if trade["signal_no"] != number:
            raise JournalError("Missing or duplicate signal number.")
        old = existing.get(number)
        if old is None:
            if 0 in existing:
                raise JournalError("Legacy entries exist for this date. Refusing duplicate entries.")
            cur.execute(f"INSERT INTO {TABLE} ({','.join(COLUMNS)},signal_no) VALUES ("
                        + ",".join(["%s"]*(len(COLUMNS)+1)) + ")", (*row, number))
            continue
        prior = json.loads(old[-2])[0]
        # MySQL JSON can normalize a binary float (48.449999999999996 -> 48.45).
        # Allow only arithmetic noise, far below one price tick.
        if (tuple(old[2:7]) != tuple(row[2:7]) or trade["entry_bar"] != prior["entry_bar"] or
                any((trade[k] is None) != (prior[k] is None) or trade[k] is not None and not math.isclose(trade[k], prior[k], rel_tol=0, abs_tol=1e-9)
                    for k in ("entry", "stop", "initial_target"))):
            raise JournalError("Signal identity changed during replay. Original entry retained.")
        if old[-1] > row[-1] or prior == trade or "exit" in prior:
            continue
        if trade["active_stop"] < prior["active_stop"] - 1e-9:
            raise JournalError("Cannot loosen a saved trailing stop.")
        cur.execute(f"UPDATE {TABLE} SET " + ",".join(f"{field}=%s" for field in COLUMNS[8:])
                    + " WHERE sl_no=%s", (*row[8:], old[0]))


class Journal:
    def __init__(self, config):
        try:
            import mysql.connector as connector
        except ImportError:
            raise JournalError("Install mysql-connector-python using requirements.txt.") from None
        self.connector = connector
        self.config = config

    def _run(self, operation):
        try:
            with self.connector.connect(**self.config, connection_timeout=5, use_pure=True) as conn:
                with conn.cursor() as cur:
                    try:
                        result = operation(cur)
                        conn.commit()
                        return result
                    except Exception:
                        conn.rollback()
                        raise
        except self.connector.Error as error:
            hint = {
                1044: "This user lacks access to the selected database.",
                1045: "Login rejected. Check the local MySQL username and password.",
                1049: "Database not found. Enter the name of an existing database.",
                1054: f"Check the column names in {TABLE}.",
                1142: f"Check SELECT, INSERT and UPDATE on {TABLE} and CREATE for initial setup.",
                1146: f"{TABLE} is missing. Save a breakdown first.",
                2003: "Check the local MySQL service on port 3306.",
            }.get(error.errno, "Check the connection, database and grants.")
            raise JournalError(f"MySQL error {error.errno}. {hint}") from None

    def prepare(self):
        def setup(cur):
            cur.execute("SELECT ENGINE FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name=%s",
                        (TABLE,))
            table = cur.fetchone()
            if not table:
                cur.execute(SCHEMA)
            elif table[0] != "InnoDB":
                raise JournalError(f"Existing {TABLE} must use InnoDB for atomic saves.")
            # Older layouts used the four business columns as the primary key.
            # Promote sl_no to an auto-increment primary key in place, keeping a
            # unique business key so repeated saves still upsert, not duplicate.
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=DATABASE() AND table_name=%s AND column_name='sl_no'", (TABLE,))
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE {TABLE} ADD COLUMN sl_no INT UNSIGNED NOT NULL AUTO_INCREMENT FIRST, "
                            "DROP PRIMARY KEY, ADD PRIMARY KEY (sl_no), "
                            "ADD UNIQUE KEY uq_breakdown_day (feed, trade_date, index_name, option_side)")
            cur.execute("SELECT index_name, column_name FROM information_schema.statistics "
                        "WHERE table_schema=DATABASE() AND table_name=%s AND non_unique=0 "
                        "ORDER BY index_name, seq_in_index", (TABLE,))
            keys = cur.fetchall()
            if keys == LEGACY_KEYS:
                cur.execute(f"ALTER TABLE {TABLE} DROP INDEX uq_breakdown_day, "
                            + ", ".join("ADD COLUMN " + field for field in SIGNAL_FIELDS)
                            + ", ADD " + UNIQUE_KEY)
            elif keys != EXPECTED_KEYS:
                raise JournalError(f"Existing {TABLE} has incompatible keys. No rows changed.")
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=DATABASE() AND table_name=%s AND column_name='signal_label'", (TABLE,))
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE {TABLE} ADD COLUMN {SIGNAL_LABEL}")
            cur.execute(f"SELECT {','.join(COLUMNS)} FROM {TABLE} LIMIT 0")
            cur.fetchall()
        self._run(setup)

    def save(self, feed, now, sessions, contracts):
        rows = breakdown_rows(feed, now, sessions, contracts)
        if not rows:
            return
        # Skip only identical, successfully committed paper snapshots. Ignore the
        # request time, which changes even when the positions have not changed.
        fingerprint = tuple(row[:-1] for row in rows)
        if feed == "paper" and fingerprint == getattr(self, "_committed", None):
            return
        def write(cur):
            if feed == "paper":
                return write_signals(cur, rows)
            for row in rows:
                cur.execute(UPSERT, row)
        self._run(write)
        if feed == "paper":
            self._committed = fingerprint

    def load(self, feed, day):
        def read(cur):
            cur.execute(f"SELECT index_name, strike_price, trades_json FROM {TABLE} "
                        "WHERE feed=%s AND trade_date=%s AND entry_count>0 ORDER BY index_name,option_side", (feed, day))
            return cur.fetchall()
        sessions, strikes = {}, {}
        rows = self._run(read)
        if rows:
            sessions = {name: Session() for name in ("NIFTY", "SENSEX")}
        for index, strike, details in rows:
            strikes[index] = strike
            session = sessions.setdefault(index, Session())
            for trade in json.loads(details):
                if feed == "paper":
                    trade.setdefault("strike", float(strike))
                for field in ("entry_bar", "exit_bar"):
                    if field in trade:
                        trade[field] = datetime.fromisoformat(trade[field])
                for field in ("stop_changes", "target_changes"):
                    trade[field] = [(datetime.fromisoformat(t), price) for t, price in trade[field]]
                session.trades.append(trade)
        for session in sessions.values():
            session.trades.sort(key=lambda trade: trade["entry_bar"])
        return sessions, strikes


def local_journal(*, read_only=False):
    journal = _configured_journal()
    if not read_only:
        journal.prepare()
    return journal


def _configured_journal():
    settings = {}
    if CONFIG.exists():
        try:
            settings = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
            if not isinstance(settings, dict) or any(
                    k not in ("database", "user") or not isinstance(v, str) for k, v in settings.items()):
                raise ValueError
        except (ValueError, OSError):
            raise JournalError("Check mysql.local.json. It should contain only database and user names.") from None
    config = dict(DEFAULT_CONFIG)
    password_file = CONFIG.with_name("mysql.password.local")
    if not os.getenv("MYSQL_PASSWORD") and password_file.exists():
        config["password"] = password_file.read_text(encoding="utf8").rstrip("\r\n")
    for key, value in (("database", os.getenv("MYSQL_DATABASE") or settings.get("database")),
                       ("user", os.getenv("MYSQL_USER") or settings.get("user")),
                       ("password", os.getenv("MYSQL_PASSWORD"))):
        if value:
            config[key] = value
    return Journal(config)

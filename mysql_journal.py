"""Optional MySQL persistence for paper breakdowns. All times use IST."""
import json
import os
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from nifty import Session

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
# The auto-increment primary key is sl_no; the business columns stay unique so
# repeated saves upsert the same day instead of inserting duplicates.
EXPECTED_KEYS = [("PRIMARY", "sl_no"),
                 ("uq_breakdown_day", "feed"), ("uq_breakdown_day", "trade_date"),
                 ("uq_breakdown_day", "index_name"), ("uq_breakdown_day", "option_side")]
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
    UNIQUE KEY uq_breakdown_day (feed, trade_date, index_name, option_side)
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
            closed = [t for t in trades if "exit" in t]
            totals = []
            for reason in REASONS:
                moves = [Decimal(str(t["exit"])) - Decimal(str(t["entry"]))
                         for t in closed if t["reason"] == reason]
                totals.extend((len(moves), sum(moves, Decimal(0))))
            net = sum((Decimal(str(t["net_inr"])) for t in closed), Decimal(0))
            details = json.dumps(trades, default=datetime.isoformat, allow_nan=False)
            rows.append((feed, now.date(), index, side, expiry, strike, lot, len(trades),
                         *totals, net, details, now.replace(tzinfo=None)))
    return rows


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
            if cur.fetchall() != EXPECTED_KEYS:
                raise JournalError(f"Existing {TABLE} has incompatible keys. No rows changed.")
            cur.execute(f"SELECT {','.join(COLUMNS)} FROM {TABLE} LIMIT 0")
            cur.fetchall()
        self._run(setup)

    def save(self, feed, now, sessions, contracts):
        rows = breakdown_rows(feed, now, sessions, contracts)
        def write(cur):
            for row in rows:
                cur.execute(UPSERT, row)
        self._run(write)

    def load(self, feed, day):
        def read(cur):
            cur.execute(f"SELECT index_name, strike_price, trades_json FROM {TABLE} "
                        "WHERE feed=%s AND trade_date=%s ORDER BY index_name,option_side", (feed, day))
            return cur.fetchall()
        sessions, strikes = {}, {}
        rows = self._run(read)
        if rows and len(rows) != 4:
            raise JournalError(f"Incomplete breakdown for {day}. Check all four index and side rows.")
        for index, strike, details in rows:
            strikes[index] = strike
            session = sessions.setdefault(index, Session())
            for trade in json.loads(details):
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
    return _connect_local(read_only)


def _connect_local(read_only):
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
    journal = Journal(config)
    if not read_only:
        journal.prepare()
    return journal

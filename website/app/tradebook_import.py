"""Turn a Zerodha Console Tradebook CSV (Reports -> Tradebook) into trade legs
for matching.ingest_trades - the same parsing and intraday/delivery rule as
fetcher/import_tradebook.py, available from the website so a missed day can be
backfilled from a browser (behind the PIN) with no API key or command line.

Why it exists: kite.trades(), which the daily sync uses, only returns the
CURRENT trading day, and Kite keeps the previous day only until the next
morning. A day whose sync ran too late can only be recovered from Console's
Tradebook export.

CSV columns (Zerodha's standard export):
    symbol,isin,trade_date,exchange,segment,series,trade_type,auction,
    quantity,price,trade_id,order_id,order_execution_time

The export has no product (CNC/MIS/NRML) column, but positions are FIFO-matched
per (symbol, product), so it is inferred per symbol per day: if total buy
quantity equals total sell quantity that day (a net-zero day) it is intraday
(MIS), otherwise delivery (CNC). That is right for an ordinary day trade or an
ordinary delivery buy/sell, and can misjudge a day where you both day-traded and
separately changed a holding in the same symbol.
"""
import csv
import io
from collections import defaultdict

from .schemas import _parse_date, _parse_dt

REQUIRED_COLUMNS = (
    "symbol", "trade_date", "exchange", "trade_type", "quantity", "price",
    "trade_id", "order_id", "order_execution_time",
)
MAX_BYTES = 2 * 1024 * 1024          # a Tradebook for a whole year is well under this
MAX_ROWS = 20000
QTY_EPSILON = 1e-6


class TradebookError(ValueError):
    """The file isn't a usable Tradebook CSV; the message is shown to the user."""


def _decode(raw: bytes) -> str:
    if len(raw) > MAX_BYTES:
        raise TradebookError(f"That file is larger than {MAX_BYTES // (1024 * 1024)} MB - a Tradebook CSV should be much smaller.")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise TradebookError("That doesn't look like a text CSV file (it isn't valid UTF-8).") from None


def _read_rows(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if not reader.fieldnames:
        raise TradebookError("The file is empty.")
    reader.fieldnames = [(name or "").strip().lower() for name in reader.fieldnames]
    missing = [c for c in REQUIRED_COLUMNS if c not in reader.fieldnames]
    if missing:
        raise TradebookError(
            "This doesn't look like a Zerodha Tradebook CSV. Missing column(s): "
            + ", ".join(missing) + ". Found: " + ", ".join(n for n in reader.fieldnames if n) + "."
        )
    rows = []
    for line_no, row in enumerate(reader, start=2):               # line 1 is the header
        if len(rows) >= MAX_ROWS:
            raise TradebookError(f"More than {MAX_ROWS} rows - split the file by financial year.")
        if not (row.get("symbol") or "").strip():
            continue                                              # blank / footer lines
        row = {k: (v or "").strip() for k, v in row.items() if k}
        row["_line"] = line_no
        rows.append(row)
    if not rows:
        raise TradebookError("The file has a header but no trades in it.")
    return rows


def _classify_products(rows: list[dict]) -> None:
    """Add row["product"] in place: MIS for a net-zero symbol-day, else CNC."""
    groups = defaultdict(list)
    for row in rows:
        groups[(row["symbol"], row["trade_date"])].append(row)
    for group in groups.values():
        buy = sum(r["_qty"] for r in group if r["_side"] == "BUY")
        sell = sum(r["_qty"] for r in group if r["_side"] == "SELL")
        product = "MIS" if (buy > 0 and sell > 0 and abs(buy - sell) < QTY_EPSILON) else "CNC"
        for r in group:
            r["product"] = product


def parse_tradebook(raw: bytes) -> dict:
    """Parse the uploaded bytes. Returns
        {"trades": [...], "rows": n, "mis": n, "cnc": n, "dates": [sorted ISO dates],
         "warnings": [...]}
    where each trade has the shape matching.ingest_trades expects. Raises
    TradebookError with a human-readable message for anything unusable."""
    rows = _read_rows(_decode(raw))

    for r in rows:
        where = f"Line {r['_line']} ({r['symbol']})"
        side = r["trade_type"].upper()
        if side not in ("BUY", "SELL"):
            raise TradebookError(f"{where}: trade_type must be buy or sell, found '{r['trade_type']}'.")
        try:
            r["_qty"], r["_price"] = float(r["quantity"]), float(r["price"])
        except ValueError:
            raise TradebookError(f"{where}: quantity or price isn't a number ('{r['quantity']}', '{r['price']}').") from None
        if r["_qty"] <= 0 or r["_price"] <= 0:
            raise TradebookError(f"{where}: quantity and price must be positive.")
        try:
            r["_ts"], r["_date"] = _parse_dt(r["order_execution_time"]), _parse_date(r["trade_date"])
        except ValueError:
            raise TradebookError(f"{where}: couldn't read the date/time ('{r['trade_date']}', '{r['order_execution_time']}').") from None
        r["_side"] = side
        if not r["trade_id"] or not r["order_id"]:
            raise TradebookError(f"{where}: trade_id and order_id can't be empty.")

    _classify_products(rows)

    trades = [{
        "trade_id": r["trade_id"], "order_id": r["order_id"], "exchange_order_id": None,
        "tradingsymbol": r["symbol"], "exchange": r["exchange"], "instrument_token": None,
        "product": r["product"], "transaction_type": r["_side"], "quantity": r["_qty"], "price": r["_price"],
        "order_timestamp": None, "exchange_timestamp": r["_ts"], "trade_date": r["_date"],
    } for r in rows]

    warnings = []
    non_equity = [r for r in rows if r.get("segment") and r["segment"].upper() not in ("EQ", "EQUITY")]
    if non_equity:
        segs = ", ".join(sorted({r["segment"] for r in non_equity}))
        warnings.append(
            f"{len(non_equity)} row(s) are from segment(s) other than equity ({segs}). They were imported, but charges "
            "are only estimated for equity trades, so net P&L for those will be off."
        )
    return {
        "trades": trades,
        "rows": len(trades),
        "mis": sum(1 for t in trades if t["product"] == "MIS"),
        "cnc": sum(1 for t in trades if t["product"] == "CNC"),
        "dates": sorted({t["trade_date"].isoformat() for t in trades}),
        "warnings": warnings,
    }

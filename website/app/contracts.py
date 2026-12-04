"""Reading F&O contract symbols, to tell when a position can no longer be live.

An option or future that expires produces no sell trade - the exchange just
settles it - so the journal keeps it "open" forever and its result is never
booked. The symbol carries the expiry, so we can recognise those:

  monthly   NIFTY26DEC24500CE   RELIANCE26DECFUT   (YY + 3-letter month)
  weekly    SENSEX26O2274500CE  NIFTY2661224500CE  (YY + month char + DD;
            the month char is 1-9 for Jan-Sep, then O, N, D)

A weekly symbol names its expiry day exactly. A monthly one only names the
month (the exchange's expiry weekday has changed over the years), so for those
the last day of the month is returned: a contract is only ever called expired
once it is certainly past its expiry, never early.
"""
import calendar
import datetime as dt
import re

_MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), start=1)}
_WEEKLY_MONTHS = {**{str(i): i for i in range(1, 10)}, "O": 10, "N": 11, "D": 12}

_PATTERN = re.compile(
    r"^[A-Z][A-Z0-9&-]*?"                                   # underlying (may itself end in digits, e.g. NIFTYNXT50)
    r"(?P<yy>\d{2})"
    r"(?:(?P<mon>" + "|".join(_MONTHS) + r")|(?P<wm>[1-9OND])(?P<dd>\d{2}))"
    r"(?:FUT|\d+(?:\.\d+)?(?:CE|PE))$"                      # a future, or strike + call/put
)

_IST = dt.timezone(dt.timedelta(hours=5, minutes=30))     # India has no daylight saving, so a fixed offset is exact


def today_ist() -> dt.date:
    """Today's date in India (the server itself may run in UTC)."""
    return dt.datetime.now(_IST).date()


def contract_expiry(symbol: str):
    """(expiry_date, exact) for an F&O symbol, or None if it isn't one (cash
    equities, anything unrecognised, an impossible date). `exact` is False for
    monthly contracts, where the date is the last day of the expiry month."""
    m = _PATTERN.match((symbol or "").upper())
    if not m:
        return None
    year = 2000 + int(m["yy"])
    if m["mon"]:
        month = _MONTHS[m["mon"]]
        return dt.date(year, month, calendar.monthrange(year, month)[1]), False
    try:
        return dt.date(year, _WEEKLY_MONTHS[m["wm"]], int(m["dd"])), True
    except ValueError:
        return None

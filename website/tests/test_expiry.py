"""Expired options/futures: recognised from the symbol, kept out of the active list,
and settled by hand (expiry leaves no sell trade, so the position would stay open
for ever and its result would never be booked)."""
import datetime as dt

import pytest

from app import contracts
from conftest import ingest, leg
from test_dashboard import payload_from
from test_plan import edit, plan, positions

OPT = "SENSEX26O2274500CE"            # weekly: 22 October 2026
TODAY = dt.date(2026, 12, 4)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(contracts, "today_ist", lambda: TODAY)


def d(y, m, day):
    return dt.date(y, m, day)


# ---------- reading the symbol ----------

@pytest.mark.parametrize("symbol,expected", [
    ("SENSEX26O2274500CE", (d(2026, 10, 22), True)),          # weekly, October is "O"
    ("NIFTY26N0324500PE", (d(2026, 11, 3), True)),            # November is "N"
    ("BANKNIFTY26D0952000CE", (d(2026, 12, 9), True)),        # December is "D"
    ("NIFTY2661224500CE", (d(2026, 6, 12), True)),            # Jan-Sep are digits
    ("NIFTY2610824500CE", (d(2026, 1, 8), True)),             # month "1", day "08", strike 24500 - not October
    ("NIFTY26DEC24500CE", (d(2026, 12, 31), False)),          # monthly: only the month is known -> its last day
    ("RELIANCE26FEBFUT", (d(2026, 2, 28), False)),
    ("NIFTY28FEB24500CE", (d(2028, 2, 29), False)),           # leap year
    ("NIFTYNXT5026DECFUT", (d(2026, 12, 31), False)),         # underlying that ends in digits
    ("M&M26DEC3000CE", (d(2026, 12, 31), False)),
    ("BAJAJ-AUTO26DECFUT", (d(2026, 12, 31), False)),
    ("sensex26o2274500ce", (d(2026, 10, 22), True)),          # case-insensitive
    ("RELIANCE", None), ("TCS", None), ("", None), (None, None),
    ("NIFTY26N3124500CE", None),                              # 31 November does not exist
    ("NIFTY26O0024500CE", None),                              # day zero
    ("SENSEX26O2274500", None),                               # no CE / PE / FUT
    ("26DECFUT", None),                                       # no underlying
    ("GOLDBEES", None),
])
def test_contract_expiry(symbol, expected):
    assert contracts.contract_expiry(symbol) == expected


def test_today_ist_is_a_date_within_a_day_of_utc(monkeypatch):
    monkeypatch.undo()
    utc = dt.datetime.now(dt.timezone.utc).date()
    assert abs((contracts.today_ist() - utc).days) <= 1


# ---------- the active list ----------

def buy_option(client, lots=(("O1", 50, 180.0, "2026-10-19 10:00:00"), ("O2", 25, 200.0, "2026-10-21 11:00:00")), symbol=OPT, product="NRML", side="BUY"):
    legs = []
    for tid, qty, price, ts in lots:
        row = leg(tid, symbol, side, qty, price, ts, product=product)
        row["exchange"] = "BFO"
        legs.append(row)
    ingest(client, *legs)


def active_by_symbol(client):
    return {a["sym"]: a for a in payload_from(client.get("/").text)["active"]}


def trades_for(symbol):
    from app import models
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        return [{"id": t.trade_id, "order": t.order_id, "side": t.transaction_type, "qty": t.quantity, "price": t.price,
                 "date": t.trade_date.isoformat(), "ts": t.exchange_timestamp, "exchange": t.exchange}
                for t in db.query(models.Trade).filter(models.Trade.tradingsymbol == symbol).order_by(models.Trade.exchange_timestamp).all()]
    finally:
        db.close()


def settle(client, pos_id, price, day="2026-10-22"):
    return client.post(f"/api/positions/{pos_id}/settle", json={"price": price, "exitDate": day})


def test_the_payload_marks_an_expired_contract(client):
    buy_option(client)
    ingest(client, leg("L1", "NIFTY26DEC24500CE", "BUY", 75, 150.0, "2026-11-20 10:00:00", product="NRML"),
           leg("L2", "TCS", "BUY", 5, 3200.0, "2026-11-21 10:00:00", product="CNC"))
    a = active_by_symbol(client)
    assert (a[OPT]["expiry"], a[OPT]["expiryExact"], a[OPT]["expired"]) == ("2026-10-22", True, True)
    assert (a["NIFTY26DEC24500CE"]["expiry"], a["NIFTY26DEC24500CE"]["expiryExact"], a["NIFTY26DEC24500CE"]["expired"]) == ("2026-12-31", False, False)
    assert (a["TCS"]["expiry"], a["TCS"]["expired"]) == (None, False)


def test_a_contract_is_not_expired_until_the_day_after(client, monkeypatch):
    buy_option(client)
    for today, expected in [(d(2026, 10, 21), False), (d(2026, 10, 22), False), (d(2026, 10, 23), True)]:
        monkeypatch.setattr(contracts, "today_ist", lambda t=today: t)
        assert active_by_symbol(client)[OPT]["expired"] is expected, today
    ingest(client, leg("M1", "NIFTY26DEC24500CE", "BUY", 75, 150.0, "2026-11-20 10:00:00", product="NRML"))
    for today, expected in [(d(2026, 12, 31), False), (d(2027, 1, 1), True)]:          # a monthly contract: not before its month is over
        monkeypatch.setattr(contracts, "today_ist", lambda t=today: t)
        assert active_by_symbol(client)["NIFTY26DEC24500CE"]["expired"] is expected, today


# ---------- settling ----------

def test_settling_a_worthless_expiry_books_the_loss_on_every_lot(client):
    buy_option(client)                                                                   # 50 @ 180 on 19 Oct, 25 @ 200 on 21 Oct
    first = positions(OPT)[0]["id"]
    r = settle(client, first, 0)                                                         # any lot's id settles the whole holding
    assert r.status_code == 200 and r.json()["ok"] and r.json()["quantity"] == 75
    rows = positions(OPT)
    assert [(p["state"], p["qty"], p["entry_date"], p["exit_date"]) for p in rows] == [
        ("closed", 50, "2026-10-19", "2026-10-22"), ("closed", 25, "2026-10-21", "2026-10-22")]
    data = payload_from(client.get("/").text)
    assert OPT not in {a["sym"] for a in data["active"]}
    closed = {t["qty"]: t for t in data["trades"] if t["sym"] == OPT}
    assert closed[50]["gross"] == -9000.0 and closed[25]["gross"] == -5000.0            # the premium paid, in full
    assert closed[50]["exit"] == 0.0 and closed[50]["date"] == "2026-10-22"
    assert closed[50]["net"] < closed[50]["gross"]                                        # estimated charges still apply
    assert closed[50]["manual"] and closed[25]["manual"]


def test_the_manual_closing_trade_is_one_clearly_labelled_sell(client):
    buy_option(client)
    settle(client, positions(OPT)[0]["id"], 0)
    manual = [t for t in trades_for(OPT) if t["id"].startswith("MANUAL-")]
    assert len(manual) == 1
    assert (manual[0]["side"], manual[0]["qty"], manual[0]["price"], manual[0]["date"]) == ("SELL", 75, 0.0, "2026-10-22")
    assert manual[0]["order"] == "MANUAL-SETTLEMENT" and manual[0]["exchange"] == "BFO"       # the contract's own exchange
    assert manual[0]["ts"] > dt.datetime(2026, 10, 21, 11, 0, 0)                              # after the last buy


def test_an_in_the_money_settlement_uses_the_price_you_give(client):
    buy_option(client)
    settle(client, positions(OPT)[0]["id"], 30.0, day="2026-10-22")
    gross = {t["qty"]: t["gross"] for t in payload_from(client.get("/").text)["trades"] if t["sym"] == OPT}
    assert gross == {50: (30 - 180) * 50, 25: (30 - 200) * 25}


def test_a_sold_contract_settles_with_a_buy(client):
    buy_option(client, lots=(("S1", 40, 100.0, "2026-10-20 10:00:00"),), side="SELL")      # short option, expired worthless: you keep the premium
    pos = positions(OPT)[0]
    assert pos["dir"] == "SHORT" and pos["state"] == "open"
    assert settle(client, pos["id"], 0).status_code == 200
    assert [t["side"] for t in trades_for(OPT) if t["id"].startswith("MANUAL-")] == ["BUY"]
    (closed,) = [t for t in payload_from(client.get("/").text)["trades"] if t["sym"] == OPT]
    assert closed["gross"] == 4000.0 and closed["dir"] == "SHORT"


def test_settling_carries_type_notes_and_tags_to_the_closed_trades(client):
    buy_option(client)
    first = positions(OPT)[0]["id"]
    plan(client, first, {"tradeType": "F&O", "stopLoss": 120})
    edit(first, notes="held through expiry", rating=2, tags=["Event bet"])
    settle(client, first, 0)
    one, two = positions(OPT)                                                            # entered 19 Oct and 21 Oct
    assert (one["notes"], one["rating"]) == ("held through expiry", 2)
    assert "Event bet" in one["tags"] and "Event bet" not in two["tags"]                 # your tag belonged to the first buy
    assert "Big Loss" in one["tags"] and "Big Loss" in two["tags"]                       # a worthless expiry is a -100% loss, flagged like any other
    assert (two["notes"], two["rating"]) == (None, None)
    assert (one["type"], two["type"]) == ("F&O", "F&O")                                  # the type covers the holding


def test_a_late_session_entry_on_expiry_day_is_still_closed_after_it(client):
    buy_option(client, lots=(("C1", 100, 50.0, "2026-10-22 20:00:00"),))
    assert settle(client, positions(OPT)[0]["id"], 0).status_code == 200
    (closed,) = positions(OPT)
    assert closed["state"] == "closed" and closed["dir"] == "LONG"                       # not an inverted phantom short
    (manual,) = [t for t in trades_for(OPT) if t["id"].startswith("MANUAL-")]
    assert manual["ts"] > dt.datetime(2026, 10, 22, 20, 0, 0)


def test_settlement_survives_later_rebuilds_and_new_trades(client):
    buy_option(client)
    settle(client, positions(OPT)[0]["id"], 0)
    assert client.post("/api/positions/recompute", headers={"X-Api-Key": "test-api-key"}).status_code == 200
    ingest(client, leg("Z1", "TCS", "BUY", 1, 3000.0, "2026-11-30 10:00:00", product="CNC"))
    assert [p["state"] for p in positions(OPT)] == ["closed", "closed"]


def test_a_monthly_contract_can_be_settled_on_any_day_of_its_month(client):
    ingest(client, leg("F1", "NIFTY26SEPFUT", "BUY", 75, 24000.0, "2026-09-10 10:00:00", product="NRML"))
    pid = positions("NIFTY26SEPFUT")[0]["id"]
    assert settle(client, pid, 24100.0, day="2026-09-29").status_code == 200
    (closed,) = positions("NIFTY26SEPFUT")
    assert (closed["state"], closed["exit_date"]) == ("closed", "2026-09-29")


# ---------- refusals ----------

def trade_count():
    from app import models
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        return db.query(models.Trade).count()
    finally:
        db.close()


def test_a_live_contract_cannot_be_settled(client, monkeypatch):
    buy_option(client)
    monkeypatch.setattr(contracts, "today_ist", lambda: d(2026, 10, 22))               # expiry day itself: not over yet
    before = trade_count()
    r = settle(client, positions(OPT)[0]["id"], 0)
    assert r.status_code == 400 and "already expired" in r.json()["detail"]
    assert trade_count() == before and [p["state"] for p in positions(OPT)] == ["open", "open"]


def test_a_cash_equity_cannot_be_settled_and_is_pointed_at_import(client):
    ingest(client, leg("E1", "TCS", "BUY", 5, 3200.0, "2026-10-01 10:00:00", product="CNC"))
    r = settle(client, positions("TCS")[0]["id"], 0, day="2026-10-02")
    assert r.status_code == 400 and "Import" in r.json()["detail"]
    assert positions("TCS")[0]["state"] == "open"


def test_settlement_dates_are_bounded_by_the_last_entry_and_the_expiry(client):
    buy_option(client)                                                                   # last entry 21 Oct, expiry 22 Oct
    pid = positions(OPT)[0]["id"]
    before = trade_count()
    early = settle(client, pid, 0, day="2026-10-20")
    assert early.status_code == 400 and "2026-10-21" in early.json()["detail"]
    late = settle(client, pid, 0, day="2026-10-23")
    assert late.status_code == 400 and "2026-10-22" in late.json()["detail"]
    assert trade_count() == before
    assert settle(client, pid, 0, day="2026-10-21").status_code == 200                  # the boundaries themselves are fine


def test_an_already_closed_trade_or_a_missing_one(client):
    buy_option(client)
    pid = positions(OPT)[0]["id"]
    settle(client, pid, 0)
    closed_id = positions(OPT)[0]["id"]
    assert settle(client, closed_id, 0).status_code == 400
    assert settle(client, 99999, 0).status_code == 404


@pytest.mark.parametrize("body", [
    {"price": -1, "exitDate": "2026-10-22"}, {"price": "abc", "exitDate": "2026-10-22"}, {"price": 1e12, "exitDate": "2026-10-22"},
    {"exitDate": "2026-10-22"}, {"price": 0}, {"price": 0, "exitDate": "22/10/2026"}, {"price": 0, "exitDate": "2026-13-45"},
])
def test_bad_settlement_input_is_a_422_and_changes_nothing(client, body):
    buy_option(client)
    before = trade_count()
    assert client.post(f"/api/positions/{positions(OPT)[0]['id']}/settle", json=body).status_code == 422
    assert trade_count() == before


def test_non_finite_prices_are_refused_not_crashed_on(client):
    buy_option(client)
    pid = positions(OPT)[0]["id"]
    for raw in ('{"price": NaN, "exitDate": "2026-10-22"}', '{"price": Infinity, "exitDate": "2026-10-22"}'):
        r = client.post(f"/api/positions/{pid}/settle", content=raw, headers={"Content-Type": "application/json"})
        assert r.status_code == 422, raw


def test_settle_and_unsettle_need_the_pin(anon):
    for path in ("settle", "unsettle"):
        r = anon.post(f"/api/positions/1/{path}", json={"price": 0, "exitDate": "2026-10-22"})
        assert r.status_code == 303 and r.headers["location"].startswith("/login")


# ---------- undoing a settlement ----------

def test_undo_reopens_everything_and_returns_the_notes(client):
    buy_option(client)
    first = positions(OPT)[0]["id"]
    plan(client, first, {"tradeType": "F&O"})
    edit(first, notes="should have exited on Tuesday", rating=2)
    settle(client, first, 0)
    closed = positions(OPT)[0]
    assert client.post(f"/api/positions/{closed['id']}/unsettle").json() == {"ok": True}
    rows = positions(OPT)
    assert [(p["state"], p["qty"], p["exit_date"]) for p in rows] == [("open", 50, None), ("open", 25, None)]
    assert not [t for t in trades_for(OPT) if t["id"].startswith("MANUAL-")]               # the manual trade is gone, the real buys stay
    assert len(trades_for(OPT)) == 2
    assert {p["type"] for p in rows} == {"F&O"}
    assert any(p["notes"] == "should have exited on Tuesday" and p["rating"] == 2 for p in rows)
    assert OPT in active_by_symbol(client)


def test_after_an_undo_it_can_be_settled_again_with_the_right_price(client):
    buy_option(client)
    settle(client, positions(OPT)[0]["id"], 0)
    client.post(f"/api/positions/{positions(OPT)[0]['id']}/unsettle")
    assert settle(client, positions(OPT)[0]["id"], 12.5).status_code == 200
    gross = {t["qty"]: t["gross"] for t in payload_from(client.get("/").text)["trades"] if t["sym"] == OPT}
    assert gross == {50: (12.5 - 180) * 50, 25: (12.5 - 200) * 25}
    assert len([t for t in trades_for(OPT) if t["id"].startswith("MANUAL-")]) == 1


def test_only_hand_entered_settlements_can_be_undone(client):
    ingest(client, leg("R1", "RELIANCE", "BUY", 10, 2500.0, "2026-11-20 09:20:00"),
           leg("R2", "RELIANCE", "SELL", 10, 2530.0, "2026-11-20 10:05:00"))
    real_closed = positions("RELIANCE")[0]["id"]
    r = client.post(f"/api/positions/{real_closed}/unsettle")
    assert r.status_code == 400 and "entered by hand" in r.json()["detail"]
    assert len(trades_for("RELIANCE")) == 2                                                # nothing was deleted
    buy_option(client)
    assert client.post(f"/api/positions/{positions(OPT)[0]['id']}/unsettle").status_code == 400     # still open
    assert client.post("/api/positions/99999/unsettle").status_code == 404


def test_the_payload_says_which_closed_trades_were_settled_by_hand(client):
    buy_option(client)
    ingest(client, leg("R1", "RELIANCE", "BUY", 10, 2500.0, "2026-11-20 09:20:00"),
           leg("R2", "RELIANCE", "SELL", 10, 2530.0, "2026-11-20 10:05:00"))
    settle(client, positions(OPT)[0]["id"], 0)
    flags = {t["sym"]: t["manual"] for t in payload_from(client.get("/").text)["trades"]}
    assert flags == {OPT: True, "RELIANCE": False}

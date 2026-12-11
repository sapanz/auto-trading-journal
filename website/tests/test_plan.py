"""Active trades, trade-type badges and stop losses.

Two halves: the endpoint + dashboard payload, and - more important - that what
you type on a position survives the FIFO rebuild that happens whenever another
trade in the same symbol arrives (positions are deleted and recreated each time).
"""
import datetime as dt

import pytest
from sqlalchemy import create_engine, inspect, text

from conftest import API_KEY, ingest, leg
from test_dashboard import payload_from


def db_session():
    from app.database import SessionLocal
    return SessionLocal()


def positions(symbol, product=None):
    """All positions for a symbol, oldest entry first, as plain dicts (so a closed session doesn't matter)."""
    from app import models
    db = db_session()
    try:
        q = db.query(models.Position).filter(models.Position.tradingsymbol == symbol)
        if product:
            q = q.filter(models.Position.product == product)
        rows = q.order_by(models.Position.entry_time, models.Position.exit_time).all()
        return [{
            "id": p.id, "state": p.state, "dir": p.direction, "qty": p.quantity, "entry_date": p.entry_date.isoformat(),
            "exit_date": p.exit_date.isoformat() if p.exit_date else None, "notes": p.notes, "rating": p.rating,
            "type": p.trade_type, "stop": p.stop_loss, "tags": sorted(t.name for t in p.tags),
        } for p in rows]
    finally:
        db.close()


def edit(pos_id, **fields):
    """Set user-entered fields directly (as the dashboard/detail page would)."""
    from app import models
    db = db_session()
    pos = db.get(models.Position, pos_id)
    for k, v in fields.items():
        if k == "tags":
            for name in v:
                tag = db.query(models.Tag).filter_by(name=name).first() or models.Tag(name=name, css_class="tag-custom", is_system=0)
                db.add(tag)
                pos.tags.append(tag)
        else:
            setattr(pos, k, v)
    db.commit()
    db.close()


def plan(client, pos_id, body):
    return client.post(f"/api/positions/{pos_id}/plan", json=body)


def one_open_lot(client, symbol="TCS", product="CNC", day="2026-11-20"):
    ingest(client, leg(f"{symbol}-{product}-B1", symbol, "BUY", 10, 3200.0, f"{day} 10:00:00", product=product))
    return positions(symbol, product)[0]["id"]


# ---------- the dashboard payload ----------

def test_payload_lists_open_positions_as_active_trades(client):
    ingest(
        client,
        leg("A1", "INFY", "BUY", 20, 1500.0, "2026-11-18 10:00:00", product="CNC"),
        leg("A2", "TCS", "BUY", 5, 3200.5, "2026-11-20 14:00:00", product="CNC"),
        leg("A3", "RELIANCE", "BUY", 10, 2500.0, "2026-11-19 09:20:00"),
        leg("A4", "RELIANCE", "SELL", 10, 2530.0, "2026-11-19 10:05:00"),
    )
    data = payload_from(client.get("/").text)
    assert [a["sym"] for a in data["active"]] == ["INFY", "TCS"]                # longest-held first; the closed trade is not here
    infy = data["active"][0]
    assert infy == {"id": infy["id"], "sym": "INFY", "prod": "CNC", "dir": "LONG", "qty": 20, "entry": 1500.0,
                    "entryTs": "2026-11-18T10:00:00", "date": "2026-11-18", "invested": 30000.0, "stop": None, "type": "",
                    "expiry": None, "expiryExact": False, "expired": False}
    assert data["active"][1]["entry"] == 3200.5 and data["active"][1]["invested"] == 16002.5
    assert data["meta"]["openCount"] == 2 and data["meta"]["tradeTypes"] == ["Swing", "Positional", "F&O", "Investing"]
    assert [t["sym"] for t in data["trades"]] == ["RELIANCE"] and data["trades"][0]["type"] == ""


def test_an_empty_journal_has_no_active_trades(client):
    data = payload_from(client.get("/").text)
    assert data["active"] == [] and data["meta"]["openCount"] == 0


def test_risk_percent_from_settings_reaches_the_page(client):
    assert payload_from(client.get("/").text)["meta"]["riskPercent"] == 1.0     # the documented default
    client.post("/risk-management/settings", data={"capital": "500000", "risk_percent": "0.5"})
    meta = payload_from(client.get("/").text)["meta"]
    assert meta["riskPercent"] == 0.5 and meta["capital"] == 500000


def test_type_and_stop_show_up_in_the_payload(client):
    pid = one_open_lot(client)
    plan(client, pid, {"tradeType": "Swing", "stopLoss": 3100})
    active = payload_from(client.get("/").text)["active"][0]
    assert active["type"] == "Swing" and active["stop"] == 3100.0


# ---------- the endpoint ----------

def test_plan_needs_the_pin(anon):
    r = anon.post("/api/positions/1/plan", json={"tradeType": "Swing"})
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_plan_sets_and_clears_each_field_on_its_own(client):
    pid = one_open_lot(client)
    r = plan(client, pid, {"tradeType": "Positional"})
    assert r.status_code == 200 and r.json() == {"id": pid, "tradeType": "Positional", "stopLoss": None}
    r = plan(client, pid, {"stopLoss": 3100.456})
    assert r.json() == {"id": pid, "tradeType": "Positional", "stopLoss": 3100.46}      # type untouched; price kept to the paisa
    assert plan(client, pid, {"tradeType": "F&O"}).json()["stopLoss"] == 3100.46          # stop untouched
    r = plan(client, pid, {"stopLoss": None})
    assert r.json() == {"id": pid, "tradeType": "F&O", "stopLoss": None}
    r = plan(client, pid, {"tradeType": ""})                                              # empty string clears the type
    assert r.json() == {"id": pid, "tradeType": "", "stopLoss": None}
    assert plan(client, pid, {}).status_code == 200                                       # nothing sent: nothing changes


@pytest.mark.parametrize("body", [
    {"tradeType": "Scalp"}, {"tradeType": "swing"}, {"tradeType": 5}, {"tradeType": "x" * 40},
    {"stopLoss": 0}, {"stopLoss": -5}, {"stopLoss": "abc"}, {"stopLoss": 1e12}, {"stopLoss": True and "NaN"},
])
def test_plan_rejects_bad_input_and_changes_nothing(client, body):
    pid = one_open_lot(client)
    plan(client, pid, {"tradeType": "Swing", "stopLoss": 3000})
    assert plan(client, pid, body).status_code == 422
    assert positions("TCS")[0]["type"] == "Swing" and positions("TCS")[0]["stop"] == 3000.0


def test_plan_rejects_non_finite_numbers(client):
    pid = one_open_lot(client)
    for raw in ('{"stopLoss": NaN}', '{"stopLoss": Infinity}', '{"stopLoss": -Infinity}'):
        r = client.post(f"/api/positions/{pid}/plan", content=raw, headers={"Content-Type": "application/json"})
        assert r.status_code == 422, raw
    assert positions("TCS")[0]["stop"] is None


def test_plan_on_a_missing_position_is_a_404(client):
    assert plan(client, 99999, {"tradeType": "Swing"}).status_code == 404


def test_a_closed_trade_can_have_a_type_but_not_a_stop(client):
    ingest(client, leg("C1", "RELIANCE", "BUY", 10, 2500.0, "2026-11-20 09:20:00"),
           leg("C2", "RELIANCE", "SELL", 10, 2530.0, "2026-11-20 10:05:00"))
    pid = positions("RELIANCE")[0]["id"]
    assert plan(client, pid, {"tradeType": "Investing"}).json()["tradeType"] == "Investing"
    r = plan(client, pid, {"stopLoss": 2400})
    assert r.status_code == 400 and "already closed" in r.json()["detail"]
    assert positions("RELIANCE")[0]["stop"] is None
    assert plan(client, pid, {"stopLoss": None}).status_code == 200                       # clearing is harmless
    assert payload_from(client.get("/").text)["trades"][0]["type"] == "Investing"


def test_user_text_in_a_type_cannot_reach_the_page(client):
    pid = one_open_lot(client)
    assert plan(client, pid, {"tradeType": "</script><script>alert(1)</script>"}).status_code == 422


# ---------- what you typed survives a rebuild ----------

def test_notes_and_rating_survive_a_later_trade_in_the_same_symbol(client):
    """The bug this feature exposed: every ingest rebuilt the symbol's positions and dropped notes."""
    ingest(client, leg("N1", "RELIANCE", "BUY", 10, 2500.0, "2026-11-20 09:20:00"),
           leg("N2", "RELIANCE", "SELL", 10, 2530.0, "2026-11-20 10:05:00"))
    edit(positions("RELIANCE")[0]["id"], notes="waited for the breakout", rating=4, tags=["VWAP Bounce"], trade_type="Swing")
    ingest(client, leg("N3", "RELIANCE", "BUY", 5, 2540.0, "2026-11-23 09:20:00"),
           leg("N4", "RELIANCE", "SELL", 5, 2550.0, "2026-11-23 10:05:00"))
    first, second = positions("RELIANCE")
    assert (first["notes"], first["rating"], first["type"]) == ("waited for the breakout", 4, "Swing")
    assert "VWAP Bounce" in first["tags"]
    assert (second["notes"], second["rating"], second["type"], second["tags"]) == (None, None, None, [])   # not copied onto the new trade


def test_a_stop_and_type_survive_adding_to_a_holding_and_cover_the_new_lot(client):
    pid = one_open_lot(client)
    edit(pid, notes="first buy", rating=4, tags=["Breakout"])
    plan(client, pid, {"tradeType": "Positional", "stopLoss": 3050})
    ingest(client, leg("TCS-B2", "TCS", "BUY", 5, 3300.0, "2026-11-25 10:00:00", product="CNC"))
    first, added = positions("TCS")
    assert first["state"] == "open" and (first["type"], first["stop"]) == ("Positional", 3050.0)
    assert (first["notes"], first["rating"], first["tags"]) == ("first buy", 4, ["Breakout"])
    # one holding, one stop: the lot you add to it takes the holding's stop and type ...
    assert (added["entry_date"], added["type"], added["stop"]) == ("2026-11-25", "Positional", 3050.0)
    # ... but not the notes, rating or tags, which belong to that particular buy
    assert (added["notes"], added["rating"], added["tags"]) == (None, None, [])


def test_an_added_lot_inherits_from_the_latest_lot_that_has_a_value(client):
    one_open_lot(client)
    ingest(client, leg("TCS-B2", "TCS", "BUY", 5, 3300.0, "2026-11-25 10:00:00", product="CNC"))
    first, second = positions("TCS")
    edit(first["id"], stop_loss=3000.0, trade_type="Swing")
    edit(second["id"], stop_loss=3100.0)                                                   # trailed up on the later lot; no type
    ingest(client, leg("TCS-B3", "TCS", "BUY", 2, 3350.0, "2026-11-27 10:00:00", product="CNC"))
    third = positions("TCS")[2]
    assert (third["stop"], third["type"]) == (3100.0, "Swing")                              # newest stop, and the type from the lot that has one


def test_a_new_lot_for_a_different_symbol_inherits_nothing(client):
    pid = one_open_lot(client, "TCS")
    plan(client, pid, {"tradeType": "Swing", "stopLoss": 3000})
    ingest(client, leg("INFY-B2", "INFY", "BUY", 5, 1500.0, "2026-11-25 10:00:00", product="CNC"))
    assert (positions("INFY")[0]["type"], positions("INFY")[0]["stop"]) == (None, None)


# ---------- one holding, one stop ----------

def test_plan_on_an_open_lot_covers_every_lot_of_the_holding(client):
    first = one_open_lot(client)
    ingest(client, leg("TCS-B2", "TCS", "BUY", 5, 3300.0, "2026-11-25 10:00:00", product="CNC"))
    assert plan(client, first, {"tradeType": "Swing", "stopLoss": 3100}).status_code == 200
    assert [(p["type"], p["stop"]) for p in positions("TCS")] == [("Swing", 3100.0), ("Swing", 3100.0)]
    plan(client, positions("TCS")[1]["id"], {"stopLoss": None})                              # any lot's id reaches the whole holding
    assert [p["stop"] for p in positions("TCS")] == [None, None]
    assert [p["type"] for p in positions("TCS")] == ["Swing", "Swing"]


def test_plan_does_not_reach_other_symbols_products_or_closed_trades(client):
    ingest(client, leg("P1", "TCS", "BUY", 10, 3200.0, "2026-11-10 10:00:00", product="CNC"),
           leg("P2", "TCS", "SELL", 10, 3250.0, "2026-11-12 10:00:00", product="CNC"))   # a closed TCS CNC trade
    one_open_lot(client, "TCS", day="2026-11-20")                                            # an open TCS CNC lot after it
    lot = next(p["id"] for p in positions("TCS", "CNC") if p["state"] == "open")
    mis = one_open_lot(client, "TCS", product="MIS", day="2026-11-21")
    other = one_open_lot(client, "INFY")
    plan(client, lot, {"tradeType": "Investing", "stopLoss": 3000})
    by = {(p["state"], p["entry_date"]): p for p in positions("TCS", "CNC")}
    assert by[("closed", "2026-11-10")]["type"] is None
    assert (by[("open", "2026-11-20")]["type"], by[("open", "2026-11-20")]["stop"]) == ("Investing", 3000.0)
    assert positions("TCS", "MIS")[0]["type"] is None and positions("INFY")[0]["type"] is None
    assert mis and other


def test_survives_the_full_recompute_endpoint(client):
    pid = one_open_lot(client)
    plan(client, pid, {"tradeType": "Investing", "stopLoss": 2900})
    assert client.post("/api/positions/recompute", headers=API_KEY).status_code == 200
    assert (positions("TCS")[0]["type"], positions("TCS")[0]["stop"]) == ("Investing", 2900.0)


def test_other_symbols_and_products_are_left_alone(client):
    tcs = one_open_lot(client, "TCS")
    infy = one_open_lot(client, "INFY")
    mis = one_open_lot(client, "TCS", product="MIS", day="2026-11-21")
    plan(client, tcs, {"stopLoss": 3000})
    plan(client, infy, {"stopLoss": 1400})
    plan(client, mis, {"stopLoss": 3190})
    ingest(client, leg("TCS-B9", "TCS", "BUY", 1, 3250.0, "2026-11-26 10:00:00", product="CNC"))
    assert [p["stop"] for p in positions("TCS", "CNC")] == [3000.0, 3000.0]                  # the added lot joins the holding's stop
    assert positions("INFY")[0]["stop"] == 1400.0 and positions("TCS", "MIS")[0]["stop"] == 3190.0


def test_a_partial_sale_keeps_the_stop_on_what_is_left_and_the_type_on_both(client):
    pid = one_open_lot(client)                                                               # 10 shares
    edit(pid, notes="swing idea", rating=3)
    plan(client, pid, {"tradeType": "Swing", "stopLoss": 3050})
    ingest(client, leg("TCS-S1", "TCS", "SELL", 4, 3300.0, "2026-11-24 10:00:00", product="CNC"))
    closed, still_open = sorted(positions("TCS"), key=lambda p: p["state"] != "closed")
    assert (closed["qty"], closed["type"], closed["stop"]) == (4, "Swing", None)             # the closed slice is a swing trade; a stop is moot
    assert (closed["notes"], closed["rating"]) == (None, None)                               # notes stay with the open remainder, not duplicated
    assert (still_open["qty"], still_open["type"], still_open["stop"]) == (6, "Swing", 3050.0)
    assert (still_open["notes"], still_open["rating"]) == ("swing idea", 3)


def test_closing_a_holding_carries_everything_to_the_closed_trade(client):
    pid = one_open_lot(client)
    edit(pid, notes="exit on weakness", rating=5, tags=["Earnings Play"])
    plan(client, pid, {"tradeType": "Positional", "stopLoss": 3050})
    ingest(client, leg("TCS-S2", "TCS", "SELL", 10, 3400.0, "2026-11-27 11:00:00", product="CNC"))
    (closed,) = positions("TCS")
    assert closed["state"] == "closed"
    assert (closed["type"], closed["notes"], closed["rating"]) == ("Positional", "exit on weakness", 5)
    assert "Earnings Play" in closed["tags"]
    assert payload_from(client.get("/").text)["active"] == []                                # no longer active


def test_a_closed_trade_keeps_its_data_when_the_same_stock_is_traded_again_later(client):
    pid = one_open_lot(client)
    ingest(client, leg("TCS-S3", "TCS", "SELL", 10, 3400.0, "2026-11-24 11:00:00", product="CNC"))
    closed_id = positions("TCS")[0]["id"]
    plan(client, closed_id, {"tradeType": "Swing"})
    edit(closed_id, notes="took profit early")
    ingest(client, leg("TCS-B3", "TCS", "BUY", 3, 3350.0, "2026-12-01 10:00:00", product="CNC"))
    closed, reopened = positions("TCS")
    assert (closed["state"], closed["type"], closed["notes"]) == ("closed", "Swing", "took profit early")
    assert (reopened["state"], reopened["type"], reopened["notes"]) == ("open", None, None)


def test_automatic_discipline_tags_are_rederived_not_copied(client):
    ingest(client, leg("D1", "INFY", "BUY", 50, 1500.0, "2026-11-21 11:00:00"),
           leg("D2", "INFY", "SELL", 50, 1496.0, "2026-11-21 11:01:00"))
    edit(positions("INFY")[0]["id"], tags=["Gap Play"])
    ingest(client, leg("D3", "INFY", "BUY", 1, 1490.0, "2026-11-22 11:00:00", product="CNC"))   # other product: no rebuild of the MIS row
    ingest(client, leg("D4", "INFY", "BUY", 1, 1490.0, "2026-11-23 11:00:00"))                  # same product: rebuild
    first = positions("INFY", "MIS")[0]
    assert first["tags"].count("Quick Scalp") == 1 and "Gap Play" in first["tags"]


# ---------- migration ----------

def test_the_new_columns_are_added_to_an_existing_database(tmp_path, monkeypatch):
    from app import database
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:     # a positions table as deployed before this feature
        conn.execute(text("CREATE TABLE positions (id INTEGER PRIMARY KEY, tradingsymbol VARCHAR, charges FLOAT, net_pnl FLOAT, net_pnl_percent FLOAT)"))
        conn.execute(text("INSERT INTO positions (id, tradingsymbol) VALUES (1, 'TCS')"))
    monkeypatch.setattr(database, "engine", engine)
    database.run_migrations()
    database.run_migrations()        # safe to run on every start
    cols = {c["name"] for c in inspect(engine).get_columns("positions")}
    assert {"trade_type", "stop_loss"} <= cols
    with engine.connect() as conn:
        assert conn.execute(text("SELECT trade_type, stop_loss FROM positions")).one() == (None, None)
    engine.dispose()

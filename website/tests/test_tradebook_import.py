import datetime as dt
import json
import re

import pytest

from app import tradebook_import as ti

HEADER = "symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,order_id,order_execution_time"


def row(symbol, side, qty, price, tid, ts, segment="EQ", date="2026-12-01"):
    return f"{symbol},INE000A01000,{date},NSE,{segment},EQ,{side},false,{qty},{price},{tid},O{tid},{ts}"


def csv_bytes(*rows, header=HEADER, bom=True):
    text = "\n".join([header, *rows]) + "\n"
    return (("﻿" if bom else "") + text).encode("utf-8")


def tuesday():
    """An intraday INFY round trip (+100 gross) and a TCS delivery buy, 1 Dec 2026."""
    return csv_bytes(
        row("INFY", "buy", 10, 1500, "T1", "2026-12-01T09:20:15"),
        row("INFY", "sell", 10, 1510, "T2", "2026-12-01T09:45:30"),
        row("TCS", "buy", 5, 3200, "T3", "2026-12-01T11:00:00"),
    )


def upload(client, data, name="tradebook.csv"):
    return client.post("/import", files={"file": (name, data, "text/csv")})


def embedded(html):
    m = re.search(r'<script id="journal-data" type="application/json">(.*?)</script>', html, re.S)
    return json.loads(m.group(1))


# ---------- the parser ----------

def test_parse_reads_fields_and_infers_intraday_from_a_net_zero_day():
    out = ti.parse_tradebook(tuesday())
    assert (out["rows"], out["mis"], out["cnc"]) == (3, 2, 1)
    assert out["dates"] == ["2026-12-01"] and out["warnings"] == []
    infy_buy, infy_sell, tcs = out["trades"]
    assert (infy_buy["product"], infy_sell["product"], tcs["product"]) == ("MIS", "MIS", "CNC")
    assert infy_buy["transaction_type"] == "BUY" and infy_sell["transaction_type"] == "SELL"
    assert infy_buy["exchange_timestamp"] == dt.datetime(2026, 12, 1, 9, 20, 15)
    assert infy_buy["trade_date"] == dt.date(2026, 12, 1)
    assert (infy_buy["quantity"], infy_buy["price"]) == (10.0, 1500.0)
    assert (infy_buy["trade_id"], infy_buy["order_id"], infy_buy["tradingsymbol"]) == ("T1", "OT1", "INFY")


def test_split_fills_of_one_order_still_net_to_zero():
    out = ti.parse_tradebook(csv_bytes(
        row("SBIN", "buy", 6, 820, "A1", "2026-12-01T09:40:00"), row("SBIN", "buy", 4, 820.5, "A2", "2026-12-01T09:40:01"),
        row("SBIN", "sell", 10, 826, "A3", "2026-12-01T10:05:00")))
    assert {t["product"] for t in out["trades"]} == {"MIS"}


def test_day_trade_plus_an_extra_buy_in_the_same_symbol_is_treated_as_delivery():
    out = ti.parse_tradebook(csv_bytes(
        row("ITC", "buy", 10, 420, "B1", "2026-12-01T09:30:00"), row("ITC", "sell", 10, 422, "B2", "2026-12-01T10:00:00"),
        row("ITC", "buy", 5, 421, "B3", "2026-12-01T14:00:00")))
    assert {t["product"] for t in out["trades"]} == {"CNC"}                 # documented limitation, not a crash


def test_the_same_symbol_on_two_days_is_classified_per_day():
    out = ti.parse_tradebook(csv_bytes(
        row("WIPRO", "buy", 10, 280, "C1", "2026-12-01T09:30:00", date="2026-12-01"),
        row("WIPRO", "sell", 10, 283, "C2", "2026-12-01T10:30:00", date="2026-12-01"),
        row("WIPRO", "buy", 7, 281, "C3", "2026-12-02T09:30:00", date="2026-12-02")))
    assert [t["product"] for t in out["trades"]] == ["MIS", "MIS", "CNC"]
    assert out["dates"] == ["2026-12-01", "2026-12-02"]


def test_header_case_spacing_bom_and_blank_lines_are_tolerated():
    text = ("﻿" + HEADER.replace("symbol", " Symbol ").replace("price", "PRICE") + "\n"
            + row("INFY", "BUY", 1, 1500, "D1", "2026-12-01 09:20:15") + "\n\n,,,,,,,,,,,,\n"
            + row("INFY", "SELL", 1, 1501, "D2", "2026-12-01 09:25:00") + "\n")
    out = ti.parse_tradebook(text.encode("utf-8"))
    assert out["rows"] == 2 and out["trades"][0]["exchange_timestamp"] == dt.datetime(2026, 12, 1, 9, 20, 15)


def test_non_equity_segments_are_imported_with_a_warning():
    out = ti.parse_tradebook(csv_bytes(row("NIFTY26DECFUT", "buy", 50, 24000, "E1", "2026-12-01T10:00:00", segment="FO")))
    assert out["rows"] == 1 and "FO" in out["warnings"][0] and "equity" in out["warnings"][0]


@pytest.mark.parametrize("data,expect", [
    (b"", "empty"),
    (HEADER.encode(), "no trades"),
    (b"just,some,columns\n1,2,3\n", "Missing column"),
    (b"\xff\xfe\x00bad", "isn't valid UTF-8"),
    (csv_bytes(row("INFY", "hold", 1, 1500, "F1", "2026-12-01T09:20:15")), "Line 2 (INFY): trade_type"),
    (csv_bytes(row("INFY", "buy", "ten", 1500, "F1", "2026-12-01T09:20:15")), "Line 2 (INFY): quantity or price"),
    (csv_bytes(row("INFY", "buy", 0, 1500, "F1", "2026-12-01T09:20:15")), "must be positive"),
    (csv_bytes(row("INFY", "buy", 1, 1500, "F1", "yesterday")), "couldn't read the date"),
    (csv_bytes(row("INFY", "buy", 1, 1500, "", "2026-12-01T09:20:15")), "can't be empty"),
])
def test_unusable_files_give_a_specific_message(data, expect):
    with pytest.raises(ti.TradebookError) as e:
        ti.parse_tradebook(data)
    assert expect.lower() in str(e.value).lower()


def test_oversized_files_are_refused(monkeypatch):
    monkeypatch.setattr(ti, "MAX_BYTES", 100)
    with pytest.raises(ti.TradebookError, match="larger than"):
        ti.parse_tradebook(tuesday())


# ---------- the page ----------

def test_import_needs_the_pin(anon):
    assert anon.get("/import").status_code == 303
    r = upload(anon, tuesday())
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_import_page_loads_and_is_in_the_sidebar(client):
    r = client.get("/import")
    assert r.status_code == 200 and "Import a Tradebook CSV" in r.text and 'type="file"' in r.text
    assert 'href="/import"' in client.get("/").text


def test_upload_creates_positions_that_show_on_the_dashboard(client):
    r = upload(client, tuesday())
    assert r.status_code == 200
    assert "Imported 3 new trades" in r.text and "Trade date: 2026-12-01" in r.text
    data = embedded(client.get("/").text)
    assert [t["sym"] for t in data["trades"]] == ["INFY"]                  # the TCS buy is still open
    infy = data["trades"][0]
    assert (infy["date"], infy["prod"], infy["dir"], infy["gross"]) == ("2026-12-01", "MIS", "LONG", 100.0)
    assert infy["charges"] > 0 and infy["net"] == round(infy["gross"] - infy["charges"], 2)
    assert infy["entryTs"] == "2026-12-01T09:20:15" and infy["exitTs"] == "2026-12-01T09:45:30"
    assert data["meta"]["openCount"] == 1


def test_uploading_the_same_file_twice_changes_nothing(client):
    upload(client, tuesday())
    before = embedded(client.get("/").text)
    r = upload(client, tuesday())
    assert r.status_code == 200 and "Nothing new to import" in r.text and "Every row was already there" in r.text
    assert embedded(client.get("/").text) == before


def test_a_partly_overlapping_file_only_adds_the_new_trades(client):
    upload(client, tuesday())
    more = csv_bytes(row("TCS", "buy", 5, 3200, "T3", "2026-12-01T11:00:00"),                # already there
                     row("HDFCBANK", "buy", 3, 1700, "T9", "2026-12-01T12:00:00"))
    r = upload(client, more)
    assert "Imported 1 new trade" in r.text and "Already in the journal" in r.text


def test_a_bad_file_is_a_400_with_the_reason_and_changes_nothing(client):
    r = upload(client, b"just,some,columns\n1,2,3\n")
    assert r.status_code == 400 and "Couldn&rsquo;t import that file" in r.text and "trade_id" in r.text
    assert embedded(client.get("/").text)["trades"] == []


def test_text_from_the_file_is_escaped_in_the_error(client):
    r = upload(client, b"<b>x</b>,symbol\n1,2\n")
    assert r.status_code == 400
    assert "<b>x</b>" not in r.text and "&lt;b&gt;x&lt;/b&gt;" in r.text


def test_oversized_upload_is_rejected_cleanly(client, monkeypatch):
    monkeypatch.setattr(ti, "MAX_BYTES", 50)
    r = upload(client, tuesday())
    assert r.status_code == 400 and "larger than" in r.text


def test_equity_charges_warning_is_shown_on_the_page(client):
    r = upload(client, csv_bytes(row("NIFTY26DECFUT", "buy", 50, 24000, "G1", "2026-12-01T10:00:00", segment="FO")))
    assert r.status_code == 200 and "segment(s) other than equity" in r.text

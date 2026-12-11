import datetime as dt
import os
from collections import deque

from sqlalchemy.orm import Session

from . import models
from .charges import estimate_charges

QTY_EPSILON = 1e-6


def ingest_trades(db: Session, trades_data: list[dict]) -> dict:
    """Bulk-import trade legs, skipping ones already imported, then re-run
    FIFO position matching for every symbol/product touched."""
    if not trades_data:
        return {"received": 0, "imported": 0, "skipped": 0}

    incoming_ids = [t["trade_id"] for t in trades_data]
    existing_ids = {
        row[0]
        for row in db.query(models.Trade.trade_id).filter(models.Trade.trade_id.in_(incoming_ids)).all()
    }

    touched = set()
    imported = 0
    for t in trades_data:
        if t["trade_id"] in existing_ids:
            continue
        trade = models.Trade(
            trade_id=t["trade_id"],
            order_id=t["order_id"],
            exchange_order_id=t.get("exchange_order_id"),
            tradingsymbol=t["tradingsymbol"],
            exchange=t["exchange"],
            instrument_token=t.get("instrument_token"),
            product=t["product"],
            transaction_type=t["transaction_type"],
            quantity=t["quantity"],
            price=t["price"],
            order_timestamp=t.get("order_timestamp"),
            exchange_timestamp=t["exchange_timestamp"],
            trade_date=t["trade_date"],
        )
        db.add(trade)
        imported += 1
        touched.add((trade.tradingsymbol, trade.product))

    db.flush()

    for tradingsymbol, product in touched:
        recompute_fifo(db, tradingsymbol, product)

    db.commit()
    return {"received": len(trades_data), "imported": imported, "skipped": len(trades_data) - imported}


def group_by_order(trades: list, descending: bool = False) -> list[dict]:
    """Group raw trade legs by (trade_date, tradingsymbol, product,
    transaction_type), aggregating quantity (sum) and price (quantity-
    weighted average) into one row per symbol per side per day.

    Zerodha's tradebook records each fill separately -- a limit order can
    fill in several pieces, and placing several orders for the same
    symbol through the day (adding to a position, modifying an order,
    etc.) produces several distinct order_ids too. Both fragment the raw
    Trades page and FIFO position matching into many small rows/positions
    for what a trader thinks of as one day's activity in that symbol
    ("I bought RELIANCE today at an average of X"). Grouping by order_id
    alone only clubs partial fills of a single order and misses the
    multi-order case, so the grouping key is the whole day instead.
    A BUY and a SELL on the same day stay separate rows (they're not the
    same trade), and different days/products/symbols are never merged.
    Order within the input list doesn't matter; the result is always
    explicitly sorted by (aggregated) timestamp."""
    groups: dict[tuple, list] = {}
    for t in trades:
        key = (t.trade_date, t.tradingsymbol, t.product, t.transaction_type)
        groups.setdefault(key, []).append(t)

    rows = []
    for legs in groups.values():
        total_qty = sum(l.quantity for l in legs)
        weighted_price = sum(l.quantity * l.price for l in legs) / total_qty
        order_ids = sorted({l.order_id for l in legs})
        rows.append({
            "order_id": order_ids[0] if len(order_ids) == 1 else f"{len(order_ids)} orders",
            "tradingsymbol": legs[0].tradingsymbol,
            "exchange": legs[0].exchange,
            "product": legs[0].product,
            "transaction_type": legs[0].transaction_type,
            "quantity": total_qty,
            "price": weighted_price,
            "exchange_timestamp": max(l.exchange_timestamp for l in legs),
            "trade_date": legs[0].trade_date,
            "fill_count": len(legs),
            "legs": legs,
        })
    rows.sort(key=lambda r: r["exchange_timestamp"], reverse=descending)
    return rows


def recompute_fifo(db: Session, tradingsymbol: str, product: str):
    """Rebuild every position for this symbol/product from its raw trade
    legs using FIFO matching (handles both long and short round trips).
    Partial fills of the same order are clubbed into one logical fill
    first (see group_by_order) so one limit order that filled in several
    pieces doesn't fragment into several tiny positions."""
    raw_legs = (
        db.query(models.Trade)
        .filter(models.Trade.tradingsymbol == tradingsymbol, models.Trade.product == product)
        .all()
    )
    legs = group_by_order(raw_legs)

    stale = (
        db.query(models.Position)
        .filter(models.Position.tradingsymbol == tradingsymbol, models.Position.product == product)
        .all()
    )
    saved = _save_user_data(stale)
    for pos in stale:
        db.delete(pos)
    db.flush()

    buy_queue = deque()   # open LONG entries waiting to be closed by a SELL
    sell_queue = deque()  # open SHORT entries waiting to be closed by a BUY
    new_positions = []

    for leg in legs:
        remaining = leg["quantity"]
        if leg["transaction_type"] == "BUY":
            opposite_queue, same_queue, closes_direction = sell_queue, buy_queue, "SHORT"
        else:
            opposite_queue, same_queue, closes_direction = buy_queue, sell_queue, "LONG"

        while remaining > QTY_EPSILON and opposite_queue:
            chunk = opposite_queue[0]
            matched_qty = min(remaining, chunk["qty"])
            entry_value = matched_qty * chunk["price"]
            exit_value = matched_qty * leg["price"]
            pnl = (exit_value - entry_value) if closes_direction == "LONG" else (entry_value - exit_value)
            pnl_percent = (pnl / entry_value * 100.0) if entry_value else 0.0
            holding_minutes = (leg["exchange_timestamp"] - chunk["time"]).total_seconds() / 60.0

            charge_breakdown = estimate_charges(product, closes_direction, entry_value, exit_value)
            total_charges = charge_breakdown["total"]
            net_pnl = pnl - total_charges
            net_pnl_percent = (net_pnl / entry_value * 100.0) if entry_value else 0.0

            pos = models.Position(
                tradingsymbol=tradingsymbol,
                product=product,
                direction=closes_direction,
                state="closed",
                quantity=matched_qty,
                entry_time=chunk["time"],
                exit_time=leg["exchange_timestamp"],
                entry_date=chunk["date"],
                exit_date=leg["trade_date"],
                entry_value=entry_value,
                exit_value=exit_value,
                entry_price=chunk["price"],
                exit_price=leg["price"],
                pnl=pnl,
                pnl_percent=pnl_percent,
                charges=total_charges,
                net_pnl=net_pnl,
                net_pnl_percent=net_pnl_percent,
                is_win=1 if net_pnl > 0 else 0,
                holding_minutes=holding_minutes,
            )
            pos.entry_trades.extend(chunk["trades"])
            pos.exit_trades.extend(leg["legs"])
            db.add(pos)
            new_positions.append(pos)

            chunk["qty"] -= matched_qty
            remaining -= matched_qty
            if chunk["qty"] <= QTY_EPSILON:
                opposite_queue.popleft()

        if remaining > QTY_EPSILON:
            same_queue.append({
                "qty": remaining, "price": leg["price"], "trades": leg["legs"],
                "time": leg["exchange_timestamp"], "date": leg["trade_date"],
            })

    for chunk in buy_queue:
        pos = models.Position(
            tradingsymbol=tradingsymbol, product=product, direction="LONG", state="open",
            quantity=chunk["qty"], entry_time=chunk["time"], entry_date=chunk["date"],
            entry_value=chunk["qty"] * chunk["price"], entry_price=chunk["price"],
        )
        pos.entry_trades.extend(chunk["trades"])
        db.add(pos)
        new_positions.append(pos)

    for chunk in sell_queue:
        pos = models.Position(
            tradingsymbol=tradingsymbol, product=product, direction="SHORT", state="open",
            quantity=chunk["qty"], entry_time=chunk["time"], entry_date=chunk["date"],
            entry_value=chunk["qty"] * chunk["price"], entry_price=chunk["price"],
        )
        pos.entry_trades.extend(chunk["trades"])
        db.add(pos)
        new_positions.append(pos)

    db.flush()
    _carry_user_data(new_positions, saved)
    _apply_discipline_tags(db, new_positions)
    return new_positions


# ---------------------------------------------------------------------------
# What the user typed survives a rebuild
#
# recompute_fifo throws every position for a symbol/product away and rebuilds
# it from the raw trades, so anything entered on a Position row (notes, rating,
# strategy tags, trade type, stop loss) would vanish the next time that symbol
# trades - e.g. a stop loss set on an open lot disappearing the day you add to
# it. These helpers snapshot that data first and put it back on the rebuilt row
# that stands for the same trade.
#
# "Same trade" = same direction, entry day and exit day (None while open). Within
# one symbol/product that identifies a single entry group matched to a single
# exit group (see group_by_order), so it is stable when quantities change or
# unrelated trades arrive. When an open position later closes, its data moves
# to the closed row that grew out of it (same direction and entry day), and if a
# settlement is undone the reopened position gets its data back. A lot added to a
# holding on a later day inherits the holding's trade type and stop loss, since
# the dashboard shows all lots of a stock as one holding with one stop.
# ---------------------------------------------------------------------------

_USER_FIELDS = ("notes", "rating", "trade_type", "stop_loss")


def _carry_key(pos) -> tuple:
    return (pos.direction, pos.entry_date, pos.exit_date)


def _save_user_data(positions: list) -> dict:
    saved = {}
    for pos in positions:
        data = {f: getattr(pos, f) for f in _USER_FIELDS}
        data["tags"] = [t for t in pos.tags if not t.is_system]  # automatic discipline tags are re-derived
        if any(v not in (None, "", []) for v in data.values()):
            saved.setdefault(_carry_key(pos), data)
    return saved


def _put_user_data(pos, data: dict, fields=None):
    for f in fields or _USER_FIELDS:
        setattr(pos, f, data[f])
    if fields is None:
        for tag in data["tags"]:
            if tag not in pos.tags:
                pos.tags.append(tag)


def _carry_user_data(new_positions: list, saved: dict):
    if not saved:
        return
    used = set()
    for pos in new_positions:                      # same trade, same state
        data = saved.get(_carry_key(pos))
        if data:
            _put_user_data(pos, data)
            used.add(_carry_key(pos))
    for pos in new_positions:                      # an open position that has since closed
        if pos.state != "closed" or _carry_key(pos) in saved:
            continue
        open_key = (pos.direction, pos.entry_date, None)
        data = saved.get(open_key)
        if not data:
            continue
        if open_key in used:
            # The open lot lives on with its notes and stop (partly closed);
            # the closed slice only inherits what kind of trade it was.
            _put_user_data(pos, data, fields=("trade_type",))
        else:
            _put_user_data(pos, data)
            used.add(open_key)
    for pos in new_positions:                      # open positions with no data of their own
        if pos.state != "open" or _carry_key(pos) in saved:
            continue
        reopened = next((k for k in saved if k not in used and k[2] is not None and k[:2] == (pos.direction, pos.entry_date)), None)
        if reopened:                               # a closed trade that is open again (settlement undone)
            _put_user_data(pos, saved[reopened])
            used.add(reopened)
            continue
        # a lot added to a holding: same stop and type as the holding's other lots (the latest one that has them)
        siblings = sorted((k for k in saved if k[2] is None and k[0] == pos.direction), key=lambda k: k[1], reverse=True)
        for field in ("trade_type", "stop_loss"):
            donor = next((saved[k] for k in siblings if saved[k][field] is not None), None)
            if donor:
                setattr(pos, field, donor[field])


def _get_or_create_tag(db: Session, name: str, css_class: str, is_system: bool = False) -> models.Tag:
    tag = db.query(models.Tag).filter_by(name=name).first()
    if not tag:
        tag = models.Tag(name=name, css_class=css_class, is_system=1 if is_system else 0)
        db.add(tag)
        db.flush()
    return tag


def _apply_discipline_tags(db: Session, positions: list):
    """Rule-based flags — a simple, extensible starting point for
    trade-discipline suggestions (see insights.py for the weekly narrative
    digest built on top of these)."""
    big_loss_pct = float(os.environ.get("JOURNAL_BIG_LOSS_PERCENT", "2.0"))

    tag_big_loss = _get_or_create_tag(db, "Big Loss", "tag-loss", is_system=True)
    tag_big_win = _get_or_create_tag(db, "Big Win", "tag-win", is_system=True)
    tag_scalp = _get_or_create_tag(db, "Quick Scalp", "tag-scalp", is_system=True)
    tag_revenge = _get_or_create_tag(db, "Possible Revenge Trade", "tag-revenge", is_system=True)

    for pos in positions:
        if pos.state != "closed":
            continue
        if pos.net_pnl_percent <= -big_loss_pct and tag_big_loss not in pos.tags:
            pos.tags.append(tag_big_loss)
        if pos.net_pnl_percent >= big_loss_pct * 2 and tag_big_win not in pos.tags:
            pos.tags.append(tag_big_win)
        if pos.product == "MIS" and 0 < pos.holding_minutes < 2 and tag_scalp not in pos.tags:
            pos.tags.append(tag_scalp)

    _flag_revenge_trades(db, positions, tag_revenge)
    db.flush()


def _flag_revenge_trades(db: Session, positions: list, tag_revenge: models.Tag):
    """Flag a position entered within 10 minutes of a losing exit on the
    same symbol, with a bigger size than the losing trade — a common
    emotional-trading pattern."""
    for pos in positions:
        if pos.state != "closed" or pos.net_pnl >= 0 or not pos.exit_time:
            continue
        window_end = pos.exit_time + dt.timedelta(minutes=10)
        next_trade = (
            db.query(models.Position)
            .filter(
                models.Position.id != pos.id,
                models.Position.tradingsymbol == pos.tradingsymbol,
                models.Position.entry_time > pos.exit_time,
                models.Position.entry_time <= window_end,
                models.Position.quantity > pos.quantity,
            )
            .first()
        )
        if next_trade and tag_revenge not in next_trade.tags:
            next_trade.tags.append(tag_revenge)

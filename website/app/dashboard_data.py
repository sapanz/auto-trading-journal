"""The data behind the home dashboard.

The page is interactive without round trips: the server embeds every closed
position once (compact records), plus the open ("active") ones, and
static/dashboard_logic.js does the ranges, streaks, what-ifs, stop-loss risk and
so on in the browser. This module only shapes the rows - no statistics are
computed here, so there is a single source of truth for the numbers (the JS,
unit tested in tests/dashboard_logic.test.mjs).
"""
from sqlalchemy.orm import Session, selectinload

from . import models


def _iso(value):
    return value.isoformat(timespec="seconds") if value else None


def position_record(p: models.Position) -> dict:
    """One closed position as the compact record the front end expects.
    `date` is the exit date; timestamps are naive ISO strings."""
    return {
        "id": p.id,
        "sym": p.tradingsymbol,
        "prod": p.product,
        "dir": p.direction,
        "qty": p.quantity,
        "entry": round(p.entry_price or 0.0, 2),
        "exit": round(p.exit_price or 0.0, 2),
        "entryTs": _iso(p.entry_time),
        "exitTs": _iso(p.exit_time),
        "date": p.exit_date.isoformat(),
        "hold": round(p.holding_minutes or 0.0, 1),
        "gross": round(p.pnl or 0.0, 2),
        "charges": round(p.charges or 0.0, 2),
        "net": round(p.net_pnl or 0.0, 2),
        "roi": round(p.net_pnl_percent or 0.0, 2),
        "tags": sorted(t.name for t in p.tags),
        "rating": p.rating,
        "note": p.notes or "",
        "type": p.trade_type or "",
    }


def active_record(p: models.Position) -> dict:
    """One open position. `date` is the entry date; `stop` is the stop-loss
    price or None; `type` is "" until the user picks one."""
    return {
        "id": p.id,
        "sym": p.tradingsymbol,
        "prod": p.product,
        "dir": p.direction,
        "qty": p.quantity,
        "entry": round(p.entry_price or 0.0, 2),
        "entryTs": _iso(p.entry_time),
        "date": p.entry_date.isoformat(),
        "invested": round(p.entry_value or 0.0, 2),
        "stop": round(p.stop_loss, 2) if p.stop_loss else None,
        "type": p.trade_type or "",
    }


def load_open_positions(db: Session) -> list[models.Position]:
    """Open positions, longest-held first (stable, so a row doesn't jump when
    you set its stop loss)."""
    return (
        db.query(models.Position)
        .filter(models.Position.state == "open")
        .order_by(models.Position.entry_time.asc(), models.Position.id.asc())
        .all()
    )


def load_closed_positions(db: Session) -> list[models.Position]:
    """Closed positions, oldest exit first (tags loaded in one extra query
    rather than one per position). Rows without an exit are skipped - a
    closed position always has one, but a malformed row shouldn't take the
    whole page down."""
    return (
        db.query(models.Position)
        .options(selectinload(models.Position.tags))
        .filter(
            models.Position.state == "closed",
            models.Position.exit_date.isnot(None),
            models.Position.exit_time.isnot(None),
        )
        .order_by(models.Position.exit_time.asc(), models.Position.id.asc())
        .all()
    )


def build_payload(db: Session, capital: float = 0.0, risk_percent: float = 1.0) -> dict:
    """{"trades": [...], "active": [...], "meta": {...}} - serialised into the page as JSON."""
    trades = [position_record(p) for p in load_closed_positions(db)]
    active = [active_record(p) for p in load_open_positions(db)]
    return {
        "trades": trades,
        "active": active,
        "meta": {
            "capital": capital if capital and capital > 0 else 0,
            "riskPercent": risk_percent if risk_percent and risk_percent > 0 else 0,
            "openCount": len(active),
            "tradeTypes": list(models.TRADE_TYPES),
        },
    }

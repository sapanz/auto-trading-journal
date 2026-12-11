import datetime as dt
import math
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator

from .models import TRADE_TYPES


class TradeIn(BaseModel):
    """Matches the payload shape the fetcher script (fetcher/fetch_trades.py)
    already sends: {"trades": [...]} with Kite Connect's own field names."""
    trade_id: str
    order_id: str
    exchange_order_id: Optional[str] = None
    tradingsymbol: str
    exchange: str
    instrument_token: Optional[str] = None
    product: str
    transaction_type: str
    quantity: float
    average_price: float
    order_timestamp: Optional[str] = None
    exchange_timestamp: str
    trade_date: Optional[str] = None

    def to_dict(self) -> dict:
        exchange_ts = _parse_dt(self.exchange_timestamp)
        return {
            "trade_id": self.trade_id,
            "order_id": self.order_id,
            "exchange_order_id": self.exchange_order_id,
            "tradingsymbol": self.tradingsymbol,
            "exchange": self.exchange,
            "instrument_token": self.instrument_token,
            "product": self.product,
            "transaction_type": self.transaction_type,
            "quantity": self.quantity,
            "price": self.average_price,
            "order_timestamp": (
                _parse_dt(self.order_timestamp, fallback_date=exchange_ts.date())
                if self.order_timestamp else None
            ),
            "exchange_timestamp": exchange_ts,
            "trade_date": _parse_date(self.trade_date) if self.trade_date else exchange_ts.date(),
        }


class TradesPayload(BaseModel):
    trades: List[TradeIn]


class ReviewIn(BaseModel):
    """Inline edit of a closed trade's note and self-rating from the
    dashboard (the same two fields /positions/{id}/notes edits)."""
    notes: str = Field(default="", max_length=5000)
    rating: Optional[int] = Field(default=None, ge=1, le=5)


def _non_finite_to_text(value):
    """Python's JSON parser accepts NaN/Infinity, but a 422 reply echoes the
    rejected value back and JSON can't encode it - that would be a 500. Handing
    the validator a string instead keeps the reply encodable."""
    if isinstance(value, float) and not math.isfinite(value):
        return "not a finite number"
    return value


class PlanIn(BaseModel):
    """Trade type and stop loss from the dashboard. Only the fields actually
    sent are changed (a null or empty value clears that field), so picking a
    type never touches the stop and vice versa."""
    tradeType: Optional[str] = Field(default=None, max_length=20)
    stopLoss: Optional[float] = Field(default=None, gt=0, lt=1e9, allow_inf_nan=False)

    @field_validator("stopLoss", mode="before")
    @classmethod
    def _finite(cls, value):
        return _non_finite_to_text(value)

    @field_validator("tradeType")
    @classmethod
    def _known_type(cls, value):
        if value in (None, ""):
            return None
        if value not in TRADE_TYPES:
            raise ValueError("Trade type must be one of: " + ", ".join(TRADE_TYPES))
        return value


class SettleIn(BaseModel):
    """How an expired option/future finished: what each unit was worth at
    settlement (0 if it expired worthless) and the day it settled."""
    price: float = Field(ge=0, lt=1e9, allow_inf_nan=False)
    exitDate: dt.date

    @field_validator("price", mode="before")
    @classmethod
    def _finite(cls, value):
        return _non_finite_to_text(value)


def _parse_dt(value: str, fallback_date: Optional[dt.date] = None) -> dt.datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return dt.datetime.strptime(value[:19], fmt)
        except ValueError:
            continue
    # Kite Connect's trades() API sometimes returns order_timestamp as a
    # bare "HH:MM:SS" with no date, for trades placed earlier the same
    # trading day -- combine it with the trade's own exchange-timestamp
    # date rather than failing the whole ingestion batch over a field
    # that isn't used by any matching/charges logic.
    if fallback_date is not None:
        try:
            time_part = dt.datetime.strptime(value[:8], "%H:%M:%S").time()
            return dt.datetime.combine(fallback_date, time_part)
        except ValueError:
            pass
    raise ValueError(f"Unrecognized datetime format: {value!r}")


def _parse_date(value: str) -> dt.date:
    return dt.datetime.strptime(value[:10], "%Y-%m-%d").date()

"""Bulk fundamentals and earnings dates from Yahoo (via yfinance), no account needed.

The stand-in for Finviz Elite when there is no FINVIZ_AUTH_TOKEN. Yahoo's screener returns
250 listings per request, so the whole US market takes a few dozen requests instead of
one per ticker. It has no industry, beta, float, short interest or ownership in bulk;
those stay null. Percentages are stored as fractions, like the Finviz rows.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from pipeline.marketdata.finviz import FundamentalsRow

EXCHANGES = ("NMS", "NGM", "NCM", "NYQ", "ASE")  # Nasdaq tiers, NYSE, NYSE American
SECTORS = (
    "Basic Materials",
    "Communication Services",
    "Consumer Cyclical",
    "Consumer Defensive",
    "Energy",
    "Financial Services",
    "Healthcare",
    "Industrials",
    "Real Estate",
    "Technology",
    "Utilities",
)
_PAGE = 250
_CALENDAR_PAGE = 100
_MAX_PAGES = 40  # a stuck pager must not loop forever
# A complete pull is thousands of names; far fewer means Yahoo changed or throttled us,
# and publishing that would empty the screener.
MIN_ROWS = 1500


class YahooIncompleteError(RuntimeError):
    """Yahoo answered with implausibly few listings."""


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) and v == v else None


def _screen_page(sector: str, offset: int) -> dict[str, Any]:
    import yfinance as yf

    q = yf.EquityQuery
    query = q(
        "and",
        [
            q("eq", ["region", "us"]),
            q("eq", ["sector", sector]),
            q("is-in", ["exchange", *EXCHANGES]),
        ],
    )
    return yf.screen(query, offset=offset, size=_PAGE, sortField="ticker", sortAsc=True)


def fetch_yahoo_fundamentals(
    *, page: Callable[[str, int], dict[str, Any]] = _screen_page, pause_s: float = 0.3
) -> list[FundamentalsRow]:
    """Every US-listed stock Yahoo places in a sector. Raises if any page fails."""
    rows: dict[str, FundamentalsRow] = {}
    for sector in SECTORS:
        for n in range(_MAX_PAGES):
            body = page(sector, n * _PAGE)
            quotes = body.get("quotes") or []
            for quote in quotes:
                ticker = str(quote.get("symbol") or "").strip().upper()
                if not ticker:
                    continue
                change = _num(quote.get("regularMarketChangePercent"))
                rows[ticker] = FundamentalsRow(
                    ticker=ticker,
                    market_cap=_num(quote.get("marketCap")),
                    avg_volume=_num(quote.get("averageDailyVolume3Month")),
                    sector=sector,
                    price=_num(quote.get("regularMarketPrice")),
                    change_pct=change / 100.0 if change is not None else None,
                )
            if not quotes or (n + 1) * _PAGE >= int(body.get("total") or 0):
                break
            time.sleep(pause_s)
    if len(rows) < MIN_ROWS:
        raise YahooIncompleteError(f"Yahoo returned {len(rows)} listings, expected {MIN_ROWS}+")
    return list(rows.values())


def _calendar_page(day: date, offset: int) -> list[tuple[str, date]]:
    import yfinance as yf

    # The end bound is the start of that day, so ask up to the next one; an event at
    # exactly that midnight belongs to the next day, hence the date from the row itself.
    frame = yf.Calendars().get_earnings_calendar(
        filter_most_active=False,
        start=day,
        end=day + timedelta(days=1),
        limit=_CALENDAR_PAGE,
        offset=offset,
    )
    return [(str(t), at.date()) for t, at in frame["Event Start Date"].items() if at == at]


def fetch_yahoo_earnings(
    *,
    ref: date,
    days: int = 30,
    page: Callable[[date, int], list[tuple[str, date]]] = _calendar_page,
    pause_s: float = 0.3,
) -> dict[str, date]:
    """{ticker: next earnings date} over the coming ``days`` (weekdays only)."""
    out: dict[str, date] = {}
    for i in range(days):
        day = ref + timedelta(days=i)
        if day.weekday() >= 5:
            continue
        for n in range(_MAX_PAGES):
            events = page(day, n * _CALENDAR_PAGE)
            for ticker, on in events:
                key = ticker.strip().upper()
                if on >= ref and (key not in out or on < out[key]):
                    out[key] = on
            if len(events) < _CALENDAR_PAGE:
                break
            time.sleep(pause_s)
    return out

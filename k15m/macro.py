"""
Optional macro inputs:

  DxyProvider        US dollar index direction (Yahoo chart API, Stooq fallback)
  EconomicCalendar  free ForexFactory weekly calendar (add-on 1)
  ComexProvider      COMEX gold/silver futures cross-check (add-on 2)

All of them degrade gracefully: if the source cannot be reached the provider
reports "unknown" and the corresponding filter decides what to do with that
(see filters.dxy.fail_open).
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import aiohttp

log = logging.getLogger("k15m.macro")


def _num(value: Any) -> Optional[float]:
    try:
        return float(str(value).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ DXY
class DxyProvider:
    """Direction of the US dollar index (daily close vs previous close)."""

    def __init__(self, cfg: Dict[str, Any], session: aiohttp.ClientSession) -> None:
        self.cfg = cfg or {}
        self.session = session
        self.symbol = str(self.cfg.get("symbol", "DX-Y.NYB"))
        self.direction = "unknown"
        self.value: Optional[float] = None
        self.previous: Optional[float] = None
        self.updated_ts = 0.0
        self.last_error: Optional[str] = None

    async def refresh(self) -> str:
        direction = await self._yahoo()
        if direction == "unknown":
            direction = await self._stooq()
        self.direction = direction
        self.updated_ts = __import__("time").time()
        return direction

    async def _yahoo(self) -> str:
        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{self.symbol}?interval=1d&range=5d"
        )
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    return "unknown"
                payload = await resp.json(content_type=None)
            result = (payload.get("chart") or {}).get("result") or []
            if not result:
                return "unknown"
            closes = [
                c for c in ((result[0].get("indicators", {}).get("quote") or [{}])[0].get("close") or []) if c
            ]
            if len(closes) < 2:
                return "unknown"
            self.previous = float(closes[-2])
            self.value = float(closes[-1])
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            return "unknown"
        return _direction(self.previous, self.value)

    async def _stooq(self) -> str:
        url = "https://stooq.com/q/d/l/?s=dx.f&i=d"
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                text = await resp.text()
            rows = list(csv.DictReader(io.StringIO(text)))
            if len(rows) < 2:
                return "unknown"
            self.previous = _num(rows[-2].get("Close"))
            self.value = _num(rows[-1].get("Close"))
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            return "unknown"
        if self.previous is None or self.value is None:
            return "unknown"
        return _direction(self.previous, self.value)


def _direction(previous: Optional[float], current: Optional[float]) -> str:
    if previous is None or current is None or previous == 0:
        return "unknown"
    change = (current - previous) / previous * 100.0
    if change > 0.05:
        return "up"
    if change < -0.05:
        return "down"
    return "flat"


# ------------------------------------------------------------- calendar
@dataclass
class CalendarEvent:
    title: str
    when: datetime
    impact: str
    country: str = "USD"


class EconomicCalendar:
    """
    Add-on 1: free economic calendar.

    Source: https://nfs.faireconomy.media/ff_calendar_thisweek.json
    (ForexFactory weekly JSON, no API key).  Only USD high-impact events
    matching the configured keywords are considered.
    """

    def __init__(self, cfg: Dict[str, Any], session: aiohttp.ClientSession) -> None:
        self.cfg = cfg or {}
        self.session = session
        self.url = str(self.cfg.get("url", "https://nfs.faireconomy.media/ff_calendar_thisweek.json"))
        self.keywords = [str(k).lower() for k in (self.cfg.get("keywords") or [])]
        self.impacts = [str(i).lower() for i in (self.cfg.get("impact_levels") or ["High"])]
        self.events: List[CalendarEvent] = []
        self.last_error: Optional[str] = None
        self.updated_ts = 0.0

    async def refresh(self) -> List[CalendarEvent]:
        try:
            async with self.session.get(self.url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    self.last_error = f"HTTP {resp.status}"
                    return self.events
                payload = await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            return self.events

        events: List[CalendarEvent] = []
        for item in payload or []:
            if not isinstance(item, dict):
                continue
            country = str(item.get("country", "USD")).upper()
            if country not in ("USD", ""):
                continue
            impact = str(item.get("impact", "")).lower()
            if self.impacts and impact not in self.impacts:
                continue
            title = str(item.get("title", "")).strip()
            if self.keywords and not any(k in title.lower() for k in self.keywords):
                continue
            when = self._parse_time(item.get("date"))
            if when is None:
                continue
            events.append(CalendarEvent(title=title, when=when, impact=impact, country=country))
        self.events = sorted(events, key=lambda e: e.when)
        self.updated_ts = __import__("time").time()
        log.info("economic calendar: %d relevant events loaded", len(self.events))
        return self.events

    @staticmethod
    def _parse_time(raw: Any) -> Optional[datetime]:
        if not raw:
            return None
        text = str(raw).strip().replace("Z", "+00:00")
        for fmt in (None, "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%m-%d-%Y %H:%M"):
            try:
                if fmt is None:
                    value = datetime.fromisoformat(text)
                else:
                    value = datetime.strptime(text, fmt)
                if value.tzinfo is None:
                    value = value.replace(tzinfo=timezone.utc)
                return value
            except ValueError:
                continue
        return None

    def active_events(self, now: Optional[float] = None) -> List[CalendarEvent]:
        """Events inside the pause window around their release time."""
        now_dt = datetime.fromtimestamp(now, tz=timezone.utc) if now else datetime.now(timezone.utc)
        buffer_min = float(self.cfg.get("buffer_minutes", 15))
        window = timedelta(minutes=buffer_min)
        return [e for e in self.events if abs((e.when - now_dt).total_seconds()) <= window.total_seconds()]


# ----------------------------------------------------------------- COMEX
class ComexProvider:
    """
    Add-on 2: COMEX futures cross-check (free delayed daily quotes via Stooq).

    Symbols: gc.f (gold), si.f (silver).  Provider costs are documented in
    the README; this default implementation is the free tier.
    """

    def __init__(self, cfg: Dict[str, Any], session: aiohttp.ClientSession) -> None:
        self.cfg = cfg or {}
        self.session = session
        self.symbols = self.cfg.get("symbols") or {}
        self.moves: Dict[str, Optional[float]] = {}
        self.updated_ts = 0.0

    async def refresh(self) -> Dict[str, Optional[float]]:
        out: Dict[str, Optional[float]] = {}
        for asset, symbol in self.symbols.items():
            out[asset] = await self._move(symbol)
        self.moves = out
        self.updated_ts = __import__("time").time()
        return out

    async def _move(self, symbol: str) -> Optional[float]:
        url = f"https://stooq.com/q/d/l/?s={symbol}&i=d"
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                text = await resp.text()
            rows = list(csv.DictReader(io.StringIO(text)))
            if len(rows) < 2:
                return None
            previous = _num(rows[-2].get("Close"))
            current = _num(rows[-1].get("Close"))
            if not previous or not current:
                return None
            return (current - previous) / previous * 100.0
        except Exception as exc:  # noqa: BLE001
            log.debug("COMEX refresh failed for %s: %s", symbol, exc)
            return None

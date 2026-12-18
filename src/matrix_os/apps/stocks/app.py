"""
Stocks App

Displays stock price and a 1-minute intraday chart.

Data providers (tried in order, no per-day credit budget):
1. Yahoo Finance chart endpoint -- free, no API key, one call returns the
   intraday series and the previous close.
2. TwelveData -- only used if Yahoo fails and `stocks_api_key` is configured.

Refresh cadence is decided locally from the US/Eastern clock: every minute while
the session is open, then slowly overnight/weekends (which also picks up holidays
and late corrections without needing a market-state API).
SQLite caches the last result so a restart shows data immediately.
"""

import logging
import threading
import time
import zoneinfo
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw

from ...core.display import FrameBuffer
from ..base import AppManifest, BaseApp
from ..fonts import get_font
from .db import StockCache, StockData

log = logging.getLogger(__name__)

_stocks_cache: Optional[StockCache] = None
_stocks_cache_lock = threading.Lock()

_EASTERN = zoneinfo.ZoneInfo("America/New_York")
_OPEN_MIN = 9 * 60 + 30
_CLOSE_MIN = 16 * 60
_SESSION_MINUTES = _CLOSE_MIN - _OPEN_MIN  # 390

_OPEN_REFRESH = 60  # seconds, while the market is open
_CLOSED_REFRESH = 30 * 60  # seconds, otherwise
_FAIL_RETRY = 60  # seconds after a failed fetch

_YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
_YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; matrix-os)"}
_HTTP_TIMEOUT = 10

Candle = Tuple[datetime, float, float]  # (ET minute start, open, close)


def _market_is_open(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(_EASTERN)
    minutes = now.hour * 60 + now.minute
    return now.weekday() < 5 and _OPEN_MIN <= minutes < _CLOSE_MIN + 5


def fetch_yahoo(symbol: str) -> Tuple[List[Candle], float]:
    """Latest session's 1-minute candles (regular hours) and the previous close."""
    resp = requests.get(
        _YAHOO_URL.format(symbol=symbol),
        params={"interval": "1m", "range": "1d", "includePrePost": "false"},
        headers=_YAHOO_HEADERS,
        timeout=_HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    result = resp.json()["chart"]["result"][0]
    meta = result["meta"]
    quote = result["indicators"]["quote"][0]

    candles: List[Candle] = []
    for ts, o, c in zip(result.get("timestamp") or [], quote["open"], quote["close"]):
        if o is None or c is None:
            continue
        candles.append((datetime.fromtimestamp(ts, _EASTERN), float(o), float(c)))

    prev_close = meta.get("previousClose") or meta.get("chartPreviousClose")
    if not candles or not prev_close:
        raise ValueError(f"Yahoo returned no usable data for {symbol}")
    return candles, float(prev_close)


def fetch_twelvedata(symbol: str, api_key: str) -> Tuple[List[Candle], float]:
    """Fallback provider. Costs two credits per call, so only used when Yahoo fails."""
    base = "https://api.twelvedata.com"
    ts = requests.get(
        f"{base}/time_series",
        params={
            "symbol": symbol,
            "interval": "1min",
            "outputsize": _SESSION_MINUTES,
            "timezone": "America/New_York",
            "apikey": api_key,
        },
        timeout=_HTTP_TIMEOUT,
    ).json()
    if ts.get("status") == "error" or not ts.get("values"):
        raise ValueError(f"TwelveData: {ts.get('message', 'no data')}")

    values = ts["values"]  # newest first
    latest_day = values[0]["datetime"][:10]
    candles: List[Candle] = []
    for v in reversed(values):
        if not v["datetime"].startswith(latest_day):
            continue
        dt = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=_EASTERN)
        if _OPEN_MIN <= dt.hour * 60 + dt.minute < _CLOSE_MIN:
            candles.append((dt, float(v["open"]), float(v["close"])))

    quote = requests.get(
        f"{base}/quote", params={"symbol": symbol, "apikey": api_key}, timeout=_HTTP_TIMEOUT
    ).json()
    prev_close = quote.get("previous_close")
    if not candles or not prev_close:
        raise ValueError("TwelveData: incomplete data")
    return candles, float(prev_close)


def build_graph(candles: List[Candle], prev_close: float) -> Dict:
    """Downsample a session to 64 columns, 17px high, around the previous close."""
    if not candles:
        return {"values": [], "inflection_pt": 0}

    day = candles[0][0].date()
    by_minute = {c[0].hour * 60 + c[0].minute - _OPEN_MIN: c for c in candles if c[0].date() == day}
    last_minute = max(by_minute)

    width = 64
    samples: List[float] = []
    for idx in range(width):
        target = int(round(idx * (_SESSION_MINUTES - 1) / (width - 1)))
        if target > last_minute:
            break
        # Nearest candle at or before the target (gaps in thin trading)
        m = target
        while m >= 0 and m not in by_minute:
            m -= 1
        if m < 0:
            continue
        candle = by_minute[m]
        samples.append(candle[1] if idx == 0 else candle[2])

    if not samples:
        return {"values": [], "inflection_pt": 0}

    max_val = max(max(samples), prev_close)
    min_val = min(min(samples), prev_close)
    scale = 17 / (max_val - min_val) if max_val != min_val else 1
    inflection_pt = int(round((prev_close - min_val) * scale))
    values = [(x, int((s - min_val) * scale)) for x, s in enumerate(samples)]
    return {"values": values, "inflection_pt": inflection_pt}


class StocksApp(BaseApp):
    """Stock price and chart display."""

    @classmethod
    def get_manifest(cls) -> AppManifest:
        return AppManifest(
            name="Stocks",
            version="2.0.0",
            description="Stock price and chart display",
            framerate=1,
        )

    @classmethod
    def _get_cache(cls) -> StockCache:
        global _stocks_cache
        with _stocks_cache_lock:
            if _stocks_cache is None:
                _stocks_cache = StockCache()
            return _stocks_cache

    def __init__(self, *args, symbol: str = "NVDA", **kwargs):
        super().__init__(*args, **kwargs)

        self._symbol = symbol
        self._api_key = self.get_env("stocks_api_key", "")

        self._current_price: Optional[float] = None
        self._close_price: Optional[float] = None
        self._diff: Optional[float] = None
        self._percent: Optional[float] = None
        self._graph_data: List[tuple] = []
        self._inflection_pt: int = 0

        self._is_fetching = False
        self._next_fetch: float = 0.0
        self._data_lock = threading.Lock()
        self._font = None

    def __getstate__(self):
        state = super().__getstate__()
        state.pop("_data_lock", None)
        return state

    def __setstate__(self, state):
        super().__setstate__(state)
        self._data_lock = threading.Lock()

    def on_start(self) -> None:
        self._font = get_font(self.get_font_path("5x6.bdf"))

        cached = self._get_cache().get(self._symbol)
        if cached:
            with self._data_lock:
                self._current_price = cached.current_price
                self._close_price = cached.close_price
                self._diff = cached.difference
                self._percent = cached.percent
                self._graph_data = [tuple(v) for v in cached.graph_values]
                self._inflection_pt = cached.inflection_pt
            log.info(
                "Loaded cached data for %s: $%.2f (from %s)",
                self._symbol,
                cached.current_price,
                cached.trading_day,
            )
        self._next_fetch = 0.0

    def _fetch_candles(self) -> Tuple[List[Candle], float]:
        try:
            return fetch_yahoo(self._symbol)
        except Exception as e:
            log.warning("%s: Yahoo fetch failed: %s", self._symbol, e)
            if not self._api_key:
                raise
        log.info("%s: falling back to TwelveData", self._symbol)
        return fetch_twelvedata(self._symbol, self._api_key)

    def _refresh(self) -> None:
        """Fetch, publish and cache. Runs on a background thread."""
        delay = _FAIL_RETRY
        try:
            candles, prev_close = self._fetch_candles()
            price = candles[-1][2]
            diff = price - prev_close
            percent = diff / prev_close * 100 if prev_close else 0.0
            graph = build_graph(candles, prev_close)

            with self._data_lock:
                self._current_price = price
                self._close_price = prev_close
                self._diff = diff
                self._percent = percent
                self._graph_data = graph["values"]
                self._inflection_pt = graph["inflection_pt"]

            self._get_cache().set(
                StockData(
                    symbol=self._symbol,
                    current_price=price,
                    close_price=prev_close,
                    difference=diff,
                    percent=percent,
                    inflection_pt=graph["inflection_pt"],
                    graph_values=graph["values"],
                    trading_day=candles[-1][0].strftime("%Y-%m-%d"),
                    updated=time.time(),
                )
            )
            delay = _OPEN_REFRESH if _market_is_open() else _CLOSED_REFRESH
            log.info("Stock data updated: %s = $%.2f (next in %ds)", self._symbol, price, delay)
        except Exception as e:
            log.warning("Stock fetch failed for %s: %s", self._symbol, e)
        finally:
            self._next_fetch = time.time() + delay
            self._is_fetching = False

    def update(self) -> None:
        """Start a background refresh when one is due."""
        if self._is_fetching or time.time() < self._next_fetch:
            return
        self._is_fetching = True
        try:
            threading.Thread(target=self._refresh, daemon=True).start()
        except Exception as e:
            self._is_fetching = False
            log.warning("Could not start stock fetch thread: %s", e)

    def _get_text_width(self, draw: ImageDraw, text: str) -> int:
        """Get text width for right-alignment."""
        bbox = draw.textbbox((0, 0), text, font=self._font)
        return bbox[2] - bbox[0]

    def render(self) -> Optional[FrameBuffer]:
        """Render stock display."""
        self.fb.clear()

        img = Image.new("RGB", (self.width, self.height), (0, 0, 0))
        draw = ImageDraw.Draw(img)

        with self._data_lock:
            white = (255, 255, 255)
            grey = (155, 155, 155)
            green = (0, 255, 0)
            red = (255, 0, 0)
            green_dim = (0, 25, 0)
            red_dim = (25, 0, 0)

            line1_y = -1
            line2_y = 6

            draw.text((1, line1_y), self._symbol, fill=white, font=self._font)

            if self._current_price is not None:
                price_str = "%.2f" % self._current_price
                diff_str = "%.2f" % self._diff
                pct_str = "%.2f%%" % self._percent

                draw.text((1, line2_y), price_str, fill=grey, font=self._font)

                color = green if self._diff >= 0 else red

                diff_width = self._get_text_width(draw, diff_str)
                draw.text((self.width - diff_width, line1_y), diff_str, fill=color, font=self._font)

                pct_width = self._get_text_width(draw, pct_str)
                draw.text((self.width - pct_width, line2_y), pct_str, fill=color, font=self._font)

                y_offset = 31

                # Draw area fills
                for x, y in self._graph_data:
                    if y >= self._inflection_pt:
                        for fill_y in range(self._inflection_pt, y + 1):
                            if 0 <= y_offset - fill_y < self.height:
                                img.putpixel((x, y_offset - fill_y), green_dim)
                    else:
                        for fill_y in range(y, self._inflection_pt + 1):
                            if 0 <= y_offset - fill_y < self.height:
                                img.putpixel((x, y_offset - fill_y), red_dim)

                # Draw connected lines
                num_points = len(self._graph_data)
                for idx, (x, y) in enumerate(self._graph_data):
                    curr_y = y_offset - y

                    if idx < num_points - 1:
                        next_x, next_y = self._graph_data[idx + 1]
                        next_screen_y = y_offset - next_y

                        if y >= self._inflection_pt:
                            line_color = green
                        else:
                            line_color = red

                        inflection_screen_y = y_offset - self._inflection_pt
                        if y >= self._inflection_pt and next_y < self._inflection_pt:
                            draw.line([(x, curr_y), (x, inflection_screen_y)], fill=green)
                            draw.line([(x, inflection_screen_y), (next_x, next_screen_y)], fill=red)
                        elif y < self._inflection_pt and next_y >= self._inflection_pt:
                            draw.line([(x, curr_y), (x, inflection_screen_y)], fill=red)
                            draw.line(
                                [(x, inflection_screen_y), (next_x, next_screen_y)], fill=green
                            )
                        else:
                            draw.line([(x, curr_y), (next_x, next_screen_y)], fill=line_color)
                    else:
                        line_color = green if y >= self._inflection_pt else red
                        if 0 <= curr_y < self.height:
                            img.putpixel((x, curr_y), line_color)
            else:
                draw.text((1, line2_y), "-.--", fill=grey, font=self._font)
                draw.text((50, line1_y), "-.--", fill=grey, font=self._font)
                draw.text((45, line2_y), "-.--%", fill=grey, font=self._font)
                draw.text((13, 19), "No data", fill=grey, font=self._font)

        self.fb.blit(img)
        return self.fb

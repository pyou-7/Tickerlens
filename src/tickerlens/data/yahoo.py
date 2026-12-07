from __future__ import annotations

import concurrent.futures
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

import yfinance as yf

logger = logging.getLogger(__name__)

# yfinance sets no socket timeout of its own — a stalled Yahoo connection
# would block the caller forever. All `.info` reads go through this wrapper.
_YAHOO_TIMEOUT_SECONDS = 15.0
_yahoo_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="yahoo-info"
)


def yahoo_symbol(ticker: str) -> str:
    """Normalize a display ticker to Yahoo Finance's symbol format.

    Yahoo uses hyphens where exchanges/SEC use dots (``BRK.B`` → ``BRK-B``);
    passing the dotted form makes yfinance return an empty ``info`` dict,
    which blanks price and market cap downstream.
    """
    return ticker.upper().strip().replace(".", "-")


def _cache_key(ticker: str) -> str:
    """Cache key for a ticker: Yahoo's symbol form.

    ``BRK.B`` and ``BRK-B`` are the same security — keyed separately they'd
    occupy two cache entries, trigger duplicate Yahoo fetches, and make
    peeks miss depending on which spelling the caller used.
    """
    return yahoo_symbol(ticker)


def _fetch_info(ticker: str) -> dict:
    """Read ``yf.Ticker(ticker).info`` with a hard timeout. Never hangs."""
    symbol = yahoo_symbol(ticker)
    try:
        future = _yahoo_pool.submit(lambda: yf.Ticker(symbol).info)
    except RuntimeError:
        # Executor is shutting down (e.g. a background warmer outliving
        # process teardown) — treat as a timeout; callers never raise.
        raise TimeoutError(f"Yahoo Finance unavailable during shutdown ({ticker})") from None
    try:
        return future.result(timeout=_YAHOO_TIMEOUT_SECONDS)
    except concurrent.futures.TimeoutError:
        logger.warning("Yahoo Finance timed out for %s", ticker)
        raise TimeoutError(f"Yahoo Finance timed out for {ticker}") from None


@dataclass
class QuoteSnapshot:
    ticker: str
    last_price: float | None
    market_cap: float | None
    currency: str | None


def get_quote(ticker: str) -> QuoteSnapshot:
    """Fetch current price and market cap from Yahoo Finance."""
    try:
        info = _fetch_info(ticker)
        price = info.get("currentPrice")
        if price is None:
            price = info.get("regularMarketPrice")
        return QuoteSnapshot(
            ticker=ticker,
            last_price=price,
            market_cap=info.get("marketCap"),
            currency=info.get("currency"),
        )
    except Exception:
        logger.warning("Yahoo Finance quote failed for %s", ticker, exc_info=True)
        return QuoteSnapshot(ticker=ticker, last_price=None, market_cap=None, currency=None)


def get_day_change_pct(ticker: str) -> float | None:
    """Fetch the session day-change percent for a ticker. Never raises."""
    try:
        change = _fetch_info(ticker).get("regularMarketChangePercent")
        return float(change) if change is not None else None
    except Exception:
        logger.warning("Yahoo Finance day-change failed for %s", ticker, exc_info=True)
        return None


class QuoteCache:
    """Thread-safe TTL cache for Yahoo quotes and day-change percents.

    Page renders must not block on repeated network calls (the home page
    renders the 10-stock popular bar on every load), and a transient Yahoo
    failure must not blank previously-good data: on fetch failure the last
    good value is served until it expires, then None. Never raises.
    """

    def __init__(
        self,
        ttl_seconds: float = 300,
        *,
        fetch_quote: Callable[[str], QuoteSnapshot] = get_quote,
        fetch_change_pct: Callable[[str], float | None] = get_day_change_pct,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self._fetch_quote = fetch_quote
        self._fetch_change_pct = fetch_change_pct
        self._clock = clock
        self._lock = threading.Lock()
        self._quotes: dict[str, tuple[float, QuoteSnapshot]] = {}
        self._changes: dict[str, tuple[float, float | None]] = {}

    def _fresh(self, stored_at: float) -> bool:
        return self._clock() - stored_at < self.ttl_seconds

    def quote_fresh(self, ticker: str) -> bool:
        """True when a fresh quote entry exists (even if fields are None)."""
        with self._lock:
            hit = self._quotes.get(_cache_key(ticker))
            return hit is not None and self._fresh(hit[0])

    def change_pct_fresh(self, ticker: str) -> bool:
        """True when a fresh day-change entry exists (even if the value is None)."""
        with self._lock:
            hit = self._changes.get(_cache_key(ticker))
            return hit is not None and self._fresh(hit[0])

    def peek_change_pct(self, ticker: str) -> float | None:
        """Return the cached day-change percent only if fresh; never fetches.

        For render paths that must not block on the network — the caller can
        kick off :func:`warm_change_pct_cache` and serve seed/fallback data
        in the meantime.
        """
        with self._lock:
            hit = self._changes.get(_cache_key(ticker))
            return hit[1] if hit and self._fresh(hit[0]) else None

    def peek_quote(self, ticker: str) -> QuoteSnapshot | None:
        """Return the cached quote only if fresh; never fetches, never raises."""
        with self._lock:
            hit = self._quotes.get(_cache_key(ticker))
            return hit[1] if hit and self._fresh(hit[0]) else None

    def seed_quote(self, ticker: str, snapshot: QuoteSnapshot) -> None:
        """Insert a freshly fetched quote snapshot directly into the cache."""
        with self._lock:
            self._quotes[_cache_key(ticker)] = (self._clock(), snapshot)

    def get_quote(self, ticker: str) -> QuoteSnapshot:
        key = _cache_key(ticker)
        with self._lock:
            hit = self._quotes.get(key)
            if hit and self._fresh(hit[0]):
                return hit[1]
        try:
            quote = self._fetch_quote(ticker)
            with self._lock:
                self._quotes[key] = (self._clock(), quote)
            return quote
        except Exception:
            logger.warning("Cached quote fetch failed for %s", ticker, exc_info=True)
            with self._lock:
                hit = self._quotes.get(key)
                return hit[1] if hit else QuoteSnapshot(
                    ticker=ticker, last_price=None, market_cap=None, currency=None)

    def get_change_pct(self, ticker: str) -> float | None:
        key = _cache_key(ticker)
        with self._lock:
            hit = self._changes.get(key)
            if hit and self._fresh(hit[0]):
                return hit[1]
        try:
            change = self._fetch_change_pct(ticker)
            with self._lock:
                self._changes[key] = (self._clock(), change)
            return change
        except Exception:
            logger.warning("Cached day-change fetch failed for %s", ticker, exc_info=True)
            with self._lock:
                hit = self._changes.get(key)
                return hit[1] if hit else None


# Process-wide cache shared by page renders (5-minute TTL).
_quote_cache = QuoteCache()

# Serializes background warmers so a burst of cold-cache renders spawns one
# refresher thread, not one per request.
_warm_lock = threading.Lock()
_warming = False

_quote_warm_lock = threading.Lock()
_quote_warming = False


def cached_quote(ticker: str) -> QuoteSnapshot:
    """TTL-cached quote; never raises."""
    return _quote_cache.get_quote(ticker)


def peeked_quote(ticker: str) -> QuoteSnapshot | None:
    """Fresh-cached quote snapshot, or None without fetching. Never raises."""
    try:
        return _quote_cache.peek_quote(ticker)
    except Exception:
        logger.warning("Quote cache peek failed for %s", ticker, exc_info=True)
        return None


def cached_day_change_pct(ticker: str) -> float | None:
    """TTL-cached day-change percent; never raises."""
    return _quote_cache.get_change_pct(ticker)


def peeked_day_change_pct(ticker: str) -> float | None:
    """Fresh-cached day-change percent, or None without fetching. Never raises."""
    try:
        return _quote_cache.peek_change_pct(ticker)
    except Exception:
        logger.warning("Quote cache peek failed for %s", ticker, exc_info=True)
        return None


def warm_change_pct_cache(tickers: list[str]) -> None:
    """Refresh day-change percents for ``tickers`` in a background thread.

    Render paths call this, then serve whatever :func:`peeked_day_change_pct`
    (or a static seed) has right now — the page never waits on Yahoo. The
    next render picks up the live values. At most one warmer runs at a time;
    never raises.
    """
    global _warming
    try:
        with _warm_lock:
            if _warming:
                return
            cold = [t for t in tickers if not _quote_cache.change_pct_fresh(t)]
            if not cold:
                return
            _warming = True

        def _run() -> None:
            global _warming
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                    list(pool.map(_quote_cache.get_change_pct, cold))
            except Exception:
                logger.warning("Background day-change warm failed", exc_info=True)
            finally:
                with _warm_lock:
                    _warming = False

        threading.Thread(target=_run, daemon=True, name="yahoo-warm").start()
    except Exception:
        logger.warning("Could not start quote cache warmer", exc_info=True)
        with _warm_lock:
            _warming = False


def warm_quote_cache(tickers: list[str]) -> None:
    """Refresh quotes for ``tickers`` in a background thread. Never raises."""
    global _quote_warming
    try:
        with _quote_warm_lock:
            if _quote_warming:
                return
            cold = [t for t in tickers if not _quote_cache.quote_fresh(t)]
            if not cold:
                return
            _quote_warming = True

        def _run() -> None:
            global _quote_warming
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                    list(pool.map(_quote_cache.get_quote, cold))
            except Exception:
                logger.warning("Background quote warm failed", exc_info=True)
            finally:
                with _quote_warm_lock:
                    _quote_warming = False

        threading.Thread(target=_run, daemon=True, name="yahoo-quote-warm").start()
    except Exception:
        logger.warning("Could not start quote cache warmer", exc_info=True)
        with _quote_warm_lock:
            _quote_warming = False


def seed_quote_cache(ticker: str, snapshot: QuoteSnapshot) -> None:
    """Store a freshly fetched quote snapshot in the process-wide quote cache."""
    _quote_cache.seed_quote(ticker, snapshot)


def batch_fetch_prices(tickers: list[str]) -> dict[str, float]:
    """Fetch latest market prices for many tickers in one batch Yahoo call.

    Returns ``{UPPER_TICKER: price}`` for every ticker with a valid price.
    Much faster than N serial ``.info`` calls (~10s for 300+ stocks). Never raises.
    """
    if not tickers:
        return {}
    sym_to_tickers: dict[str, list[str]] = {}
    for t in tickers:
        upper = t.upper().strip()
        if not upper:
            continue
        sym_to_tickers.setdefault(yahoo_symbol(upper), []).append(upper)
    syms = list(sym_to_tickers.keys())
    if not syms:
        return {}
    try:
        df = yf.download(
            syms,
            period="5d",
            interval="1d",
            progress=False,
            threads=True,
            auto_adjust=False,
        )
        if df is None or df.empty:
            return {}
        close = df["Close"]
        results: dict[str, float] = {}
        if len(syms) == 1:
            series = close.iloc[:, 0] if hasattr(close, "columns") else close
            series = series.dropna()
            if not series.empty:
                val = float(series.iloc[-1])
                if val > 0:
                    for orig in sym_to_tickers[syms[0]]:
                        results[orig] = round(val, 2)
        else:
            latest = close.ffill().iloc[-1]
            for sym, orig_list in sym_to_tickers.items():
                if sym in latest.index:
                    raw = latest[sym]
                    try:
                        val = float(raw)
                    except (TypeError, ValueError):
                        continue
                    if val == val and val > 0:  # not NaN and positive
                        for orig in orig_list:
                            results[orig] = round(val, 2)
        return results
    except Exception:
        logger.warning("Batch Yahoo price fetch failed", exc_info=True)
        return {}


_history_cache_lock = threading.Lock()
_history_cache: dict[tuple[str, str], tuple[float, list[dict[str, object]]]] = {}
_HISTORY_PERIOD_MAP: dict[str, tuple[str, str, float]] = {
    "now": ("1d", "1m", 30.0),
    "1d": ("1d", "5m", 60.0),
    "1m": ("1mo", "1d", 900.0),
    "6m": ("6mo", "1d", 900.0),
    "ytd": ("ytd", "1d", 900.0),
    "1y": ("1y", "1d", 900.0),
    "5y": ("5y", "1wk", 900.0),
}


def get_price_history(ticker: str, range_key: str = "1y") -> list[dict[str, object]]:
    """Return TTL-cached historical or intraday prices ``[{"d": "...", "p": 123.45}, ...]``.

    Supports ``now`` (1m live ticks, 30s TTL), ``1d`` (5m intraday, 60s TTL),
    ``1m``, ``6m``, ``ytd``, ``1y``, ``5y``. Never raises (returns ``[]`` on failure).
    """
    rk = range_key.lower() if range_key else "1y"
    period, interval, ttl = _HISTORY_PERIOD_MAP.get(rk, ("1y", "1d", 900.0))
    intraday = rk in ("now", "1d")
    sym = yahoo_symbol(ticker)
    cache_key = (sym, rk)
    now = time.monotonic()
    with _history_cache_lock:
        hit = _history_cache.get(cache_key)
        if hit is not None and (now - hit[0]) < ttl:
            return hit[1]

    def _fetch() -> list[dict[str, object]]:
        hist = yf.Ticker(sym).history(
            period=period,
            interval=interval,
            auto_adjust=True,
            prepost=(rk == "now"),
        )
        if hist is None or hist.empty or "Close" not in hist.columns:
            return []
        series = hist["Close"].dropna()
        pts: list[dict[str, object]] = []
        for idx, val in series.items():
            try:
                price = round(float(val), 2)
                if price > 0:
                    label = idx.strftime("%b %d, %H:%M") if intraday else idx.strftime("%Y-%m-%d")
                    pts.append({"d": label, "p": price})
            except (TypeError, ValueError):
                continue
        return pts

    try:
        future = _yahoo_pool.submit(_fetch)
        pts = future.result(timeout=_YAHOO_TIMEOUT_SECONDS)
    except Exception:
        logger.warning("Yahoo price history failed for %s (%s)", ticker, rk, exc_info=True)
        return []

    if pts:
        with _history_cache_lock:
            _history_cache[cache_key] = (time.monotonic(), pts)
    return pts

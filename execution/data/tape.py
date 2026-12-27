#!/usr/bin/env python3
"""
execution/tape.py - the 4-second NSE microstructure tape: record, research, verify.

WHY THIS IS THE BASE
--------------------
`guardian.py` already polls every 4 s (`--poll 4.0`) and already receives spot LTP, option
bid/ask/ltp and OI on every tick. It throws all of it away. Meanwhile every rupee figure in
this system rests on prior parameters because the repo contains no price data at all.

At 4 s a 5-minute candle has 75 observations. That is a genuinely different dataset from the
5-minute bars every Indian retail tool works with: it sees order-flow imbalance, quote
flicker and OI drift *inside* the candle that bar-based features cannot represent.

So this module does three things, in order of importance:
  1. RECORD  - append the tick to SQLite, fail-safe, ~microseconds, from the guardian loop.
  2. RESEARCH - turn the tape into (feature, forward-return) pairs with NO lookahead.
  3. VERIFY  - score a predictor honestly: AUC, and the hit-rate it must beat to pay for
               friction (the MC's `required_edge()` is ~0.515 on a 1-lot NIFTY ATM trade).

The self-check proves the harness can FIND a real edge and will NOT invent one:
    python execution/tape.py --selfcheck

DESIGN CONSTRAINTS (deliberate)
-------------------------------
* No new dependency: sqlite3 + numpy only.
* Recording can never raise into the guardian loop - a data problem must never stop a stop-loss.
* One row per (day, symbol, ts) - re-recording the same tick is a no-op, so a restarted
  guardian does not double-count overnight.
* Rows are stored only inside `SESSION_WINDOW` (09:00..15:35 IST, Mon-Fri). A Guardian left
  running after the close polls a frozen book: 2026-12-04 held 4,971 such rows (22.6%).
* A depth row needs size on BOTH sides. One-sided depth (3,415 vs 3,074 rows on 2026-12-04)
  reads as a +/-1 imbalance that never existed.
* An index's own spot book has no traded size, so an index row's `l1_imb` is measured on the
  front-month index future instead (`live_kite_feed._index_fut_l1`, `l1_source` in `extra_json`).
  That covers the briefing snapshot rows only (NIFTY, BANKNIFTY, ~1/min): the 4 s `tick()` rows
  and FINNIFTY still carry no index depth, and no report reads `extra_json` yet.
* `report` scores only the rows that MEASURED a field. `build_dataset` copies a 1-minute
  snapshot forward across the 4 s rows (up to 300 s), so scoring every row counts one quote
  up to 75 times and prints the AUC of a duplicated plateau; the copied rows are left out and
  their count is printed instead (`_measured_rows_mask`).
* WAL + synchronous=NORMAL: a 4 s cadence at ~20 symbols is ~430k rows/day; WAL keeps the
  fsync cost off the exit path.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date as _date, datetime, time as _time, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

try:  # IST is available everywhere this module is used, but stay importable standalone.
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = None

BAR_SECONDS = 300.0
BARS_PER_DAY = 75
SESSION_OPEN = _time(9, 15)
SESSION_CLOSE = _time(15, 30)


# --------------------------------------------------------------------------- #
# 1. Storage
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS ticks (
    day           TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    ts            REAL NOT NULL,          -- epoch seconds (UTC), monotonic per day
    hhmm          TEXT,                   -- IST wall clock, for eyeballing
    spot          REAL,                   -- underlying LTP
    vwap          REAL,                   -- session VWAP as reported at that instant
    prev_close    REAL,
    bid           REAL,                   -- quote under observation (option or spot)
    ask           REAL,
    ltp           REAL,
    oi            INTEGER,
    bid_qty5      INTEGER,                -- summed 5-level depth, when available
    ask_qty5      INTEGER,
    l1_imb        REAL,                   -- (bid5-ask5)/(bid5+ask5) in [-1,1]
    buy_qty       INTEGER,                -- session cumulative buy qty
    sell_qty      INTEGER,
    aggressor     REAL,                   -- buy/(buy+sell) in [0,1]
    atm_strike    REAL,
    atm_iv        REAL,
    extra_json    TEXT,
    PRIMARY KEY (day, symbol, ts)
);
CREATE INDEX IF NOT EXISTS idx_ticks_lookup ON ticks(symbol, day, ts);
"""

_NUMERIC_COLS = (
    "spot", "vwap", "prev_close", "bid", "ask", "ltp", "oi",
    "bid_qty5", "ask_qty5", "l1_imb", "buy_qty", "sell_qty", "aggressor",
    "atm_strike", "atm_iv",
)

# Rows outside this IST window are not stored. 09:00 keeps the pre-open ATO/IEP auction,
# 15:35 keeps the closing trades; 15:30..17:21 is a frozen book (2026-12-04 recorded
# 4,971 such rows = 22.6% of that partition).
SESSION_WINDOW = ("09:00", "15:35")


class TapeRecorder:
    """Append-only 4-second tape writer. Never raises into the caller.

    Usage in a poll loop::

        tape = TapeRecorder("runtime/tape")
        ... every 4 s ...
        tape.tick("NIFTY", ts, spot=..., bid=..., ask=..., ltp=..., oi=...)
        tape.flush()          # or let flush_every handle it
        tape.close()
    """

    def __init__(self, root: Path | str, flush_every: int = 30) -> None:
        self.root = Path(root)
        self.flush_every = max(1, int(flush_every))
        self._conn: Optional[sqlite3.Connection] = None
        self._pending = 0
        self.errors = 0
        self.written = 0
        self._day: Optional[str] = None

    # -- lifecycle ---------------------------------------------------------- #
    def _ensure(self, day_ist: str) -> sqlite3.Connection:
        if self._conn is not None and self._day == day_ist:
            return self._conn
        self.close()
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"tape_{day_ist}.db"
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        conn.commit()
        self._conn = conn
        self._day = day_ist
        return conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.commit()
                self._conn.close()
            except Exception:
                pass
        self._conn = None
        self._pending = 0
        self._day = None

    def __enter__(self) -> "TapeRecorder":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- write -------------------------------------------------------------- #
    def tick(self, symbol: str, ts: float, **fields: Any) -> bool:
        """Records one sample. Returns True if stored; never raises.

        A sample outside `SESSION_WINDOW` on a weekday is not stored (a Guardian left
        running after the close polls a frozen book, and those rows poison any AUC).
        """
        if not _in_session_window(ts):
            return False
        try:
            day_ist = _day_ist(ts)
            row = {c: fields.get(c) for c in _NUMERIC_COLS}
            _drop_one_sided_depth(row)
            if row["bid_qty5"] is not None and row["ask_qty5"] is not None and row["l1_imb"] is None:
                tot = float(row["bid_qty5"]) + float(row["ask_qty5"])
                row["l1_imb"] = ((float(row["bid_qty5"]) - float(row["ask_qty5"])) / tot) if tot > 0 else 0.0
            if row["aggressor"] is None and row["buy_qty"] and row["sell_qty"]:
                tot = float(row["buy_qty"]) + float(row["sell_qty"])
                row["aggressor"] = (float(row["buy_qty"]) / tot) if tot > 0 else 0.5
            hhmm = _hhmm_ist(ts)
            conn = self._ensure(day_ist)
            conn.execute(
                f"""INSERT OR REPLACE INTO ticks
                    (day, symbol, ts, hhmm, {', '.join(_NUMERIC_COLS)}, extra_json)
                    VALUES (?, ?, ?, ?, {', '.join('?' * len(_NUMERIC_COLS))}, ?)""",
                (
                    day_ist,
                    str(symbol).upper(),
                    float(ts),
                    hhmm,
                    *[row[c] for c in _NUMERIC_COLS],
                    fields.get("extra_json"),
                ),
            )
            self.written += 1
            self._pending += 1
            if self._pending >= self.flush_every:
                self.flush()
            return True
        except Exception:
            self.errors += 1
            return False

    def record_snapshot(self, snap: Any, ts: Optional[float] = None) -> bool:
        """Convenience: record a LiveMarketSnapshot (spot + nearest ATM quote + ATM IV/parity)."""
        try:
            t = float(ts if ts is not None else getattr(snap, "fetched_at", time.time()))
            bid5 = sum(q for _, q in (getattr(snap, "spot_bid_depth", None) or []))
            ask5 = sum(q for _, q in (getattr(snap, "spot_ask_depth", None) or []))
            spot = float(getattr(snap, "spot_price", 0.0) or 0.0)
            atm = None
            chain = getattr(snap, "chain", None) or []
            if chain and spot > 0:
                atm = min(chain, key=lambda s: abs(float(s.strike) - spot))
            l1_book = str(getattr(snap, "l1_source", "spot") or "spot")
            atm_iv: Optional[float] = None
            extra_payload: Dict[str, Any] = {}
            if l1_book != "spot":
                extra_payload["l1"] = l1_book
            if atm is not None:
                c_iv = float(getattr(atm, "call_iv", 0.0) or 0.0)
                p_iv = float(getattr(atm, "put_iv", 0.0) or 0.0)
                if c_iv > 1.5:
                    c_iv /= 100.0
                if p_iv > 1.5:
                    p_iv /= 100.0
                ivs = [v for v in (c_iv, p_iv) if 0.02 <= v <= 3.0]
                eff_dte = 1.0
                try:
                    from execution.analytics.greeks_gex import effective_dte_days
                    from execution.core import trading_calendar as _tc

                    dt_ist = datetime.fromtimestamp(t, tz=IST) if IST else datetime.fromtimestamp(t)
                    dt_day = dt_ist.date()
                    exp_str = str(getattr(snap, "expiry", "") or "").strip()
                    t_days: Optional[int] = None
                    if exp_str:
                        try:
                            exp_d = _date.fromisoformat(exp_str[:10])
                            if exp_d <= dt_day:
                                t_days = 0
                            else:
                                cal_holidays = getattr(self, "_cal_holidays", None)
                                if cal_holidays is None:
                                    try:
                                        cal_holidays = _tc.holidays()
                                    except Exception:
                                        cal_holidays = frozenset()
                                    self._cal_holidays = cal_holidays
                                t_days = 0
                                cur = dt_day + timedelta(days=1)
                                while cur <= exp_d:
                                    if cur.weekday() < 5 and cur not in cal_holidays:
                                        t_days += 1
                                    cur += timedelta(days=1)
                        except ValueError:
                            t_days = None
                    eff_dte = float(effective_dte_days(t_days, now_ist=dt_ist))
                except Exception:
                    eff_dte = 1.0
                if not ivs and spot > 0:
                    try:
                        from execution.analytics.greeks_gex import FrontierAnalyticsEngine

                        c_px = float(getattr(atm, "call_ltp", 0.0) or 0.0)
                        if c_px <= 0.0:
                            cb, ca = float(getattr(atm, "call_bid", 0.0) or 0.0), float(getattr(atm, "call_ask", 0.0) or 0.0)
                            if cb > 0 and ca > 0:
                                c_px = 0.5 * (cb + ca)
                        if c_px > 0.0:
                            solved = FrontierAnalyticsEngine.solve_effective_iv(
                                market_price=c_px,
                                spot=spot,
                                strike=float(atm.strike),
                                dte=eff_dte,
                                option_type="CE",
                                default_iv=0.0,
                            )
                            if 0.02 <= solved <= 3.0:
                                ivs = [solved]
                    except Exception:
                        pass
                if ivs:
                    atm_iv = round(sum(ivs) / len(ivs), 4)
                c_b = float(getattr(atm, "call_bid", 0.0) or 0.0)
                c_a = float(getattr(atm, "call_ask", 0.0) or 0.0)
                p_b = float(getattr(atm, "put_bid", 0.0) or 0.0)
                p_a = float(getattr(atm, "put_ask", 0.0) or 0.0)
                c_mid = 0.5 * (c_b + c_a) if (c_b > 0 and c_a > 0) else float(getattr(atm, "call_ltp", 0.0) or 0.0)
                p_mid = 0.5 * (p_b + p_a) if (p_b > 0 and p_a > 0) else float(getattr(atm, "put_ltp", 0.0) or 0.0)
                if c_mid > 0 and p_mid > 0:
                    extra_payload["f_syn"] = round(
                        float(atm.strike) + math.exp(0.053 * max(0.0, eff_dte) / 365.0) * (c_mid - p_mid),
                        2,
                    )
                if ivs and c_iv > 0:
                    extra_payload["atm_call_iv"] = round(c_iv, 4)
                if ivs and p_iv > 0:
                    extra_payload["atm_put_iv"] = round(p_iv, 4)

            return self.tick(
                getattr(snap, "symbol", "?"),
                t,
                spot=spot,
                vwap=float(getattr(snap, "vwap_live", 0.0) or 0.0),
                prev_close=float(getattr(snap, "prev_close", 0.0) or 0.0),
                bid=float(getattr(atm, "call_bid", 0.0)) if atm else None,
                ask=float(getattr(atm, "call_ask", 0.0)) if atm else None,
                ltp=float(getattr(atm, "call_ltp", 0.0)) if atm else None,
                oi=int(getattr(atm, "call_oi", 0)) if atm else None,
                bid_qty5=bid5 or None,
                ask_qty5=ask5 or None,
                buy_qty=int(getattr(snap, "spot_buy_qty", 0) or 0) or None,
                sell_qty=int(getattr(snap, "spot_sell_qty", 0) or 0) or None,
                atm_strike=float(atm.strike) if atm else None,
                atm_iv=atm_iv,
                # Tag the book only when it is NOT the index spot book: the spot book has no
                # traded size, so an index row's imbalance is measured on NIFTY-FUT instead.
                # NULL means the spot book (or a row written before 2026-12-05), and a stock
                # row keeps the `{"opt": ...}` tag `guardian._record_tape` already put there.
                extra_json=(json.dumps(extra_payload) if extra_payload else None),
            )
        except Exception:
            self.errors += 1
            return False

    def flush(self) -> None:
        if self._conn is not None:
            try:
                self._conn.commit()
            except Exception:
                self.errors += 1
        self._pending = 0


# --------------------------------------------------------------------------- #
# 2. Loading & dataset construction
# --------------------------------------------------------------------------- #
def _in_session_window(ts: float) -> bool:
    dt = datetime.fromtimestamp(float(ts), tz=IST) if IST else datetime.utcfromtimestamp(float(ts))
    if dt.weekday() >= 5:
        return False
    return SESSION_WINDOW[0] <= dt.strftime("%H:%M") <= SESSION_WINDOW[1]


def _drop_one_sided_depth(row: Dict[str, Any]) -> None:
    """Stores no depth row unless BOTH sides carry size.

    2026-12-04 has 3,415 `bid_qty5` rows against 3,074 `ask_qty5`: an imbalance built
    from one side alone runs to +/-1 and reads as a huge imbalance that never existed.
    An index spot book is zero-size on purpose; that must stay missing, not become 0.
    """
    b5, a5 = row.get("bid_qty5"), row.get("ask_qty5")
    if b5 is None and a5 is None:
        return
    if b5 is None or a5 is None or float(b5) <= 0.0 or float(a5) <= 0.0:
        row["bid_qty5"] = None
        row["ask_qty5"] = None
        row["l1_imb"] = None


def _day_ist(ts: float) -> str:
    dt = datetime.fromtimestamp(float(ts), tz=IST) if IST else datetime.utcfromtimestamp(float(ts))
    return dt.strftime("%Y-%m-%d")


def _hhmm_ist(ts: float) -> str:
    dt = datetime.fromtimestamp(float(ts), tz=IST) if IST else datetime.utcfromtimestamp(float(ts))
    return dt.strftime("%H:%M:%S")


def load_ticks(db_path: Path | str, symbol: Optional[str] = None) -> Dict[str, np.ndarray]:
    """Reads a tape file into column arrays, ordered by time."""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cols = ("ts",) + _NUMERIC_COLS
        q = f"SELECT {', '.join(cols)} FROM ticks"
        args: Tuple[Any, ...] = ()
        if symbol:
            q += " WHERE symbol = ?"
            args = (str(symbol).upper(),)
        q += " ORDER BY ts"
        rows = conn.execute(q, args).fetchall()
    finally:
        conn.close()
    out: Dict[str, np.ndarray] = {}
    for i, c in enumerate(cols):
        out[c] = np.asarray([r[i] for r in rows], dtype=np.float64)
    return out


def load_tape(path: Path | str, symbol: Optional[str] = None) -> Dict[str, np.ndarray]:
    """Loads one partition file OR a whole tape directory and concatenates it in time order.

    Research needs weeks of data but the recorder partitions per IST day; reading a single
    file would silently answer every question with one session.
    """
    p = Path(path)
    files = sorted(p.glob("tape_*.db")) if p.is_dir() else [p]
    parts = [load_ticks(f, symbol) for f in files if f.exists()]
    parts = [x for x in parts if x["ts"].size]
    if not parts:
        raise FileNotFoundError(f"no tape rows under {p}")
    out = {k: np.concatenate([x[k] for x in parts]) for k in parts[0]}
    order = np.argsort(out["ts"], kind="mergesort")
    return {k: v[order] for k, v in out.items()}


def _causal_ffill_session(
    arr: np.ndarray,
    ts: np.ndarray,
    max_gap_s: float = 300.0,
    positive_only: bool = False,
) -> np.ndarray:
    """Strictly causal forward-fill within the same session (resets across >max_gap_s breaks)."""
    out = np.asarray(arr, dtype=np.float64).copy()
    last = np.nan
    prev_t = -math.inf
    for i in range(out.size):
        t = float(ts[i])
        if (t - prev_t) > max_gap_s:
            last = np.nan
        prev_t = t
        val = out[i]
        ok = math.isfinite(val) and ((not positive_only) or (val > 0.0))
        if ok:
            last = val
        elif math.isfinite(last):
            out[i] = last
    return out


def build_dataset(
    tape: Dict[str, np.ndarray],
    horizon_seconds: float = 1800.0,
    feature_cols: Sequence[str] = ("l1_imb", "aggressor"),
    lookback: int = 3,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(X, y, ts) where y = sign of the forward spot return over `horizon_seconds`.

    Lookahead discipline: every feature at row i uses only rows <= i (a trailing mean over
    `lookback` samples). Sparse 15s snapshot fields (l1_imb, aggressor, vwap) are forward-filled
    strictly causally within the same session across intermediate 4s spot ticks. The label uses
    the first sample at or after `ts_i + horizon`, which is the price you could actually have
    exited into. Rows without a complete future are dropped.
    """
    ts = np.asarray(tape["ts"], dtype=np.float64)
    spot = np.asarray(tape["spot"], dtype=np.float64)
    if ts.size < 10 or np.sum(spot > 0) < 10:
        return np.zeros((0, 0)), np.zeros(0), np.zeros(0)

    # Feature matrix: trailing mean of each feature (causal) + normalised distance from VWAP.
    feats: List[np.ndarray] = []
    for c in feature_cols:
        raw_v = np.asarray(tape.get(c, np.zeros_like(spot)), dtype=np.float64)
        v = _causal_ffill_session(raw_v, ts)
        v = np.nan_to_num(v, nan=0.0, posinf=0.0, neginf=0.0)
        if lookback > 1:
            cs = np.cumsum(np.insert(v, 0, 0.0))
            ma = (cs[lookback:] - cs[:-lookback]) / lookback
            ma = np.concatenate([np.full(lookback - 1, v[0] if v.size else 0.0), ma])
        else:
            ma = v
        feats.append(ma)
    raw_vwap = np.asarray(tape.get("vwap", np.zeros_like(spot)), dtype=np.float64)
    vwap = _causal_ffill_session(raw_vwap, ts, positive_only=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        vwap_dist = np.where((vwap > 0) & (spot > 0), (spot - vwap) / spot, 0.0)
    feats.append(np.nan_to_num(vwap_dist, nan=0.0))
    X = np.column_stack(feats) if feats else np.zeros((ts.size, 0))

    # Forward label on the same symbol's spot.
    idx_future = np.searchsorted(ts, ts + float(horizon_seconds), side="left")
    valid = idx_future < ts.size
    y = np.sign(spot[np.clip(idx_future, 0, ts.size - 1)] - spot) * valid
    keep = valid & (spot > 0) & (y != 0)
    return X[keep], y[keep], ts[keep]


def auc_score(scores: np.ndarray, labels: np.ndarray) -> float:
    """Mann-Whitney AUC with tie-averaged ranks (no scipy). 0.5 = no information."""
    s = np.asarray(scores, dtype=np.float64)
    lab = np.asarray(labels, dtype=np.float64)
    if s.size == 0 or s.size != lab.size:
        return 0.5
    pos = lab > 0
    n_pos = int(pos.sum())
    n_neg = int((~pos).sum())
    if n_pos == 0 or n_neg == 0:
        return 0.5
    order = np.argsort(s, kind="mergesort")
    ranks = np.empty(s.size, dtype=np.float64)
    ranks[order] = np.arange(1, s.size + 1, dtype=np.float64)
    # average ranks within tie groups
    ss = s[order]
    i = 0
    while i < ss.size:
        j = i
        while j + 1 < ss.size and ss[j + 1] == ss[i]:
            j += 1
        if j > i:
            avg = (i + j + 2) / 2.0
            ranks[order[i : j + 1]] = avg
        i = j + 1
    u = ranks[pos].sum() - n_pos * (n_pos + 1) / 2.0
    return float(u / (n_pos * n_neg))


def directional_hit_rate(
    score: np.ndarray, y: np.ndarray, threshold: Optional[float] = None
) -> Dict[str, float]:
    """Hit rate going long above the threshold and short below it.

    The threshold must be feature-specific. A zero cut-off silently degenerates for a feature
    that is never negative (e.g. `aggressor` in [0,1] is always > 0), turning the metric into a
    long-only buy-and-hold rate that reads ~0.38 while AUC reads 0.86. Default: median split.
    """
    if score.size == 0:
        return {"signals": 0.0, "hit_rate": float("nan")}
    thr = float(np.median(score)) if threshold is None else float(threshold)
    long_mask = score > thr
    short_mask = score < thr
    n = int(long_mask.sum() + short_mask.sum())
    if n == 0:
        return {"signals": 0.0, "hit_rate": float("nan")}
    hits = int((y[long_mask] > 0).sum() + (y[short_mask] < 0).sum())
    return {"signals": float(n), "hit_rate": round(hits / n, 4)}


# --------------------------------------------------------------------------- #
# 3. Synthetic NSE session (offline verification - NOT market data)
# --------------------------------------------------------------------------- #
def _u_shape_weights(n: int = BARS_PER_DAY) -> np.ndarray:
    """NSE intraday variance share per 5-min bar: heavy open, lull, heavy close."""
    knots_min = np.array([0, 15, 45, 75, 135, 195, 255, 285, 315, 345, 360, 375], float)
    knots_vol = np.array([2.3, 1.6, 1.2, 1.0, 0.8, 0.72, 0.8, 0.95, 1.1, 1.3, 1.45, 1.7], float)
    t_mid = (np.arange(n) + 0.5) * (375.0 / n)
    vol = np.exp(np.interp(t_mid, knots_min, np.log(knots_vol)))
    w = vol ** 2
    return w / w.sum()


def synthesize_session(
    day: str = "2026-12-02",
    spot0: float = 25_000.0,
    daily_vol: float = 0.0075,
    tick_seconds: float = 4.0,
    seed: int = 7,
    plant_edge: float = 0.0,
    fat_tail_df: float = 6.0,
) -> Dict[str, np.ndarray]:
    """Builds a 4-second tape for one NSE session with a KNOWN generative process.

    `plant_edge` > 0 injects a latent flow state that drives BOTH the L1 imbalance feature and
    the next-30-minute drift. This is how the research harness is proven to detect a real,
    non-lookahead edge instead of manufacturing one. `plant_edge = 0` is the null.
    """
    rng = np.random.default_rng(seed)
    n_bars = BARS_PER_DAY
    ticks_per_bar = max(1, int(round(BAR_SECONDS / tick_seconds)))
    n = n_bars * ticks_per_bar

    w = np.repeat(_u_shape_weights(n_bars) / ticks_per_bar, ticks_per_bar)
    sigma = daily_vol * np.sqrt(w)                      # per-tick sigma
    t_df = rng.standard_t(fat_tail_df, size=n) / math.sqrt(fat_tail_df / (fat_tail_df - 2.0))

    # Latent flow state: persistent, unobserved, drives imbalance and future drift.
    flow = np.zeros(n)
    rho = 0.9995
    for i in range(1, n):
        flow[i] = rho * flow[i - 1] + math.sqrt(1 - rho * rho) * rng.standard_normal()
    drift = plant_edge * np.concatenate([flow[ticks_per_bar:], np.zeros(ticks_per_bar)]) * sigma

    ret = drift + sigma * t_df
    spot = spot0 * np.exp(np.cumsum(ret))

    vwap_cum = np.cumsum(spot) / np.arange(1, n + 1)
    bid5 = np.clip(20_000 + 12_000 * flow + rng.normal(0, 4_000, n), 500, None)
    ask5 = np.clip(20_000 - 12_000 * flow + rng.normal(0, 4_000, n), 500, None)
    l1_imb = (bid5 - ask5) / (bid5 + ask5)

    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=IST) + timedelta(hours=9, minutes=15)
    ts = np.array([start.timestamp() + i * tick_seconds for i in range(n)], dtype=np.float64)

    return {
        "ts": ts,
        "spot": spot,
        "vwap": vwap_cum,
        "prev_close": np.full(n, spot0),
        "bid_qty5": bid5,
        "ask_qty5": ask5,
        "l1_imb": l1_imb,
        "aggressor": np.clip(0.5 + 0.45 * l1_imb, 0.0, 1.0),
        "buy_qty": np.cumsum(np.clip(bid5 * 0.1, 0, None)),
        "sell_qty": np.cumsum(np.clip(ask5 * 0.1, 0, None)),
        "oi": np.zeros(n),
        "ltp": spot.copy(),
        "bid": spot.copy(),
        "ask": spot.copy(),
    }


# --------------------------------------------------------------------------- #
# 4. Self-check
# --------------------------------------------------------------------------- #
def _ok(cond: bool, msg: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + msg)
    return bool(cond)


def selfcheck(tmp_dir: Optional[Path] = None) -> int:
    t0 = time.perf_counter()
    passed = 0
    total = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal passed, total
        total += 1
        if _ok(cond, msg):
            passed += 1

    print("=== tape.py self-check (synthetic NSE session, no market data) ===\n")

    # -- generative realism --------------------------------------------------
    ses = synthesize_session(seed=11)
    spot = ses["spot"]
    rets = np.diff(np.log(spot))
    check(spot[0] > 0 and np.all(np.isfinite(spot)), "prices finite and positive")
    check(ses["ts"].size == BARS_PER_DAY * int(BAR_SECONDS / 4.0), "4-second grid: 75 bars x 75 ticks")
    check(abs(ses["ts"][1] - ses["ts"][0] - 4.0) < 1e-9, "tick spacing is exactly 4 s")
    kurt = float(np.mean((rets - rets.mean()) ** 4) / (rets.var() ** 2))
    check(kurt > 4.0, f"fat tails present (excess kurtosis {kurt - 3:.1f})")
    tp = int(BAR_SECONDS / 4.0)
    n_use = (rets.size // tp) * tp          # drop the remainder so the reshape is exact
    bar_abs = np.abs(rets[:n_use]).reshape(-1, tp)
    open_r = float(bar_abs[:3].mean())
    mid_r = float(bar_abs[30:45].mean())
    check(open_r > mid_r, f"U-shaped variance: open {open_r:.6f} > midday {mid_r:.6f}")

    # -- no lookahead --------------------------------------------------------
    X, y, ts_kept = build_dataset(ses, horizon_seconds=1800.0)
    check(X.shape[0] > 1000, f"dataset built ({X.shape[0]} rows, {X.shape[1]} features)")
    check(X.shape[0] < ses["ts"].size, "trailing rows without a future are dropped (no lookahead)")
    check(np.all(np.isfinite(X)), "feature matrix is finite")
    check(ts_kept.size == X.shape[0] == y.size, "X / y / ts stay aligned")
    # A feature computed only from the past cannot see the future: shuffle future spot and the
    # current row's feature must be unchanged. Verified by rebuilding on truncated data.
    trunc = {k: v[: ses["ts"].size // 2] for k, v in ses.items()}
    X_a, _, _ = build_dataset(trunc, horizon_seconds=1800.0)
    X_b, _, _ = build_dataset(ses, horizon_seconds=1800.0)
    n_cmp = min(X_a.shape[0], X_b.shape[0])
    check(n_cmp > 100 and np.allclose(X_a[:n_cmp], X_b[:n_cmp], equal_nan=True),
          "features are causal: truncating the future does not change past rows")

    # -- null must NOT look like edge ---------------------------------------
    null = synthesize_session(seed=23, plant_edge=0.0)
    Xn, yn, _ = build_dataset(null, horizon_seconds=1800.0)
    flow_col = list(("l1_imb", "aggressor")).index("l1_imb")
    auc_null = auc_score(Xn[:, flow_col], yn)
    check(0.42 <= auc_null <= 0.58, f"null tape has no edge (AUC {auc_null:.3f} in [0.42,0.58])")

    # -- planted edge must be detected --------------------------------------
    edge = synthesize_session(seed=23, plant_edge=6.0)
    Xe, ye, _ = build_dataset(edge, horizon_seconds=1800.0)
    auc_edge = auc_score(Xe[:, flow_col], ye)
    check(auc_edge > 0.55, f"planted edge is detected (AUC {auc_edge:.3f} > 0.55)")
    check(auc_edge > auc_null + 0.05, f"detected edge separates from null (+{auc_edge - auc_null:.3f})")
    hr = directional_hit_rate(Xe[:, flow_col], ye)
    check(hr["hit_rate"] == hr["hit_rate"] and hr["hit_rate"] > 0.5,
          f"directional hit-rate {hr['hit_rate']:.3f} over {int(hr['signals'])} signals")

    # -- recorder: round trip, idempotency, fail-safety ----------------------
    root = Path(tmp_dir) if tmp_dir else Path("/tmp") / f"tape_selfcheck_{int(time.time())}"
    rec = TapeRecorder(root, flush_every=10)
    ts0 = ses["ts"][0]
    wrote = [rec.tick("NIFTY", ts0 + 4 * i, spot=float(spot[i]), l1_imb=float(ses["l1_imb"][i]))
             for i in range(50)]
    check(all(wrote), "recorder accepts a 50-tick burst")
    ok_dup = rec.tick("NIFTY", ts0, spot=float(spot[0]), l1_imb=float(ses["l1_imb"][0]))
    check(ok_dup, "re-recording the same timestamp is accepted (idempotent replace)")
    check(rec.errors == 0, "recorder recorded no errors")
    rec.close()
    db = sorted(root.glob("tape_*.db"))
    check(len(db) == 1, f"one partition file per IST day ({len(db)})")
    back = load_ticks(db[0], "NIFTY")
    check(back["ts"].size == 50, f"round trip stored 50 unique ticks (got {back['ts'].size})")
    check(np.allclose(back["spot"][:5], spot[:5], rtol=1e-9), "stored spot matches written spot")
    check(abs(back["l1_imb"][0] - ses["l1_imb"][0]) < 1e-12, "derived l1_imb survives round trip")

    # A poisoned snapshot must not raise into the guardian loop.
    class _Bad:
        @property
        def symbol(self):
            raise RuntimeError("boom")

    rec2 = TapeRecorder(root, flush_every=5)
    check(rec2.record_snapshot(_Bad()) is False, "record_snapshot swallows a broken snapshot")
    check(rec2.errors >= 1, "the failure is counted, not raised")
    rec2.close()

    # Multi-day research must merge partitions, not silently answer with one session.
    rec_m = TapeRecorder(root, flush_every=5)
    next_day_ts = ts0 + 86_400.0
    rec_m.tick("NIFTY", next_day_ts, spot=float(spot[1]), l1_imb=0.1)
    rec_m.close()
    merged = load_tape(root, "NIFTY")
    check(merged["ts"].size == 51, f"load_tape merges partitions (50 + 1 = {merged['ts'].size} rows)")
    check(bool(np.all(np.diff(merged["ts"]) >= 0)), "merged tape is in time order")

    # -- snapshot path -------------------------------------------------------
    try:
        from execution.data.live_kite_feed import LiveMarketSnapshot
        from execution.analytics.options_analytics import OptionStrikeData

        snap = LiveMarketSnapshot(
            symbol="NIFTY", spot_symbol="NSE:NIFTY 50", spot_price=25_010.0, vwap_live=24_995.0,
            prev_close=24_900.0, lot_size=65, strike_step=50.0, expiry="2026-12-08",
            chain=[OptionStrikeData(strike=25000.0, call_oi=1_000_000, put_oi=900_000,
                                    call_ltp=88.5, put_ltp=70.0, call_bid=88.0, call_ask=89.0,
                                    put_bid=69.5, put_ask=70.5)],
            contract_map={}, price_history=[25_000.0], volume_history=[1],
            fetched_at=ts0, spot_bid_depth=[(25_009.9, 400)], spot_ask_depth=[(25_010.1, 300)],
            spot_buy_qty=10_000, spot_sell_qty=9_000,
        )
        rec3 = TapeRecorder(root, flush_every=5)
        check(rec3.record_snapshot(snap, ts0 + 200.0), "record_snapshot writes a real LiveMarketSnapshot")
        rec3.close()
        back2 = load_ticks(db[0], "NIFTY")
        check(back2["ts"].size == 51, "snapshot row joins the same day partition")
        check(abs(float(back2["l1_imb"][-1]) - (400 - 300) / 700) < 1e-9,
              "5-level depth converts to a signed imbalance")
    except ImportError:  # pragma: no cover
        print("SKIP  LiveMarketSnapshot round trip (execution/ not on path)")

    print(f"\n{passed}/{total} checks passed in {time.perf_counter() - t0:.2f}s")
    if tmp_dir is None:
        for p in root.glob("*"):
            try:
                p.unlink()
            except Exception:
                pass
        try:
            root.rmdir()
        except Exception:
            pass
    return 0 if passed == total else 1


def _measured_rows_mask(
    tape: Dict[str, np.ndarray], ts: np.ndarray, col: str
) -> np.ndarray:
    """Rows whose feature was MEASURED, not copied forward from an older sample.

    `build_dataset` forward-fills a sparse field (`l1_imb`, `aggressor`, `vwap`) across the
    4 s rows for up to 300 s, so a snapshot taken once a minute is scored up to 75 times.
    Scoring every row then counts one quote as 75 independent quotes, and the per-day AUC
    becomes the AUC of a piecewise-constant plateau. Research is scored on the rows that
    measured the field; `vwap` is measured only when it is > 0.
    """
    raw = np.asarray(tape.get(col, np.zeros(0)), dtype=np.float64)
    tape_ts = np.asarray(tape.get("ts", np.zeros(0)), dtype=np.float64)
    if raw.size != tape_ts.size or ts.size == 0:
        return np.ones(ts.size, dtype=bool)
    measured = np.isfinite(raw)
    if col == "vwap":
        measured &= raw > 0.0
    if not measured.any():
        return np.zeros(ts.size, dtype=bool)
    return np.isin(ts, tape_ts[measured])


def daily_auc(X: np.ndarray, y: np.ndarray, ts: np.ndarray, col: int, min_rows: int = 200) -> List[float]:
    """AUC computed SEPARATELY per session.

    Rows inside one session are one price path: they are massively correlated, so a pooled AUC
    over a single day has an effective sample size of 1 and produces confident nonsense (a null
    tape shows AUC 0.34 at 5,174 rows). The honest statistic is the mean of per-day AUCs, with
    the NUMBER OF DAYS as the sample size.
    """
    if ts.size == 0:
        return []
    days = np.array([_day_ist(float(t)) for t in ts])
    out: List[float] = []
    for d in np.unique(days):
        m = days == d
        if int(m.sum()) >= min_rows:
            out.append(auc_score(X[m, col], y[m]))
    return out


def report(db_path: Path | str, symbol: str = "NIFTY", horizon_minutes: float = 30.0) -> None:
    """Scores the recorded tape: is there any edge at all, and is it enough to pay friction?"""
    tape = load_tape(db_path, symbol)
    X, y, ts = build_dataset(tape, horizon_seconds=horizon_minutes * 60.0)
    src = Path(db_path)
    label = f"{src.name} ({len(sorted(src.glob('tape_*.db')))} partitions)" if src.is_dir() else src.name
    print(f"=== tape report: {label} / {symbol} ===")
    print(f"ticks {tape['ts'].size:,} | labelled rows {X.shape[0]:,} | horizon {horizon_minutes:.0f} min")
    if X.shape[0] < 200:
        print("NOT ENOUGH DATA: need weeks of tape before any conclusion. Keep recording.")
        return
    names = ["l1_imb", "aggressor", "vwap_dist"]
    raw_cols = ["l1_imb", "aggressor", "vwap"]
    n_days = len(np.unique(np.array([_day_ist(float(t)) for t in ts]))) if ts.size else 0
    print(f"independent sessions: {n_days}  (this is the real sample size, not the row count)\n")
    for i, nm in enumerate(names[: X.shape[1]]):
        raw_arr = np.asarray(tape.get(raw_cols[i], np.full(tape["ts"].size, np.nan)), dtype=np.float64)
        valid_ticks = int(np.sum(np.isfinite(raw_arr) & ((raw_arr != 0.0) if raw_cols[i] == "vwap" else True)))
        if valid_ticks < 20:
            print(
                f"  {nm:<12} NOT RECORDED ({valid_ticks} valid ticks on {symbol} — this symbol's "
                f"rows carry no traded depth size; single stocks do, the index spot book does not)"
            )
            continue
        # Score the rows that measured the quote, not the forward-filled copies.
        mask = _measured_rows_mask(tape, ts, raw_cols[i])
        n_measured = int(mask.sum())
        n_stale = int(X.shape[0] - n_measured)
        if n_measured >= 200:
            per_day = daily_auc(X[mask], y[mask], ts[mask], i)
            note = f"{n_measured:,} measured rows"
            if n_stale:
                note += f", {n_stale:,} forward-filled copies left out"
        else:
            per_day = daily_auc(X, y, ts, i)
            note = f"only {n_measured:,} measured rows, scored on all {X.shape[0]:,}"
        if not per_day:
            print(f"  {nm:<12} not enough measured rows per session to score ({note})")
            continue
        mean = float(np.mean(per_day))
        sd = float(np.std(per_day, ddof=1)) if len(per_day) > 1 else 0.0
        se = sd / math.sqrt(len(per_day)) if len(per_day) > 1 else float("nan")
        print(f"  {nm:<12} AUC {mean:.3f} +/- {sd:.3f} over {len(per_day)} days (se {se:.3f}; {note})")
    l1_valid = int(np.sum(np.isfinite(np.asarray(tape.get("l1_imb", np.array([])), dtype=np.float64))))
    l1_mask = _measured_rows_mask(tape, ts, "l1_imb")
    if l1_valid >= 20 and int(l1_mask.sum()) >= 20:
        pooled_hr = directional_hit_rate(X[l1_mask, 0], y[l1_mask])
        print(f"\n  median-split hit rate (l1_imb): {pooled_hr['hit_rate']:.3f} over {int(pooled_hr['signals']):,} rows")
    print("  required_edge() on a 1-lot NIFTY ATM trade is ~0.515.")
    if n_days < 20:
        print(f"\n  ADVISORY ONLY: {n_days} session(s). Under ~20 sessions these AUCs are not evidence.")
    print("  Any feature whose per-day AUC spread straddles 0.5 is NOT an edge, however pretty the mean.")


def main() -> None:
    ap = argparse.ArgumentParser(description="4-second NSE tape: record / research / verify")
    ap.add_argument("--selfcheck", action="store_true", help="run offline verification (synthetic)")
    ap.add_argument("--report", type=Path, help="score a recorded tape db")
    ap.add_argument("--symbol", default="NIFTY")
    ap.add_argument("--horizon-min", type=float, default=30.0)
    ap.add_argument("--gen-csv", type=Path, help="write a synthetic 1,500-day 5-min CSV for calibration")
    ap.add_argument("--days", type=int, default=1500)
    a = ap.parse_args()

    if a.selfcheck:
        raise SystemExit(selfcheck())
    if a.report:
        report(a.report, a.symbol, a.horizon_min)
        return
    if a.gen_csv:
        _write_synthetic_5m_csv(a.gen_csv, a.days)
        return
    ap.print_help()


def _write_synthetic_5m_csv(path: Path, days: int, seed: int = 5) -> None:
    """Writes a 5-min OHLCV CSV in the exact shape `desk_calibrate.py --csv` expects.

    75 bars per session, 09:15..15:25, U-shaped variance, Student-t shocks. This is
    SYNTHETIC: it exercises the calibrator's file path end to end, it is not market data.
    """
    rng = np.random.default_rng(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: List[str] = ["datetime,open,high,low,close,volume"]
    d = _date(2020, 1, 2)
    written = 0
    n = BARS_PER_DAY
    t_df = 6.0
    while written < days:
        if d.weekday() < 5:
            sig = 0.0075 * np.sqrt(_u_shape_weights(n))
            shocks = rng.standard_t(t_df, size=n) / math.sqrt(t_df / (t_df - 2.0))
            closes = 25_000.0 * np.exp(np.cumsum(sig * shocks))
            opens = np.concatenate([[25_000.0], closes[:-1]])
            wick = np.abs(rng.normal(0.0, 0.0004, n))
            hi = np.maximum(opens, closes) * (1.0 + wick)
            lo = np.minimum(opens, closes) * (1.0 - wick)
            vol = np.clip(rng.lognormal(11.0, 0.4, size=n), 1_000, None).astype(int)
            for i in range(n):
                t = datetime(d.year, d.month, d.day, 9, 15) + timedelta(minutes=5 * i)
                rows.append(
                    f"{t:%Y-%m-%d %H:%M:%S},{opens[i]:.2f},{hi[i]:.2f},{lo[i]:.2f},{closes[i]:.2f},{vol[i]}"
                )
            written += 1
        d += timedelta(days=1)
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"wrote {written} sessions -> {path} ({len(rows) - 1:,} bars)")


if __name__ == "__main__":
    main()

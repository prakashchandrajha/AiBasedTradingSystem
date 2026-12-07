"""
warmstart.py -- instant VPIN + Hawkes bootstrap from 1-minute OHLCV, plus gap repair.

Design rules
  * Never wipe state on a packet drop: repair it (impute_gap / VPIN.push synthetic).
  * Never pretend synthetic data is live: every bucket carries a live-fraction, and
    `confidence` (0..1) rises as live volume replaces synthetic volume in the window.
  * Exponential Hawkes is Markov: the whole "state" is ONE number S. Late start is a
    parameter-estimation problem, not a state-recovery problem.

Deps: numpy, pandas, scipy (scipy only for the optional MLE refinement).
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Optional

import numpy as np
import pandas as pd

TICK = 0.05  # NSE F&O derivative/option tick size


# --------------------------------------------------------------------------- #
# 1. Bulk Volume Classification (BVC) -- the only way to sign volume from bars
# --------------------------------------------------------------------------- #
def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bvc_buy_fraction(dp: float, sigma_1m: float, bar_seconds: float = 60.0) -> float:
    """P(volume is buyer-initiated) = Phi(dP / sigma_h),  sigma_h = sigma_1m * sqrt(h/60).
    Same function serves 1-min warm-up bars and 1-s / 5-s live micro-bars, which keeps
    warm-up and live estimators comparable (avoids an estimator-mismatch regime shift)."""
    sig = sigma_1m * math.sqrt(bar_seconds / 60.0)
    if sig <= 0.0:
        return 0.5
    return _phi(dp / sig)


def robust_sigma(dp: np.ndarray, tick: float = TICK) -> float:
    """Std of 1-min price changes, winsorised at the 1/99 pct, floored at half a tick."""
    dp = np.asarray(dp, dtype=float)
    dp = dp[np.isfinite(dp)]
    if dp.size < 10:
        return max(tick, 1e-9)
    lo, hi = np.percentile(dp, [1, 99])
    return max(float(np.std(np.clip(dp, lo, hi))), 0.5 * tick)


# --------------------------------------------------------------------------- #
# 2. VPIN with live-confidence tracking
# --------------------------------------------------------------------------- #
class VPIN:
    """Volume buckets of fixed size V; VPIN = sum|buy-sell| over last n buckets / (n*V).

    push(buy, sell, live): volume may span many buckets (split proportionally).
    Synthetic (warm-up / gap) volume is tagged live=False.
    """

    def __init__(self, bucket_volume: float, n_buckets: int = 50, history_len: int = 5000):
        if bucket_volume <= 0:
            raise ValueError("bucket_volume must be > 0")
        self.V = float(bucket_volume)
        self.n = int(n_buckets)
        self._buckets: Deque[tuple[float, float]] = deque()  # (abs_imbalance, live_volume)
        self._sum_imb = 0.0
        self._sum_live = 0.0
        self._buy = self._sell = self._live = self._fill = 0.0  # in-progress bucket
        self.history: Deque[float] = deque(maxlen=history_len)  # VPIN at each bucket close

    def push(self, v_buy: float, v_sell: float, live: bool = True) -> None:
        total = v_buy + v_sell
        if total <= 0:
            return
        fb = v_buy / total
        remaining = total
        while remaining > 1e-9:
            take = min(self.V - self._fill, remaining)
            self._buy += take * fb
            self._sell += take * (1.0 - fb)
            self._live += take if live else 0.0
            self._fill += take
            remaining -= take
            if self._fill >= self.V - 1e-9:
                self._close_bucket()

    def _close_bucket(self) -> None:
        imb = abs(self._buy - self._sell)
        self._buckets.append((imb, self._live))
        self._sum_imb += imb
        self._sum_live += self._live
        if len(self._buckets) > self.n:
            old_imb, old_live = self._buckets.popleft()
            self._sum_imb -= old_imb
            self._sum_live -= old_live
        self._buy = self._sell = self._live = self._fill = 0.0
        v = self.vpin
        if not math.isnan(v):
            self.history.append(v)

    @property
    def vpin(self) -> float:
        k = len(self._buckets)
        return float("nan") if k == 0 else self._sum_imb / (k * self.V)

    @property
    def confidence(self) -> float:
        """Share of the n-bucket window that is LIVE volume (0 = pure synthetic, 1 = pure live)."""
        return min(1.0, max(0.0, self._sum_live / (self.n * self.V)))

    @property
    def ready(self) -> bool:
        return len(self._buckets) >= self.n

    def percentile(self, ref_history: Optional[np.ndarray] = None) -> float:
        """Empirical CDF of current VPIN. Use percentile thresholds, not raw levels:
        raw 1-min-BVC VPIN is biased low vs tick-level VPIN, ranks are not."""
        ref = np.asarray(ref_history if ref_history is not None else self.history, dtype=float)
        if ref.size < 20 or math.isnan(self.vpin):
            return float("nan")
        return float(np.searchsorted(np.sort(ref), self.vpin) / ref.size)


def warm_vpin(bars: pd.DataFrame, adv_contracts: float = 0.0, buckets_per_day: int = 200,
              n_buckets: int = 50, tick: float = TICK, *, adv_shares: Optional[float] = None) -> VPIN:
    """Fill a VPIN window from 1-min OHLCV bars (DatetimeIndex; cols open, close, volume).

    Pass previous-session tail + today's bars so a late start still fills n buckets.
    First bar of each session uses close-open (never the overnight gap) for its signed move.
    """
    adv = adv_contracts if adv_contracts != 0.0 else (adv_shares if adv_shares is not None else 0.0)
    bars = bars.sort_index()
    close, open_ = bars["close"].to_numpy(float), bars["open"].to_numpy(float)
    vol = bars["volume"].to_numpy(float)
    day = np.asarray(bars.index.date)
    first_of_day = np.r_[True, day[1:] != day[:-1]]
    dp = np.where(first_of_day, close - open_, np.r_[0.0, np.diff(close)])
    sigma = robust_sigma(dp[~first_of_day], tick)

    vp = VPIN(bucket_volume=adv / buckets_per_day, n_buckets=n_buckets)
    for d, v in zip(dp, vol):
        if v > 0:
            fb = bvc_buy_fraction(d, sigma, 60.0)
            vp.push(v * fb, v * (1.0 - fb), live=False)
    vp.sigma_1m = sigma  # reuse for live micro-bar BVC
    return vp


# --------------------------------------------------------------------------- #
# 3. Exponential Hawkes: lambda(t) = mu + alpha * S(t),  S = sum_i mark_i e^{-beta (t-t_i)}
# --------------------------------------------------------------------------- #
class ExpHawkes:
    def __init__(self, mu: float, alpha: float, beta: float):
        if not (0 < alpha < beta):
            raise ValueError("need 0 < alpha < beta (branching ratio n = alpha/beta < 1)")
        self.mu, self.alpha, self.beta = float(mu), float(alpha), float(beta)
        self.S = 0.0
        self.t: Optional[float] = None
        self.live_events = 0

    @property
    def n(self) -> float:
        return self.alpha / self.beta

    @property
    def mean_rate(self) -> float:  # unconditional rate  mu / (1-n)
        return self.mu / (1.0 - self.n)

    def decay_to(self, t: float) -> None:
        if self.t is not None and t > self.t:
            self.S *= math.exp(-self.beta * (t - self.t))
        self.t = t if self.t is None else max(self.t, t)

    def event(self, t: float, mark: float = 1.0) -> float:
        self.decay_to(t)
        self.S += mark
        self.live_events += 1
        return self.mu + self.alpha * self.S

    def intensity(self, t: float) -> float:
        self.decay_to(t)
        return self.mu + self.alpha * self.S

    def burst_ratio(self, t: float) -> float:
        """lambda(t) / unconditional rate. >~2-3 = momentum burst (tune per symbol)."""
        return self.intensity(t) / self.mean_rate

    # ---- bootstrap / repair -------------------------------------------------- #
    def init_state(self, t_now: float, recent_rate: float) -> None:
        """Late start: lambda(t0) ~= recent_rate  =>  S0 = (recent_rate - mu)/alpha.
        Exact enough because memory is ~5/beta seconds: only the *level* matters."""
        self.t = t_now
        self.S = max(0.0, (recent_rate - self.mu) / self.alpha)

    def impute_gap(self, t_gap_start: float, t_gap_end: float, est_missing_events: float) -> None:
        """Packet-drop repair. Missing events assumed uniform on the gap, so their expected
        excitation at gap end is  N * (1 - e^{-beta g}) / (beta g). Old state just decays."""
        self.decay_to(t_gap_start)
        g = max(t_gap_end - t_gap_start, 0.0)
        if g > 0:
            avg = (1.0 - math.exp(-self.beta * g)) / (self.beta * g)
            self.S = self.S * math.exp(-self.beta * g) + max(est_missing_events, 0.0) * avg
        self.t = t_gap_end


def estimate_hawkes_from_counts(counts: np.ndarray, expected: np.ndarray, beta: float,
                                bin_seconds: float = 60.0, n_prior: float = 0.65,
                                prior_bins: float = 60.0, n_cap: float = 0.90):
    """Moment-match (mu, alpha) from per-minute event counts.

    For a stationary exp Hawkes with branching ratio n and bin >> 1/beta:
        Var(N_bin) / E(N_bin)  ->  1 / (1-n)^2     =>   n = 1 - 1/sqrt(F)
    `expected` = seasonal (U-shape) expected count per bin (e.g. median over last 20 days
    at same minute-of-day) -- removes deterministic intraday seasonality from F.
    beta is NOT identifiable from 1-min bins: fix it (half-life ln2/beta ~ 5-30 s) and let the
    live MLE refine it. n is shrunk to a prior with weight bins/(bins+prior_bins).

    Returns (n, rate_per_sec_array)  where rate = seasonal-scaled unconditional intensity.
    """
    counts = np.asarray(counts, float)
    expected = np.asarray(expected, float)
    scale = counts.sum() / max(expected.sum(), 1e-9)          # day-level activity multiplier
    m = expected * scale
    F = float(np.sum((counts - m) ** 2) / max(m.sum(), 1e-9))
    n_hat = 1.0 - 1.0 / math.sqrt(max(F, 1.0))
    w = len(counts) / (len(counts) + prior_bins)
    n = float(np.clip(w * n_hat + (1 - w) * n_prior, 0.05, n_cap))
    return n, m / bin_seconds


def build_hawkes_from_bars(counts: np.ndarray, expected: np.ndarray, beta: float = 0.07,
                           t_now: float = 0.0, recent_bins: int = 3, **kw) -> ExpHawkes:
    """beta=0.07/s -> half-life ~10 s. Returns a Hawkes with baseline + state initialised."""
    n, rate = estimate_hawkes_from_counts(counts, expected, beta, **kw)
    lam_bar = float(rate[-recent_bins:].mean())                # current unconditional level
    # recent *realised* level (captures a burst already underway when we start):
    lam_recent = float(np.asarray(counts, float)[-recent_bins:].mean() / kw.get("bin_seconds", 60.0))
    h = ExpHawkes(mu=lam_bar * (1 - n), alpha=n * beta, beta=beta)
    h.init_state(t_now, recent_rate=lam_recent)
    return h


def proxy_event_counts(volume: np.ndarray, avg_trade_qty: float) -> np.ndarray:
    """If bars lack trade counts: events ~ volume / typical trade size. Inflates Fano factor
    (trade-size heterogeneity) -> rely on the prior and the live MLE sooner."""
    return np.asarray(volume, float) / max(avg_trade_qty, 1.0)


def fit_exp_hawkes_mle(times: np.ndarray, T: float, x0=(0.5, 0.5, 0.1)):
    """Live refinement after >= ~300 events. O(N) recursion for the log-likelihood:
        A_i = e^{-beta (t_i - t_{i-1})} (1 + A_{i-1})
        ll  = sum log(mu + alpha A_i) - mu T - (alpha/beta) sum (1 - e^{-beta (T - t_i)})
    Parametrised mu=e^a, n=0.99*sigmoid(b), beta=e^c so the optimiser can't leave the
    stationary region. Run in a worker thread, not on the tick path."""
    from scipy.optimize import minimize

    t = np.asarray(times, float)

    def nll(theta):
        mu, n, beta = math.exp(theta[0]), 0.99 / (1 + math.exp(-theta[1])), math.exp(theta[2])
        alpha = n * beta
        A, ll_a, prev = 0.0, 0.0, None
        for ti in t:
            A = 0.0 if prev is None else math.exp(-beta * (ti - prev)) * (1.0 + A)
            ll_a += math.log(mu + alpha * A)
            prev = ti
        comp = mu * T + (alpha / beta) * np.sum(1.0 - np.exp(-beta * (T - t)))
        return -(ll_a - comp)

    mu0, a0, b0 = x0
    n0 = min(max(a0 / b0, 0.01), 0.98)
    th0 = [math.log(mu0), math.log(n0 / 0.99 / (1 - n0 / 0.99)), math.log(b0)]
    res = minimize(nll, th0, method="Nelder-Mead", options={"xatol": 1e-4, "fatol": 1e-4, "maxiter": 400})
    mu, n, beta = math.exp(res.x[0]), 0.99 / (1 + math.exp(-res.x[1])), math.exp(res.x[2])
    return mu, n * beta, beta


# --------------------------------------------------------------------------- #
# 4. Per-symbol state: bootstrap, gap handling, trade gate
# --------------------------------------------------------------------------- #
@dataclass
class SymbolState:
    vpin: VPIN
    hawkes_buy: ExpHawkes
    hawkes_sell: ExpHawkes
    sigma_1m: float
    avg_trade_qty: float = 1.0
    last_cum_volume: Optional[float] = None
    last_price: Optional[float] = None
    last_ts: Optional[float] = None
    book_valid: bool = False  # OFI needs an L1/L2 snapshot after any gap

    # ---- live path --------------------------------------------------------- #
    def on_microbar(self, dp: float, volume: float, bar_seconds: float) -> None:
        fb = bvc_buy_fraction(dp, self.sigma_1m, bar_seconds)
        self.vpin.push(volume * fb, volume * (1 - fb), live=True)

    # ---- packet drop: REPAIR, don't wipe ----------------------------------- #
    def on_gap(self, ts_prev: float, ts_now: float, price_prev: float, price_now: float,
               cum_vol_prev: float, cum_vol_now: float, qty_now: float) -> None:
        """Call on a sequence mismatch. Missing volume comes from the exchange's cumulative
        volume field; it is signed by BVC on the price move across the gap and marked synthetic."""
        missing = max(cum_vol_now - cum_vol_prev - qty_now, 0.0)
        fb = bvc_buy_fraction(price_now - price_prev, self.sigma_1m, max(ts_now - ts_prev, 1.0))
        self.vpin.push(missing * fb, missing * (1 - fb), live=False)
        est_events = missing / max(self.avg_trade_qty, 1.0)
        self.hawkes_buy.impute_gap(ts_prev, ts_now, est_events * fb)
        self.hawkes_sell.impute_gap(ts_prev, ts_now, est_events * (1 - fb))
        self.book_valid = False  # OFI must wait for fresh quote snapshot

    # ---- sizing ------------------------------------------------------------ #
    def confidence(self) -> float:
        return self.vpin.confidence

    def size_multiplier(self, floor: float = 0.25) -> float:
        """Trade immediately at reduced size; ramp to 1.0 as live volume replaces synthetic."""
        return floor + (1.0 - floor) * self.confidence()

    def vpin_threshold(self, base: float, extra: float = 0.15) -> float:
        """Demand a stronger toxicity signal while confidence is low (stricter, not blind)."""
        return base + extra * (1.0 - self.confidence())


def bootstrap_symbol(bars: pd.DataFrame, adv_contracts: float = 0.0, seasonal_expected: np.ndarray = None,
                     avg_trade_qty: float = 0.0, t_now: float = 0.0, counts: Optional[np.ndarray] = None,
                     buckets_per_day: int = 200, n_buckets: int = 50, beta: float = 0.07,
                     *, adv_shares: Optional[float] = None) -> SymbolState:
    """One call at startup (or after a full reset).

    bars              1-min OHLCV (prev-session tail + today's bars up to now)
    seasonal_expected expected events per minute at each of the TODAY bars' minute-of-day
    counts            events/min for today's bars; if None, proxied from volume/avg_trade_qty
    """
    adv = adv_contracts if adv_contracts != 0.0 else (adv_shares if adv_shares is not None else 0.0)
    vp = warm_vpin(bars, adv_contracts=adv, buckets_per_day=buckets_per_day, n_buckets=n_buckets)
    today = bars.index.date == bars.index[-1].date()
    vol_today = bars.loc[today, "volume"].to_numpy(float)
    cnt = counts if counts is not None else proxy_event_counts(vol_today, avg_trade_qty)
    # volume-proxy counts inflate the Fano factor -> trust the prior much more than with real trade counts
    h = build_hawkes_from_bars(cnt, seasonal_expected, beta=beta, t_now=t_now,
                               prior_bins=300.0 if counts is None else 60.0)

    dp_last = float(bars["close"].iloc[-3:].diff().dropna().sum())
    share = bvc_buy_fraction(dp_last, vp.sigma_1m, 120.0)           # recent buy share
    # split by side: baseline mu and excitation S scale with the side's share; alpha/beta
    # (branching ratio) stays the same, so lambda_side = share * lambda exactly.
    hb = ExpHawkes(h.mu * share, h.alpha, h.beta); hb.S, hb.t = h.S * share, h.t
    hs = ExpHawkes(h.mu * (1 - share), h.alpha, h.beta); hs.S, hs.t = h.S * (1 - share), h.t
    return SymbolState(vp, hb, hs, sigma_1m=vp.sigma_1m, avg_trade_qty=avg_trade_qty,
                       last_price=float(bars["close"].iloc[-1]))


# --------------------------------------------------------------------------- #
# Self-test:  python warmstart.py
# --------------------------------------------------------------------------- #
def _simulate_hawkes(mu, alpha, beta, T, rng):
    """Ogata thinning with the O(1) exponential-kernel state."""
    t, S, out = 0.0, 0.0, []
    while True:
        lam_bar = mu + alpha * S                      # upper bound (intensity only decays)
        w = rng.exponential(1.0 / lam_bar)
        t_new = t + w
        if t_new > T:
            return np.array(out)
        S *= math.exp(-beta * w)
        t = t_new
        if rng.uniform() * lam_bar <= mu + alpha * S:
            out.append(t)
            S += 1.0


if __name__ == "__main__":
    rng = np.random.default_rng(7)

    # --- Hawkes: Fano estimate of n from 1-min counts, and MLE refinement ---
    mu, n_true, beta = 0.5, 0.6, 0.5
    ev = _simulate_hawkes(mu, n_true * beta, beta, 6 * 3600, rng)
    counts = np.histogram(ev, bins=np.arange(0, 6 * 3600 + 1, 60))[0]
    n_hat, _ = estimate_hawkes_from_counts(counts, np.ones_like(counts, float), beta,
                                           n_prior=0.6, prior_bins=1e-9)
    print(f"[Hawkes] true n=0.60  Fano-from-1-min-counts n_hat={n_hat:.3f}  (events={len(ev)})")
    sub = ev[ev < 900]
    m_, a_, b_ = fit_exp_hawkes_mle(sub, 900.0)
    print(f"[Hawkes] MLE on first 15 min ({len(sub)} ev): mu={m_:.3f} n={a_/b_:.3f} beta={b_:.3f} "
          f"(true 0.5 / 0.60 / 0.5)")

    # --- gap repair identity: impute == exact for uniform events ---
    h = ExpHawkes(0.5, 0.3, 0.5); h.init_state(0.0, 2.0)
    s_before = h.S; h.impute_gap(0.0, 4.0, 8.0)
    print(f"[Hawkes] gap repair: S {s_before:.3f} -> {h.S:.3f}")

    # --- VPIN warm start from synthetic 1-min bars (prev session + 09:15-11:00 today) ---
    idx = list(pd.date_range("2026-10-05 09:15", "2026-10-05 15:29", freq="min")) + \
          list(pd.date_range("2026-10-06 09:15", "2026-10-06 10:59", freq="min"))
    px = 500 + np.cumsum(rng.normal(0, 0.12, len(idx)))
    bars = pd.DataFrame({"open": np.r_[px[0], px[:-1]], "close": px,
                         "volume": rng.integers(3_000, 20_000, len(idx))}, index=idx)
    adv = 2_500_000
    vp = warm_vpin(bars, adv_contracts=adv)
    print(f"[VPIN] warm: ready={vp.ready} vpin={vp.vpin:.3f} confidence={vp.confidence:.2f} "
          f"buckets={len(vp._buckets)}")
    seasonal = np.full(105, 600.0)
    st = bootstrap_symbol(bars, adv, seasonal, avg_trade_qty=25.0, t_now=0.0)
    print(f"[State] size_mult={st.size_multiplier():.2f} vpin_thr={st.vpin_threshold(0.55):.2f} "
          f"hawkes n={st.hawkes_buy.n:.2f} S0_buy={st.hawkes_buy.S:.2f}")
    for _ in range(300):  # 300 live 5-s micro-bars, ~live volume replaces synthetic
        st.on_microbar(rng.normal(0, 0.05), 1_500, 5.0)
    print(f"[State] after live flow: confidence={st.confidence():.2f} size_mult={st.size_multiplier():.2f}")
    st.on_gap(100.0, 103.0, 500.0, 500.4, 1_000_000, 1_004_000, 40)
    print(f"[State] after gap repair: book_valid={st.book_valid} vpin={st.vpin.vpin:.3f}")

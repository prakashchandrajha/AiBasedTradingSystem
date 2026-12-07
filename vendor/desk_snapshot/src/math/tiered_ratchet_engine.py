"""
tiered_ratchet_engine.py  --  Tiered Profit-Ratchet + exchange-stop debouncer
Python >= 3.10, standard library only (no NumPy in the hot path; see note below).

WHY NO NUMPY HERE
  This is a scalar state machine updated once per tick for one position.
  NumPy call overhead (~1 us per op) is larger than the whole update in plain
  floats/ints. NumPy belongs in the offline calibration (sigma, hazard, psi
  weights), not in on_tick(). If you ever need <1 us, port this class to
  Numba/Cython unchanged -- it is already int/float only.

CONVENTIONS
  * Prices are INTEGER TICKS (Rs 0.05 = 1 tick). Floats exist only at the API
    boundary (px_to_ticks / ticks_to_px). No float price is ever compared,
    so there is no ULP drift and no off-by-one-tick surprise.
  * Everything inside the engine is in FAVOURABLE coordinates:
        fe = side * (exec_ticks - entry_ticks)      side = +1 long, -1 short
    so long and short share one code path.
  * The stop is stored as a favourable offset `s` and only ever updated by
    s = max(s, candidate)  ->  strictly monotone by construction.
  * `exec_t` must be the EXECUTABLE price (liquidation VWAP of your qty on the
    bid for longs / ask for shorts), not LTP. Ratchet on what you can sell,
    not on what printed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

TICK_INV = 20          # 1 / 0.05
_EPS = 1e-6            # guard in tick units; << any real price increment

# on_tick return codes
HOLD, RAISED, EXIT = 0, 1, 2
# exit reasons
R_NONE, R_STOP, R_SCRATCH, R_FLOW = 0, 1, 2, 3


# ----------------------------------------------------------------- tick helpers
def px_to_ticks(px: float) -> int:
    """Round-to-nearest. Use for market prices (already tick-aligned)."""
    return int(math.floor(px * TICK_INV + 0.5))


def ceil_ticks(px: float) -> int:
    """Conservative ceil with ULP guard: 123.45000000000002 -> 2469, not 2470."""
    return int(math.ceil(px * TICK_INV - _EPS))


def ticks_to_px(t: int) -> float:
    return round(t / TICK_INV, 2)


def be_offset_ticks(side: int, entry_px: float, breakeven_px: float) -> int:
    """Favourable tick offset from entry that clears all fees (rounded UP)."""
    return max(0, ceil_ticks(side * (breakeven_px - entry_px)))


# ------------------------------------------------------------- model helpers
def queue_p_up(q_bid: float, q_ask: float) -> float:
    """P(ask queue empties before bid queue) -- driftless, independent-queue
    diffusion limit: (2/pi) * atan(q_bid / q_ask). For shorts pass 1 - p."""
    if q_ask <= 0.0:
        return 1.0
    return (2.0 / math.pi) * math.atan(q_bid / q_ask)


def gk_var(o: float, h: float, l: float, c: float) -> float:
    """Garman-Klass variance of one bar (log-price units^2)."""
    return 0.5 * math.log(h / l) ** 2 - (2.0 * math.log(2.0) - 1.0) * math.log(c / o) ** 2


# ------------------------------------------------------------------- config
@dataclass(frozen=True, slots=True)
class RatchetCfg:
    # --- geometry, in multiples of R0 -------------------------------------
    a_be: float = 0.5          # start evaluating the breakeven gate
    soft_risk: float = 0.5     # R still at risk if the gate has NOT confirmed
    be_buffer_ticks: int = 2   # BE + 2 ticks once confirmed
    a_t2: float = 1.0          # Tier-2 starts (fixed give-back distance)
    t2_dist: float = 0.5       # Tier-2 trail distance (x R0)
    a_t3: float = 2.0          # Tier-3 starts (adaptive distance, no hard target)
    g_rail: float = 0.5        # hard invariant: never give back > g of peak once >= a_t2
    # --- breakeven confirmation gate ("escape velocity") ------------------
    z_gate: float = 1.0        # EWMA signed OFI z must be >= this
    p_gate: float = 0.60       # queue-depletion continuation prob >= this
    dwell_ns: int = 2_000_000_000   # must stay above BE+buffer this long (kills spread bounce)
    flow_tau_s: float = 2.0    # EWMA time constant for signed flow
    # --- noise distance  D = kappa * sigma / sqrt(hazard)  ----------------
    kappa: float = 0.90        # model optimum is 0.8-0.95 for lam_tilde in [0.05, 1]
    hazard_min: float = 1.0 / 900.0   # 1/s  (trend life <= 15 min)
    hazard_max: float = 1.0 / 5.0     # 1/s  (trend life >= 5 s)
    spread_k: float = 2.0      # distance floor = spread_k * spread
    min_trail_ticks: int = 2
    # --- momentum modulation of Tier-3 distance ---------------------------
    tau_min: float = 0.45      # tightest multiplier when momentum is dead
    w_ofi: float = 0.9
    w_kobp: float = 0.6
    w_vol: float = 0.5
    w_er: float = 0.8          # applied to 4*(efficiency_ratio - 0.5)
    psi_bias: float = 0.0
    # --- tighten-only accelerators / scratch ------------------------------
    scratch_age_ns: int = 60_000_000_000
    scratch_mfe_frac: float = 0.25   # x ATR
    scratch_kobp: float = 1.5
    flow_exit_z: float = 2.0
    flow_exit_retr: float = 0.5      # retrace >= this * D before flow-exit is allowed
    pull_tight_frac: float = 0.35    # on depth-pull, stop to price - this*D


class TieredProfitRatchetEngine:
    __slots__ = (
        "side", "entry_t", "cfg", "r0", "be_off", "atr_t", "m", "s", "so", "ko",
        "dwell0", "t0", "last_ns", "closed", "reason", "stop_dist",
        "_a_be", "_soft", "_a_t2", "_d2", "_a_t3", "_g_num", "_scr_mfe",
    )

    def __init__(self, side: int, entry_t: int, atr_t: int, fric_t: int,
                 be_off_t: int, ts_ns: int, cfg: RatchetCfg = RatchetCfg()):
        assert side in (1, -1)
        c = cfg
        self.side, self.entry_t, self.cfg = side, entry_t, c
        self.atr_t = atr_t
        # Tier 0: R0 = max(1.0*ATR, 1.5*friction)  (ceil, integer ticks)
        self.r0 = max(atr_t, -((-3 * fric_t) // 2))
        self.be_off = be_off_t
        self.m = 0                      # peak favourable excursion (ticks)
        self.s = -self.r0               # favourable stop offset: monotone non-decreasing
        self.so = 0.0                   # EWMA signed OFI z
        self.ko = 0.0                   # EWMA signed KOBP
        self.dwell0 = -1
        self.t0 = ts_ns
        self.last_ns = ts_ns
        self.closed = False
        self.reason = R_NONE
        self.stop_dist = self.r0
        r0 = self.r0
        self._a_be = math.ceil(c.a_be * r0 - 1e-9)
        self._soft = math.ceil(c.soft_risk * r0 - 1e-9)
        self._a_t2 = math.ceil(c.a_t2 * r0 - 1e-9)
        self._d2 = max(c.min_trail_ticks, math.ceil(c.t2_dist * r0 - 1e-9))
        self._a_t3 = math.ceil(c.a_t3 * r0 - 1e-9)
        self._g_num = int(round(c.g_rail * 1000))
        self._scr_mfe = math.ceil(c.scratch_mfe_frac * atr_t - 1e-9)

    # ------------------------------------------------------------ read-outs
    @property
    def stop_t(self) -> int:
        """Absolute stop level in ticks."""
        return self.entry_t + self.side * self.s

    @property
    def tier(self) -> int:
        m = self.m
        if m >= self._a_t3:
            return 3
        if m >= self._a_t2:
            return 2
        if m >= self._a_be:
            return 1
        return 0

    # ------------------------------------------------------------- hot path
    def on_tick(self, ts_ns: int, exec_t: int, ofi_z: float, kobp: float,
                vol_acc_z: float, er: float, sigma_tps: float, hazard: float,
                spread_t: int, p_cont: float, depth_pull: bool = False) -> int:
        """
        exec_t     executable (liq-VWAP) price, ticks
        ofi_z      OFI z-score, raw sign (+ = buy pressure)
        kobp       EMA kinetic order-book pressure, raw sign
        vol_acc_z  volume-acceleration z-score (>=0 typical)
        er         Kaufman efficiency ratio of the last N s, in [0, 1]
        sigma_tps  realised vol in TICKS per sqrt(second)   (GK/Parkinson blend,
                   scaled by sqrt(hawkes_intensity / baseline))
        hazard     trend-termination hazard rate, 1/s (survival model on
                   exhaustion features; ~1/alpha_half_life if you have nothing better)
        spread_t   current spread in ticks
        p_cont     side-adjusted continuation probability, e.g. queue_p_up()
        depth_pull True if supporting-side depth collapsed without trades
        """
        if self.closed:
            return EXIT
        c = self.cfg
        fe = self.side * (exec_t - self.entry_t)

        # --- signed flow EWMAs (time-based alpha) --------------------------
        dt = (ts_ns - self.last_ns) * 1e-9
        self.last_ns = ts_ns
        if dt > 0.0:
            a = 1.0 - math.exp(-dt / c.flow_tau_s)
            self.so += a * (self.side * ofi_z - self.so)
            self.ko += a * (self.side * kobp - self.ko)

        # --- peak on EXECUTABLE price --------------------------------------
        if fe > self.m:
            self.m = fe
        m = self.m

        # --- dwell above breakeven (bounce filter) -------------------------
        if fe >= self.be_off + c.be_buffer_ticks:
            if self.dwell0 < 0:
                self.dwell0 = ts_ns
        else:
            self.dwell0 = -1

        # --- tier 0: adverse-flow scratch ----------------------------------
        if (m < self._a_be and ts_ns - self.t0 > c.scratch_age_ns
                and m < self._scr_mfe and self.ko <= -c.scratch_kobp):
            self.closed, self.reason = True, R_SCRATCH
            return EXIT

        # --- noise distance D = kappa * sigma / sqrt(hazard) ---------------
        h = hazard
        if h < c.hazard_min:
            h = c.hazard_min
        elif h > c.hazard_max:
            h = c.hazard_max
        d_floor = max(c.min_trail_ticks, math.ceil(c.spread_k * spread_t - 1e-9))
        d_noise = math.ceil(c.kappa * sigma_tps / math.sqrt(h) - 1e-9)
        if d_noise < d_floor:
            d_noise = d_floor

        s = self.s
        d_act = self.stop_dist

        # --- tier 1: soft risk-halving, then confirmed breakeven -----------
        if m >= self._a_be:
            if -self._soft > s:
                s = -self._soft
            if (self.dwell0 >= 0 and ts_ns - self.dwell0 >= c.dwell_ns
                    and self.so >= c.z_gate and p_cont >= c.p_gate):
                be = self.be_off + c.be_buffer_ticks
                if be > s:
                    s = be

        # --- tier 2 / 3: trail behind the peak ------------------------------
        if m >= self._a_t2:
            if m >= self._a_t3:
                z = (c.w_ofi * self.so + c.w_kobp * self.ko + c.w_vol * vol_acc_z
                     + c.w_er * 4.0 * (er - 0.5) - c.psi_bias)
                if z > 30.0:
                    z = 30.0
                elif z < -30.0:
                    z = -30.0
                psi = 1.0 / (1.0 + math.exp(-z))
                tau = c.tau_min + (1.0 - c.tau_min) * psi
                d_act = max(d_floor, math.ceil(d_noise * tau - 1e-9))
            else:
                d_act = max(d_floor, self._d2)
            self.stop_dist = d_act
            cand = m - d_act
            if cand > s:
                s = cand
            rail = m - (m * self._g_num) // 1000      # = ceil((1-g)*m), integer
            if rail > s:
                s = rail

            # tighten-only accelerators
            retr = m - fe
            if depth_pull and retr * 2 >= d_act:
                tight = fe - max(1, math.ceil(c.pull_tight_frac * d_act))
                if tight > s:
                    s = tight
            if (retr >= c.flow_exit_retr * d_act and self.so <= -c.flow_exit_z
                    and self.ko < 0.0):
                self.closed, self.reason = True, R_FLOW
                return EXIT

        # --- commit (monotone) and test the software stop -------------------
        raised = s > self.s
        if raised:
            self.s = s
        if fe <= self.s:
            self.closed, self.reason = True, R_STOP
            return EXIT
        return RAISED if raised else HOLD


# ============================================================ exchange layer
class TokenBucket:
    """Shared budget for stop modifications so entries/exits always have headroom
    (e.g. rate=3/s of the 10/s API ceiling)."""
    __slots__ = ("rate", "cap", "tokens", "last_ns")

    def __init__(self, rate_per_s: float, burst: float, now_ns: int):
        self.rate, self.cap, self.tokens, self.last_ns = rate_per_s, burst, burst, now_ns

    def try_take(self, now_ns: int, n: float = 1.0) -> bool:
        self.tokens = min(self.cap, self.tokens + (now_ns - self.last_ns) * 1e-9 * self.rate)
        self.last_ns = now_ns
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False


@dataclass(frozen=True, slots=True)
class SyncCfg:
    mod_cap: int = 25            # Kite: max modifications per order
    mod_reserve: int = 3         # keep 1 for exit-by-modify, 2 spare (max 22 trailing mods)
    min_interval_ns: int = 1_500_000_000
    min_step_ticks: int = 4
    step_k: float = 0.5          # coalesce until target is >= step_k * D ahead
    rho: float = 0.50            # GEOMETRIC spacing: step >= rho * (progress so far)
                                 #   -> #mods grows ~ log(move), capped at <= 12 mods
    buf_k: float = 0.75          # exchange stop sits buf_k * D BEHIND software stop
    min_buf_ticks: int = 4


class ExchangeStopSync:
    """Disaster stop at the exchange; trails the software stop sparsely.
    Latest-value-wins coalescing: only the newest target matters, intermediate
    targets are never queued. Works in favourable-offset space (monotone)."""
    __slots__ = ("cfg", "bucket", "sent", "pending", "mods_used", "last_ns", "inflight", "base")

    def __init__(self, initial_offset: int, bucket: TokenBucket, cfg: SyncCfg = SyncCfg()):
        self.cfg, self.bucket = cfg, bucket
        self.sent = initial_offset
        self.base = initial_offset      # offset of the order's original trigger
        self.pending = initial_offset
        self.mods_used = 0
        self.last_ns = 0
        self.inflight = False

    def poll(self, now_ns: int, sw_offset: int, d_noise: int) -> Optional[int]:
        """Return the new favourable offset to send via modify_order, or None."""
        c = self.cfg
        if self.inflight or self.mods_used >= c.mod_cap - c.mod_reserve:
            return None
        buf = max(c.min_buf_ticks, math.ceil(c.buf_k * d_noise))
        target = sw_offset - buf
        gain = target - self.sent
        need = max(c.min_step_ticks, math.ceil(c.step_k * d_noise),
                   math.ceil(c.rho * (self.sent - self.base)))
        if gain <= 0 or gain < need:
            return None
        if now_ns - self.last_ns < c.min_interval_ns:
            return None
        if not self.bucket.try_take(now_ns):
            return None
        self.inflight, self.pending = True, target
        self.mods_used += 1
        self.last_ns = now_ns
        return target

    @property
    def exhausted(self) -> bool:
        """True when only the reserved modifications remain. The caller should then
        CANCEL the stop and PLACE a fresh one (software stop stays armed during the
        ~100-300 ms gap), then call rebase(). Never place a second SL while the first
        is live: two live sell-stops can over-sell and flip you short."""
        return self.mods_used >= self.cfg.mod_cap - self.cfg.mod_reserve

    def rebase(self, new_offset: int) -> None:
        self.sent = self.base = self.pending = new_offset
        self.mods_used, self.inflight = 0, False

    def on_result(self, ok: bool) -> None:
        """Call from the order-update postback / modify_order response."""
        self.inflight = False
        if ok:
            self.sent = self.pending
        # on failure `sent` is unchanged -> next poll() retries with fresh target.
        # NEVER trust optimistic state: reconcile with the order book on errors.


# ---------------------------------------------------------------- self test
if __name__ == "__main__":
    import random
    import time

    rng = random.Random(1)

    def run_path(side: int, steps: int, trend: float, vol: float, seed: int):
        r = random.Random(seed)
        entry_px = 150.00
        et = px_to_ticks(entry_px)
        fric = 22                                   # ticks of round-trip friction (example)
        be = be_offset_ticks(side, entry_px, entry_px + side * fric / TICK_INV)
        ts = 0
        eng = TieredProfitRatchetEngine(side, et, atr_t=40, fric_t=fric, be_off_t=be, ts_ns=ts)
        bucket = TokenBucket(3.0, 3.0, ts)
        sync = ExchangeStopSync(-eng.r0 - 20, bucket)
        px = float(et)
        prev_s = eng.s
        mods = 0
        for i in range(steps):
            ts += 100_000_000                        # 10 ticks/s
            px += side * trend + r.gauss(0, vol)
            exec_t = int(round(px))
            ofi = r.gauss(side * (1.0 if trend > 0 else -1.0), 1.0)
            code = eng.on_tick(ts, exec_t, ofi * side, ofi * side * 0.5, 0.5, 0.6,
                               sigma_tps=vol * 3.16, hazard=1 / 120.0, spread_t=2,
                               p_cont=0.65)
            assert eng.s >= prev_s, "stop moved backwards!"
            prev_s = eng.s
            if code == EXIT:
                break
            out = sync.poll(ts, eng.s, eng.stop_dist)
            if out is not None:
                mods += 1
                sync.on_result(True)
        return eng, mods, i

    # 1) monotonic fuzz on 4000 random paths, both sides
    n = 0
    for k in range(4000):
        run_path(1 if k % 2 else -1, 3000, rng.uniform(-0.4, 0.6), rng.uniform(0.5, 4), k)
        n += 1
    print(f"monotonic fuzz OK on {n} paths")

    # 2) strong runner: how many exchange modifications for a 100-point (2000-tick) move?
    eng, mods, i = run_path(1, 6000, 0.35, 1.5, 123)
    print(f"runner: peak {eng.m} ticks ({eng.m/20:.1f} pts), exit reason {eng.reason}, "
          f"final lock {eng.s} ticks, exchange mods used {mods} (cap 23)")

    # 2b) runner that reverses: how much of the peak do we keep, and why did we exit?
    def run_rev(seed):
        r = random.Random(seed); side = 1; et = 3000; ts = 0
        eng = TieredProfitRatchetEngine(side, et, 40, 22, 22, ts)
        px = float(et)
        for i in range(8000):
            ts += 100_000_000
            tr = 0.3 if i < 3000 else -0.5
            px += tr + r.gauss(0, 1.5)
            ofi = r.gauss(1.0 if tr > 0 else -1.0, 1.0)
            if eng.on_tick(ts, int(round(px)), ofi, ofi * .5, .5, .6 if tr > 0 else .3,
                           4.7, 1 / 120.0, 2, .65 if tr > 0 else .35) == EXIT:
                return eng.m, eng.s, eng.reason
        return eng.m, eng.s, eng.reason
    caps = [run_rev(k) for k in range(200)]
    ratio = sum(s / m for m, s, _ in caps if m > 0) / len(caps)
    print(f"reversal test: mean (lock at exit / peak) = {ratio:.2f}; exit reasons "
          f"{ {r: sum(1 for *_, x in caps if x == r) for r in (1, 2, 3)} }")

    # 3) ULP / tick checks
    assert px_to_ticks(123.45) == 2469 and ticks_to_px(2469) == 123.45
    assert ceil_ticks(123.45000000000002) == 2469 and ceil_ticks(123.4501) == 2470

    # 4) latency
    eng = TieredProfitRatchetEngine(1, 3000, 40, 22, 22, 0)
    N = 300_000
    t0 = time.perf_counter_ns()
    ts = 0
    for i in range(N):
        ts += 1_000_000
        eng.on_tick(ts, 3000 + (i % 50), 0.3, 0.2, 0.1, 0.5, 6.0, 1 / 60, 2, 0.6)
        if eng.closed:
            eng = TieredProfitRatchetEngine(1, 3000, 40, 22, 22, ts)
    dt = (time.perf_counter_ns() - t0) / N
    print(f"on_tick: {dt/1000:.2f} us/tick (CPython {__import__('sys').version.split()[0]})")

"""
reflexivity_gauge.py

O(1)-per-tick approximation of a Hawkes branching ratio, designed for a
1-second aggregated volume feed and a single-threaded asyncio loop with
a sub-millisecond SLA.

---------------------------------------------------------------------------
WHAT THIS IS
---------------------------------------------------------------------------
Standard Hawkes branching-ratio estimation requires MLE over a kernel
alpha*beta*exp(-beta*t) fit to individual event timestamps. That's an
iterative optimization (L-BFGS-B, etc.) and is incompatible with your
constraints (no tick-by-tick MBO data, no blocking optimizer calls in
the event loop).

Instead, this treats the 1-second-binned volume series as an INAR(1)
process (the discrete-time analogue of a self-exciting point process --
see Kirchner, "Hawkes and INAR(infinity) processes", Stoch. Proc. Appl.
2016, for the formal connection). Under that approximation, the lag-1
Yule-Walker autocorrelation coefficient of the binned series:

    rho_hat = Cov(V_k, V_{k-1}) / Var(V_{k-1})

is a direct proxy for the branching ratio n AT THE 1-SECOND TIMESCALE.
It does not require resolving individual parent-child trade triggers --
it only asks "is current activity abnormally predictive of the next
bucket's activity", which is reflexivity as observable at your actual
data resolution.

Cov and Var are tracked via exponentially-weighted moving moments. This
is not a shortcut taken for convenience: EWMA is the steady-state
(converged-gain) solution of a Kalman filter for a random-walk-plus-noise
state model, so this class is already doing the "two-state Kalman filter"
you asked about in Section 2 -- without needing to propagate a 2x2
covariance matrix every tick, because the gain has already converged to
a constant. That's what makes it truly O(1).

---------------------------------------------------------------------------
HONEST LIMITATIONS (read before wiring this into live risk logic)
---------------------------------------------------------------------------
1. rho_hat == n only under the INAR(1)/exponential-kernel approximation.
   It is a monotone reflexivity PROXY, not a literally-MLE-fitted Hawkes
   branching ratio. Treat it as a calibrated heuristic, validate against
   your own backtest before trusting it as a veto gate.
2. Sub-second (<1s) cascades are invisible to this estimator by
   construction. That's fine ONLY insofar as your own execution latency
   (order API ~50-100ms per your notes) means you can't act on sub-second
   dynamics anyway -- the estimator's blind spot matches your
   actionable timescale. If you later add colocated/faster execution,
   this proxy stops being sufit needs re-deriving at finer bins.
3. rho_hat is noisy on small samples (thin volume, market open). The
   z-score veto uses a slow baseline specifically to avoid conflating
   "low sample, high variance" with "genuine regime change" -- but you
   should still floor n_est's reliability by tracking sample count /
   warm-up time and suppressing vetoes during the warm-up window.
4. This estimates a RISK/VETO signal (when NOT to trade), not a
   directional signal (which way to trade). Whether gating on it
   improves realized Sharpe vs. just avoiding realized drawdown is an
   empirical question specific to your data -- backtest it, don't
   assume it.

---------------------------------------------------------------------------
COMPLEMENTARY CROSS-CHECK (not implemented here, for reference)
---------------------------------------------------------------------------
A second, independent O(1) estimator comes from the Fano factor
(index of dispersion) of the raw count/volume series. For a stationary
Hawkes process, Var(N(T))/Mean(N(T)) -> 1/(1-n)^2 as T grows, so:

    n_fano = 1 - 1 / sqrt(Fano_factor)

This needs a running Var/Mean of raw bucket volume (not the lag-1 cross
term), computed the same EWMA way. Useful as a second opinion that
doesn't depend on the AR(1) assumption -- if rho_hat and n_fano diverge
sharply, that's itself informative (it means the INAR(1) approximation
is breaking down, e.g. because of strong intra-bucket clustering).
"""

import math


class ReflexivityGauge:
    """
    O(1) recursive branching-ratio / reflexivity proxy for a 1s-binned
    volume feed. No scipy, no numpy, no windows -- pure EWMA state.

    Usage:
        gauge = ReflexivityGauge()
        result = gauge.update(volume_delta=net_vol, current_time=ts)
        if result["veto"]:
            skip_trade()
    """

    __slots__ = (
        "alpha_fast", "alpha_slow", "eps",
        "mean_v", "var_v", "cov_v", "last_v",
        "n_est", "n_mean", "n_var",
        "warmup_ticks", "min_warmup",
    )

    def __init__(
        self,
        halflife_fast_s: float = 30.0,
        halflife_slow_s: float = 600.0,
        min_warmup_ticks: int = 60,
        eps: float = 1e-9,
    ):
        """
        halflife_fast_s: EWMA halflife for the current rho estimate.
            Shorter = more reactive to recent bursts, noisier.
        halflife_slow_s: EWMA halflife for the *baseline* mean/var of
            rho itself, used for the z-score veto. Should be well
            above your typical regime duration (10 min default).
        min_warmup_ticks: suppress veto decisions until this many
            updates have been seen, to avoid false triggers on a
            thin/noisy sample right after startup or market open.
        """
        # halflife -> EWMA decay factor: alpha = 1 - exp(-ln2 / halflife)
        self.alpha_fast = 1.0 - math.exp(-math.log(2) / halflife_fast_s)
        self.alpha_slow = 1.0 - math.exp(-math.log(2) / halflife_slow_s)
        self.eps = eps

        self.mean_v = None
        self.var_v = 0.0
        self.cov_v = 0.0
        self.last_v = None

        self.n_est = 0.0
        self.n_mean = 0.0
        self.n_var = eps

        self.warmup_ticks = 0
        self.min_warmup = min_warmup_ticks

    def update(self, volume_delta: float, current_time: float) -> dict:
        """
        O(1) update. Call once per 1s bucket as it arrives.

        volume_delta: net volume (or trade count, if your feed exposes
            it) for this bucket. Sign is discarded -- this tracks
            ACTIVITY magnitude / self-referential clustering, not
            price direction.
        current_time: bucket timestamp (unused in the math directly,
            kept in the signature for logging/gap-detection -- see
            note below on irregular bucket spacing).

        Returns a dict: n_est, n_baseline, z_score, veto, warm.
        """
        v = abs(volume_delta)
        self.warmup_ticks += 1

        if self.last_v is None:
            # seed on first observation, nothing to correlate against yet
            self.mean_v = v
            self.var_v = 0.0
            self.cov_v = 0.0
            self.last_v = v
            return self._output(veto=False, z=0.0)

        a = self.alpha_fast
        prev_mean = self.mean_v

        # EWMA mean update
        self.mean_v = (1.0 - a) * self.mean_v + a * v

        # demeaned current and lagged values (Yule-Walker style, using
        # the pre-update mean so both terms share one reference point)
        dv = v - prev_mean
        dv_lag = self.last_v - prev_mean

        # EWMA variance and lag-1 covariance
        self.var_v = (1.0 - a) * self.var_v + a * (dv * dv)
        self.cov_v = (1.0 - a) * self.cov_v + a * (dv * dv_lag)

        denom = self.var_v + self.eps
        rho = self.cov_v / denom
        rho = max(0.0, min(rho, 0.999))  # clip to a stable/valid range

        self.n_est = rho
        self.last_v = v

        # track the baseline distribution of n_est for a REGIME-RELATIVE
        # (not absolute) veto threshold
        b = self.alpha_slow
        d_n = self.n_est - self.n_mean
        self.n_mean = (1.0 - b) * self.n_mean + b * self.n_est
        self.n_var = (1.0 - b) * self.n_var + b * (d_n * d_n)

        n_std = math.sqrt(self.n_var + self.eps)
        z = (self.n_est - self.n_mean) / n_std if n_std > self.eps else 0.0

        warm = self.warmup_ticks >= self.min_warmup

        # dynamic threshold (z-score excursion from rolling baseline)
        # PLUS a hard floor as a backstop -- tune both against your
        # own backtested veto-rate / avoided-drawdown tradeoff.
        veto = warm and ((self.n_est > 0.90) or (z > 3.0))

        return self._output(veto=veto, z=z)

    def _output(self, veto: bool, z: float) -> dict:
        return {
            "n_est": round(self.n_est, 4),
            "n_baseline": round(self.n_mean, 4),
            "z_score": round(z, 3),
            "veto": veto,
            "warm": self.warmup_ticks >= self.min_warmup,
        }


if __name__ == "__main__":
    # Sanity/timing check -- confirms this is nowhere near the 0.1ms budget.
    import random
    import timeit

    gauge = ReflexivityGauge()
    random.seed(0)

    def run_one():
        gauge.update(random.uniform(-500, 500), 0.0)

    # warm it up first so the timed calls reflect steady-state cost
    for _ in range(200):
        run_one()

    n_calls = 100_000
    elapsed = timeit.timeit(run_one, number=n_calls)
    print(f"avg update() latency: {elapsed / n_calls * 1e6:.3f} microseconds")
    print(gauge.update(50, 0.0))

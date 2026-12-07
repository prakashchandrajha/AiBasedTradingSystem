from bisect import bisect_left
from collections import deque
from typing import Dict, Optional, List, Tuple, Any
import math
import time

__risk_class__ = "R5"

class ExpHawkesState:
    def __init__(self, mu: float = 0.0, alpha: float = 0.8, beta: float = 1.0):
        self.mu, self.alpha, self.beta = mu, alpha, beta
        self.R, self.last_t = 0.0, None

    def on_event(self, t: float) -> float:
        if self.last_t is not None:
            dt = max(0.0, t - self.last_t)
            self.R *= math.exp(-self.beta * dt)
        self.R += 1.0
        self.last_t = t
        return self.mu + self.alpha * self.R

    def intensity_at(self, t: float) -> float:
        if self.last_t is None: return self.mu
        dt = max(0.0, t - self.last_t)
        return self.mu + self.alpha * self.R * math.exp(-self.beta * dt)

class OnlineMoments:
    """
    Exponentially Weighted Moving Moments (EWM) to prevent early morning bursts 
    from permanently inflating the daily variance.
    """
    def __init__(self, alpha: float = 0.001):
        self.alpha = alpha
        self.mean = 0.0
        self.var = 0.0
        self.n = 0

    def update(self, x: float):
        self.n += 1
        if self.n == 1:
            self.mean = x
            self.var = 0.0
        else:
            current_alpha = max(self.alpha, 1.0 / self.n)
            diff = x - self.mean
            self.mean += current_alpha * diff
            self.var = (1 - current_alpha) * (self.var + current_alpha * diff * diff)

    def zscore(self, x: float) -> float:
        if self.n < 30: return 0.0   # insufficient baseline — don't trust it yet
        return (x - self.mean) / math.sqrt(self.var) if self.var > 0 else 0.0

class LOBShapeImbalance:
    """
    Exponentially Weighted Limit Order Book Imbalance.
    Instead of naive Best Bid/Ask volume, weights the full 5-level depth
    using an exponential decay parameter (alpha) based on distance from the touch.
    """
    def __init__(self, alpha: float = 0.5):
        self.alpha = alpha
        
    def compute_weighted_imbalance(self, depth: Dict) -> float:
        """
        Returns a value between -1.0 (heavy ask pressure) and +1.0 (heavy bid pressure).
        """
        if not depth or not depth.get("buy") or not depth.get("sell"):
            return 0.0
            
        best_bid = depth["buy"][0]["price"]
        best_ask = depth["sell"][0]["price"]
        
        if best_bid <= 0 or best_ask <= 0:
            return 0.0
            
        weighted_bid_vol = 0.0
        for l in depth["buy"]:
            if l["price"] > 0:
                dist = (best_bid - l["price"]) / best_bid * 10000 # distance in bps
                weighted_bid_vol += l["quantity"] * math.exp(-self.alpha * dist)
                
        weighted_ask_vol = 0.0
        for l in depth["sell"]:
            if l["price"] > 0:
                dist = (l["price"] - best_ask) / best_ask * 10000 # distance in bps
                weighted_ask_vol += l["quantity"] * math.exp(-self.alpha * dist)
                
        total_vol = weighted_bid_vol + weighted_ask_vol
        if total_vol == 0:
            return 0.0
            
        return (weighted_bid_vol - weighted_ask_vol) / total_vol

class HoltLinearTracker:
    """
    Holt's Linear (double exponential) smoothing to forecast a signal's trend.
    Used for predictive pre-positioning over latency-constrained retail APIs.
    """
    def __init__(self, alpha: float = 0.2, beta: float = 0.1):
        self.alpha = alpha
        self.beta = beta
        self.level = None
        self.trend = 0.0
        
    def update(self, value: float) -> Tuple[float, float]:
        if self.level is None:
            self.level = value
            self.trend = 0.0
            return self.level, self.trend
            
        prev_level = self.level
        self.level = self.alpha * value + (1.0 - self.alpha) * (self.level + self.trend)
        self.trend = self.beta * (self.level - prev_level) + (1.0 - self.beta) * self.trend
        return self.level, self.trend

    def reset(self):
        self.level = None
        self.trend = 0.0

class ExecutionOptimizer:
    """
    Execution Edge: Adaptive Pegging & Snipe Detection.
    Determines whether to passively provide liquidity (join bid) or aggressively cross the spread (take ask).
    Enforces exact closed-form critical rank boundary: q_pos_crit = mu_X - sqrt(sigma_X2 * Psi* / (1 - Psi*)).
    """

    @staticmethod
    def compute_critical_queue_rank(
        moments: Any,
        s_bar: float,
        psi_bi: float,
        k_ticks: float = 2.0,
        kappa_ticks: float = 0.35,
        J_bar_ticks: float = 1.0,
    ) -> float:
        """
        Computes the exact closed-form critical queue rank boundary:
          q_pos_crit = mu_X - sqrt( sigma_X2 * Psi* / (1 - Psi*) )
        where:
          Psi* = ((k + J_bar) / (k - kappa)) * psi_bi
        """
        from src.math.queue_invariant_gate import compute_critical_queue_rank as _calc_q_crit
        return _calc_q_crit(
            moments=moments,
            s_bar=s_bar,
            psi_bi=psi_bi,
            k_ticks=k_ticks,
            kappa_ticks=kappa_ticks,
            J_bar_ticks=J_bar_ticks,
        )

    @staticmethod
    def evaluate_queue_clearance(
        q_pos: float,
        q_pos_crit: float,
        mu_X: float,
    ) -> Tuple[bool, float]:
        """
        Validates whether estimated queue position q_pos is within the critical boundary q_pos_crit.
        Returns:
            (is_viable: bool, clearance_surplus: float)
            where clearance_surplus d = mu_X - q_pos
        """
        if not (math.isfinite(q_pos) and math.isfinite(q_pos_crit) and math.isfinite(mu_X)):
            return False, 0.0

        d = mu_X - q_pos
        if d <= 0.0:
            return False, d

        if q_pos > q_pos_crit:
            return False, d

        return True, d

    @staticmethod
    def get_optimal_execution_strategy(
        depth: Dict, 
        side: str, 
        microprice: float, 
        z_forecast: float,
        vpin_toxicity: float = 0.0,
        latency_rtt_s: float = 0.100, # 100ms API ping
        q_pos: float | None = None,
        q_pos_crit: float | None = None,
        mu_X: float | None = None,
    ) -> Tuple[str, float]:
        """
        Returns (OrderType, LimitPrice).
        Uses Cover Orders (CO) mapping mathematically equivalent limits.
        Rejects passive queue joining if q_pos > q_pos_crit.
        """
        if not depth or not depth.get("buy") or not depth.get("sell"):
            return "MARKET", 0.0
            
        best_bid = depth["buy"][0]["price"]
        best_ask = depth["sell"][0]["price"]
        
        spread = best_ask - best_bid
        if spread <= 0:
            return "MARKET", 0.0
            
        # Claude's Toxicity-Scaled Cost Model
        # L_adverse(t) = L_base * (1 + k * VPIN_t)
        k_factor = 2.0 
        adverse_slippage_base = spread * 0.6
        adverse_slippage = adverse_slippage_base * (1.0 + k_factor * vpin_toxicity)

        # Check queue position viability if queue parameters provided
        queue_viable = True
        if q_pos is not None and q_pos_crit is not None:
            eff_mu = mu_X if mu_X is not None else q_pos_crit
            queue_viable, _ = ExecutionOptimizer.evaluate_queue_clearance(q_pos, q_pos_crit, eff_mu)
        
        if side.upper() == "BUY":
            # If the forecasted z-score is extremely high, the book is highly likely to tick up.
            if microprice > (best_bid + adverse_slippage) and z_forecast > 2.5:
                return "MARKET", 0.0  # Take the ask (converted to CO Market in reactor)
            else:
                if not queue_viable:
                    return "REJECT", 0.0
                return "LIMIT", best_bid # Join the bid
        else: # SELL
            if microprice < (best_ask - adverse_slippage) and z_forecast < -2.5:
                return "MARKET", 0.0
            else:
                if not queue_viable:
                    return "REJECT", 0.0
                return "LIMIT", best_ask

from collections import deque
import math

class MicroATRTracker:
    """
    Computes an Exponential Moving Average of True Range (absolute tick deltas).
    Scales the micro-tick deviation to a pseudo-minute comparable ATR.
    """
    def __init__(self, alpha: float = 0.01):
        self.alpha = alpha
        self.last_price = 0.0
        self.ema_atr = 0.0

    def update(self, price: float):
        if self.last_price == 0.0:
            self.last_price = price
            return
            
        tr = abs(price - self.last_price)
        self.last_price = price
        
        if self.ema_atr == 0.0:
            self.ema_atr = tr
        else:
            self.ema_atr = (1 - self.alpha) * self.ema_atr + self.alpha * tr

    @property
    def atr(self) -> float:
        # Scale 1-tick ATR to a 1-minute equivalent (assume ~100 ticks per minute)
        return self.ema_atr * 10.0

class VPINState:
    def __init__(self, bucket_size: float, n_buckets: int = 50):
        self.V = bucket_size          # e.g. ADV / 50 — calibrated, not guessed
        self.n = n_buckets
        self.buy_acc = 0.0
        self.sell_acc = 0.0
        self.last_price = None
        self.oi_window = deque(maxlen=n_buckets)
        self.running_oi_sum = 0.0
        
        # BVC (Bulk Volume Classification) Price Delta Volatility Tracker
        self.dp_moments = OnlineMoments()
        self.last_prob_buy = 0.5

    def _phi(self, x: float) -> float:
        """Standard Normal CDF"""
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

    def _seal_bucket(self):
        oi = abs(self.buy_acc - self.sell_acc)
        if len(self.oi_window) == self.n:
            self.running_oi_sum -= self.oi_window[0]
        self.oi_window.append(oi)
        self.running_oi_sum += oi
        self.buy_acc = 0.0
        self.sell_acc = 0.0

    def on_trade(self, price: float, qty: float):
        if self.last_price is None:
            self.last_price = price
            # On first trade, split evenly (no price delta yet)
            self.buy_acc += qty * 0.5
            self.sell_acc += qty * 0.5
            return
            
        dp = price - self.last_price
        self.last_price = price
        
        # Update price delta moments
        self.dp_moments.update(dp)
        
        # BVC Algorithm: Allocate volume using the CDF of the price delta
        # If variance is zero (e.g. initial ticks), we assume standard deviation is tiny (e.g. 1 tick)
        variance = self.dp_moments.var
        sigma = math.sqrt(variance) if variance > 0 else 0.05
        
        # Centered Z-score
        z_score = (dp - self.dp_moments.mean) / sigma if sigma > 0 else 0.0
        
        # Standard Normal CDF dictates the probability the aggregated volume was buy-initiated
        prob_buy = self._phi(z_score)
        
        # Anomaly cap for single massive block trades/wash trades:
        if qty > self.V:
            prob_buy = max(0.25, min(0.75, prob_buy))
            
        self.last_prob_buy = prob_buy
        
        v_buy = qty * prob_buy
        v_sell = qty * (1.0 - prob_buy)
        total_v = v_buy + v_sell
        
        if total_v <= 0:
            return
            
        fb = v_buy / total_v
        fs = v_sell / total_v
        
        # 1. Fill current partial bucket
        open_volume = self.buy_acc + self.sell_acc
        if open_volume > 0:
            capacity = self.V - open_volume
            consumed_total = min(total_v, capacity)
            self.buy_acc += consumed_total * fb
            self.sell_acc += consumed_total * fs
            total_v -= consumed_total
            if (self.buy_acc + self.sell_acc) >= self.V - 1e-9:
                self._seal_bucket()
                
        # 2. O(1) jump for full buckets
        if total_v >= self.V:
            full_buckets = int(total_v // self.V)
            bucket_buy = self.V * fb
            bucket_sell = self.V * fs
            oi = abs(bucket_buy - bucket_sell)
            
            for _ in range(full_buckets):
                if len(self.oi_window) == self.n:
                    self.running_oi_sum -= self.oi_window[0]
                self.oi_window.append(oi)
                self.running_oi_sum += oi
                
            consumed_total = full_buckets * self.V
            total_v -= consumed_total

        # 3. Add remaining volume to the new bucket
        if total_v > 1e-9:
            self.buy_acc += total_v * fb
            self.sell_acc += total_v * fs

    @property
    def vpin(self) -> Optional[float]:
        if len(self.oi_window) < self.n:
            return None   # not enough buckets yet — say so, don't fake a number
        return self.running_oi_sum / (self.n * self.V)

class IcebergTracker:
    def __init__(self, refill_threshold: int = 3, tolerance: float = 0.8):
        self.state: Dict[float, Dict[str, Any]] = {}   # price -> {'qty':..,'orders':..,'refills':..,'consumed_since_refill':bool}
        self.R = refill_threshold
        self.tol = tolerance

    def on_depth_update(self, side_levels: List[Dict]):
        seen = set()
        for level in side_levels:
            price = level["price"]
            qty = level["quantity"]
            orders = level["orders"]
            seen.add(price)
            s = self.state.get(price)
            if s is None:
                self.state[price] = {'qty': qty, 'orders': orders, 'refills': 0, 'consumed': False}
                continue

            if qty < s['qty'] * (1 - self.tol):     # meaningfully consumed
                s['consumed'] = True
            elif s.get('consumed') and qty >= s['qty'] * self.tol and orders <= 1:
                # came back to ~pre-consumption size, still shows as ONE order
                s['refills'] += 1
                s['consumed'] = False

            s['qty'], s['orders'] = qty, orders

        # prices that scrolled out of the visible top-5 — drop, don't accumulate
        for stale in set(self.state) - seen:
            del self.state[stale]

    def is_iceberg(self, price: float) -> bool:
        s = self.state.get(price)
        return s is not None and s['refills'] >= self.R

class QueuePositionEstimator:
    """
    Probabilistic prior for L2 queue position.
    """
    def __init__(self):
        pass

    def estimate_time_to_fill(self, placed_depth: float, lambda_execution_ahead: float) -> float:
        """
        E[rank] = D_placement / 2
        E[time_to_front] = (D_placement / 2) / lambda_execution_ahead
        """
        if lambda_execution_ahead <= 0:
            return float('inf')
            
        expected_rank = placed_depth / 2.0
        expected_time_to_fill = expected_rank / lambda_execution_ahead
        return expected_time_to_fill

class RegimeConfidenceLayer:
    """
    Fast/Slow gauge divergence to detect Hawkes unit-root criticality.
    Also incorporates zero-cost Macro Regime gating (VIX, USDINR, CRUDEOIL).
    """
    def __init__(self, divergence_threshold: float = 2.0, oi_walls: Optional[Dict[str, Any]] = None):
        self.threshold = divergence_threshold
        self.oi_walls: Optional[Dict[str, Any]] = oi_walls
        self._auto_load_enabled: bool = False
        self._disable_wall_reload: bool = False
        self._oi_last_check_ts: float = 0.0
        self._oi_search_roots: Optional[List[Any]] = None

    def load_oi_walls_from_morning_intel(
        self,
        trading_date: Optional[str] = None,
        search_roots: Optional[List[Any]] = None,
    ) -> bool:
        """Load today's Zerodha-computed option-chain OI walls from morning_intel.json (no network I/O)."""
        import json
        from datetime import datetime
        from pathlib import Path
        from zoneinfo import ZoneInfo

        self._auto_load_enabled = True
        self._oi_last_check_ts = time.time()
        if search_roots is not None:
            self._oi_search_roots = search_roots

        today_str = trading_date or datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
        roots = search_roots if search_roots is not None else self._oi_search_roots
        if roots is None:
            desk_root = Path(__file__).resolve().parents[2]
            roots = [desk_root / "data", desk_root.parent / "data"]

        for data_root in roots:
            for candidate in (
                Path(data_root) / "by_date" / today_str / "inputs" / "morning_intel.json",
                Path(data_root) / "morning_intel.json",
            ):
                if not candidate.exists():
                    continue
                try:
                    payload = json.loads(candidate.read_text(encoding="utf-8"))
                    d = payload.get("data", {})
                    if d.get("trading_date") != today_str:
                        continue
                    walls = d.get("oi_walls")
                    if isinstance(walls, dict) and walls:
                        self.oi_walls = walls
                        return True
                except Exception:
                    continue
        self.oi_walls = None
        return False

    @staticmethod
    def _canonical_wall_key(symbol: str) -> Optional[str]:
        u = str(symbol).upper()
        if "BANKNIFTY" in u or "NIFTY BANK" in u:
            return "BANKNIFTY"
        if "NIFTY" in u and "FIN" not in u and "MIDCP" not in u:
            return "NIFTY"
        return None

    def is_near_options_wall(self, symbol: str, price: float, direction: str) -> bool:
        if price <= 0:
            return False

        if self._auto_load_enabled and not self._disable_wall_reload and (time.time() - self._oi_last_check_ts) >= 60.0:
            self.load_oi_walls_from_morning_intel()

        # Use pure Index Option strike intervals (NIFTY=50, BANKNIFTY=100)
        interval = 50
        if "BANKNIFTY" in symbol or "NIFTY BANK" in symbol:
            interval = 100
        elif "FINNIFTY" in symbol:
            interval = 50
        elif "MIDCPNIFTY" in symbol:
            interval = 25
        elif "SENSEX" in symbol:
            interval = 100
        else:
            interval = 50

        wall_threshold = max(2.0, 0.08 * interval)

        if isinstance(self.oi_walls, dict):
            key = self._canonical_wall_key(symbol)
            und_walls = self.oi_walls.get(key) if key else None
            if isinstance(und_walls, dict):
                strikes = und_walls.get("ce_walls" if direction == "LONG" else "pe_walls") or []
                if strikes:
                    for raw_k in strikes:
                        try:
                            k = float(raw_k)
                        except (TypeError, ValueError):
                            continue
                        if direction == "LONG" and 0.0 <= (k - price) <= wall_threshold:
                            return True
                        if direction == "SHORT" and 0.0 <= (price - k) <= wall_threshold:
                            return True
                    return False

        remainder = price % interval
        if direction == "LONG":
            dist_to_strike = interval - remainder
            if dist_to_strike <= wall_threshold:
                return True
        elif direction == "SHORT":
            dist_to_strike = remainder
            if dist_to_strike <= wall_threshold:
                return True

        return False
        
    def check_trust(self, fast_z_score: float, slow_z_score: float, macro_state: dict = None, symbol: str = "", price: float = 0.0, direction: str = "", z_forecast: float = 0.0) -> bool:
        """
        Returns False (veto) if:
        1. Fast and slow micro-estimators diverge wildly.
        2. Macro environment is extremely hostile (e.g., VIX spiking).
        3. Options Wall Defense: Price is within 0.15% of a Major Round Number strike (vetoed unless z_forecast > 3.0).
        """
        # Micro divergence check
        divergence = abs(fast_z_score - slow_z_score)
        if divergence >= self.threshold:
            return False
            
        # Options Wall Defense Check
        if symbol and price > 0 and direction and z_forecast <= 3.0:
            if self.is_near_options_wall(symbol, price, direction):
                return False
                
        # Macro hostile environment check (Fail-Open: if no data, allow)
        if macro_state:
            # Panic Condition 1: VIX is spiking heavily (+2.5% in 5m) or absolute level > 25
            vix_state = macro_state.get("INDIA VIX", {})
            if vix_state.get("level", 0) > 25.0:
                return False
            if vix_state.get("delta_5m") is not None and vix_state["delta_5m"] > 2.5:
                return False
                
            # Panic Condition 2: USDINR depreciating fast (+0.2% in 5m)
            usdinr_state = macro_state.get("USDINR", {})
            if usdinr_state.get("delta_5m") is not None and usdinr_state["delta_5m"] > 0.2:
                return False
                
            # Panic Condition 3: Crude oil shock (+1.0% in 5m)
            crude_state = macro_state.get("CRUDEOIL", {})
            if crude_state.get("delta_5m") is not None and crude_state["delta_5m"] > 1.0:
                return False
                
        return True

class MacroRegimeTracker:
    """
    Zero-cost macro regime tracking.
    Maintains a rolling 5-minute window of ticks for macro symbols to compute velocity.
    """
    def __init__(self, max_age_sec: int = 300, max_ticks: int = 3000):
        self.max_age_sec = max_age_sec
        # We store (timestamp, price) tuples. 3000 ticks retains >5 mins at up to 10 ticks/sec.
        self.history: Dict[str, deque] = {}
        self._ts_history: Dict[str, deque] = {}
        self._ts_monotonic: Dict[str, bool] = {}
        self.max_ticks = max_ticks
        
    def on_tick(self, symbol: str, price: float, ts: float):
        if symbol not in self.history:
            self.history[symbol] = deque(maxlen=self.max_ticks)
            self._ts_history[symbol] = deque(maxlen=self.max_ticks)
            self._ts_monotonic[symbol] = True
        ts_dq = self._ts_history[symbol]
        if ts_dq and ts < ts_dq[-1]:
            self._ts_monotonic[symbol] = False
        self.history[symbol].append((ts, price))
        ts_dq.append(ts)
        
    def get_state(self, now: float | None = None) -> dict:
        state = {}
        for sym, dq in self.history.items():
            if not dq:
                continue
                
            curr_now = now if now is not None else (dq[-1][0] if abs(time.time() - dq[-1][0]) > 3600 else time.time())
            current_price = dq[-1][1]
            state[sym] = {"level": current_price, "delta_1m": None, "delta_5m": None}
            
            n_pts = len(dq)
            ts_dq = getattr(self, "_ts_history", {}).get(sym)
            is_mono = getattr(self, "_ts_monotonic", {}).get(sym, False) and ts_dq is not None and len(ts_dq) == n_pts

            if is_mono:
                oldest_5m_idx = bisect_left(ts_dq, curr_now - (self.max_age_sec + 30))
                oldest_1m_idx = max(0, bisect_left(ts_dq, curr_now - 60) - 1)
            else:
                oldest_5m_idx = 0
                while oldest_5m_idx < n_pts and curr_now - dq[oldest_5m_idx][0] > self.max_age_sec + 30:  # 30s grace
                    oldest_5m_idx += 1
                oldest_1m_idx = n_pts - 1
                while oldest_1m_idx >= 0 and curr_now - dq[oldest_1m_idx][0] <= 60:
                    oldest_1m_idx -= 1
                oldest_1m_idx = max(0, oldest_1m_idx)

            # 5-minute delta
            if oldest_5m_idx < n_pts:
                old_ts_5m, old_price_5m = dq[oldest_5m_idx]
                # Only trust it if it's actually ~5 mins old (at least 3 mins)
                if curr_now - old_ts_5m > 180:
                    state[sym]["delta_5m"] = ((current_price - old_price_5m) / old_price_5m) * 100.0
                    
            # 1-minute delta
            if oldest_1m_idx < n_pts:
                old_ts_1m, old_price_1m = dq[oldest_1m_idx]
                if curr_now - old_ts_1m > 30:
                    state[sym]["delta_1m"] = ((current_price - old_price_1m) / old_price_1m) * 100.0
                    
        return state

    def check_macro_panic(
        self,
        now: float | None = None,
        *,
        vix_level_limit: float = 25.0,
        vix_spike_pct: float = 2.5,
        usdinr_spike_pct: float = 0.2,
        crude_spike_pct: float = 1.0,
    ) -> tuple[bool, str]:
        """
        Global macro circuit breaker:
        Vetoes entries during systemic shocks:
        - VIX > vix_level_limit or VIX spiking > vix_spike_pct in 5m
        - USDINR spiking > usdinr_spike_pct in 5m
        - Crude Oil spiking > crude_spike_pct in 5m
        """
        state = self.get_state(now)
        vix_state = state.get("INDIA VIX", {})
        if vix_state.get("level", 0) > vix_level_limit:
            return True, f"MACRO_PANIC: INDIA VIX {vix_state.get('level'):.2f} > {vix_level_limit:.1f}"
        if vix_state.get("delta_5m") is not None and vix_state["delta_5m"] > vix_spike_pct:
            return True, f"MACRO_PANIC: INDIA VIX spiking +{vix_state['delta_5m']:.2f}% in 5m"

        usdinr_state = state.get("USDINR", {})
        if usdinr_state.get("delta_5m") is not None and usdinr_state["delta_5m"] > usdinr_spike_pct:
            return True, f"MACRO_PANIC: USDINR spiking +{usdinr_state['delta_5m']:.2f}% in 5m"

        crude_state = state.get("CRUDEOIL", {})
        if crude_state.get("delta_5m") is not None and crude_state["delta_5m"] > crude_spike_pct:
            return True, f"MACRO_PANIC: CRUDEOIL spiking +{crude_state['delta_5m']:.2f}% in 5m"

        return False, "OK"



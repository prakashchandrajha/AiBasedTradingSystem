import math
import time
from collections import deque
from typing import Dict, List, Tuple, Optional

class JitterAdjustedEMA:
    """
    EMA that dynamically adjusts alpha based on the elapsed time between updates,
    accounting for feed jitter and throttling.
    α = 1 − exp(−Δt/τ)
    """
    def __init__(self, tau: float):
        self.tau = tau
        self.value = 0.0
        self.last_t = None
        
    def update(self, new_value: float, t: float = None) -> float:
        if t is None:
            t = time.time()
        
        if self.last_t is None:
            self.value = new_value
            self.last_t = t
            return self.value
            
        dt = max(0.0, t - self.last_t)
        self.last_t = t
        
        alpha = 1.0 - math.exp(-dt / self.tau)
        self.value = self.value + alpha * (new_value - self.value)
        return self.value


class KylesLambda:
    """
    Estimates Kyle's Lambda (λ̂) over a rolling window.
    λ̂ = Cov(Δmid, signed V) / Var(signed V)
    """
    def __init__(self, window_size: int = 150):
        self.window_size = window_size
        self.history = deque()
        
    def update(self, delta_mid: float, signed_volume: float) -> Optional[float]:
        self.history.append((delta_mid, signed_volume))
        if len(self.history) > self.window_size:
            self.history.popleft()
            
        if len(self.history) < 2:
            return None
            
        mean_v = sum(v for _, v in self.history) / len(self.history)
        mean_p = sum(p for p, _ in self.history) / len(self.history)
        
        cov_pv = sum((p - mean_p) * (v - mean_v) for p, v in self.history) / (len(self.history) - 1)
        var_v = sum((v - mean_v)**2 for _, v in self.history) / (len(self.history) - 1)
        
        if var_v <= 1e-9:
            return None
            
        # lambda is expected price impact per unit volume
        return cov_pv / var_v


class EntropyProduction:
    """
    Calculates the Time-Irreversible Entropy Production Rate in the order book state space.
    States: (Depth imbalance in 5 bins) x (sign of Δmid in 3 values) = 15 states.
    """
    def __init__(self, window_size: int = 150, pseudo_count: float = 0.1):
        self.window_size = window_size
        self.pseudo_count = pseudo_count
        self.transitions = deque()
        self.counts = {}
        self.last_state = None
        self.last_entropy = 0.0
        
    def get_state(self, depth_imbalance: float, delta_mid: float) -> int:
        b_imb = 0
        if depth_imbalance < -0.6: b_imb = 0
        elif depth_imbalance < -0.2: b_imb = 1
        elif depth_imbalance <= 0.2: b_imb = 2
        elif depth_imbalance <= 0.6: b_imb = 3
        else: b_imb = 4
        
        b_mid = 0
        if delta_mid < -0.01: b_mid = 0
        elif delta_mid > 0.01: b_mid = 2
        else: b_mid = 1
        
        return b_imb * 3 + b_mid
        
    def update(self, state: int) -> float:
        """
        Record a transition and return instantaneous S_W(t).
        """
        if self.last_state is None:
            self.last_state = state
            self.last_entropy = 0.0
            return self.last_entropy
            
        trans = (self.last_state, state)
        self.last_state = state
        
        self.transitions.append(trans)
        self.counts[trans] = self.counts.get(trans, 0) + 1
        
        if len(self.transitions) > self.window_size:
            dropped = self.transitions.popleft()
            self.counts[dropped] -= 1
            
        entropy = 0.0
        # Calculate S_W(t) = Σ ln[ P(fwd) / P(bwd) ]
        for t_k in self.transitions:
            forward = t_k
            backward = (t_k[1], t_k[0])
            
            p_f = self.counts.get(forward, 0) + self.pseudo_count
            p_b = self.counts.get(backward, 0) + self.pseudo_count
            
            entropy += math.log(p_f / p_b)
            
        self.last_entropy = entropy
        return self.last_entropy

    @property
    def current_entropy(self) -> float:
        """Return the last computed value without recording a transition."""
        return self.last_entropy


class STEREngine:
    """
    Stochastic Thermodynamic Entropy Residual Engine.
    Replaces KALV. Computes Kyle's Lambda Residual and Entropy Production.
    """
    def __init__(self, window_size: int = 150):
        self.kyles_lambda = KylesLambda(window_size=window_size)
        self.entropy = EntropyProduction(window_size=window_size)
        self.ema_imbalance = JitterAdjustedEMA(tau=5.0) # 5 second decay
        
    def update(self, ts: float, delta_mid: float, signed_volume: float, raw_depth_imbalance: float, ofi: float) -> dict:
        lam = self.kyles_lambda.update(delta_mid, signed_volume)
        
        # Smooth depth imbalance for state categorization
        smoothed_imb = self.ema_imbalance.update(raw_depth_imbalance, t=ts)
        
        state = self.entropy.get_state(smoothed_imb, delta_mid)
        s_w = self.entropy.update(state)
        
        residual = 0.0
        if lam is not None:
            # R = ΔP − λ̂·OFI
            # If residual is negative, price moved LESS than OFI predicts (Absorption)
            residual = delta_mid - (lam * ofi)
            
        return {
            "timestamp": ts,
            "entropy_production": s_w,
            "kyles_lambda": lam,
            "absorption_residual": residual,
            "state": state,
            "smoothed_imbalance": smoothed_imb,
            "delta_mid": delta_mid,
            "signed_volume": signed_volume,
            "raw_depth_imbalance": raw_depth_imbalance,
            "ofi": ofi,
        }

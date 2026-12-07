"""Bounded sequential causal evidence accumulator across independent microstructure families."""
from __future__ import annotations

import math
from src.entry.models import EvidenceSnapshot, FlowFeaturesSnapshot


class EvidenceAccumulator:
    """SPRT-style bounded directional evidence accumulator (not calibrated probabilities).

    Features accumulate asymmetrically across independent signal families with wall-clock
    decay, capped dt weights against snapshot bursts, opposite-flow contradiction decay,
    and strict freeze/decay during cross-gap or degraded data intervals.
    """

    def __init__(
        self,
        *,
        max_evidence: float = 10.0,
        tau_wall_sec: float = 9.0,
        tau_0dte_sec: float = 7.0,
        contradict_decay_rate: float = 0.55,
        use_volume: bool = True,
        use_vwap_context: bool = True,
        use_resting_book: bool = True,
        vel_ref_pts_s: float = 0.45,
        eff_ref: float = 0.22,
        degraded_health_floor: float = 0.70,
    ) -> None:
        self.degraded_health_floor = float(degraded_health_floor)
        self.max_evidence = float(max_evidence)
        self.tau_wall_sec = float(tau_wall_sec)
        self.tau_0dte_sec = float(tau_0dte_sec)
        self.contradict_decay_rate = float(contradict_decay_rate)
        self.use_volume = bool(use_volume)
        self.use_vwap_context = bool(use_vwap_context)
        self.use_resting_book = bool(use_resting_book)
        self.vel_ref_pts_s = float(vel_ref_pts_s)
        self.eff_ref = float(eff_ref)

        self.ce_evidence: float = 0.0
        self.pe_evidence: float = 0.0
        self._last_ts: float | None = None

    def reset(self) -> None:
        self.ce_evidence = 0.0
        self.pe_evidence = 0.0
        self._last_ts = None

    def _side_increment(self, f: FlowFeaturesSnapshot, *, sign: float, dt_eff: float) -> tuple[float, dict[str, float]]:
        """Evaluate directional per-tick family contributions symmetrically (+1=CE, -1=PE)."""
        # Family 1: Futures displacement, velocity, acceleration & directional efficiency
        v5_d = sign * f.vel_5s
        v10_d = sign * f.vel_10s
        acc_d = sign * f.accel_5s
        d5_d = sign * f.disp_5s
        eff_blend = 0.6 * f.eff_10s + 0.4 * f.eff_30s
        brk_dir = f.brk_180s_bull if sign > 0 else f.brk_180s_bear
        pb_decel = f.pullback_decel_bull if sign > 0 else f.pullback_decel_bear

        f1_raw = 0.0
        if v5_d > 0.08 and (d5_d > 0.35 or brk_dir or pb_decel):
            vel_term = min(1.3, v5_d / max(0.10, self.vel_ref_pts_s))
            eff_term = min(1.2, eff_blend / max(0.05, self.eff_ref))
            acc_term = 0.22 if acc_d > 0.02 else 0.0
            f1_raw = min(1.15, 0.48 * vel_term * min(1.1, eff_term) + (0.18 if v10_d > 0.12 else 0.0) + acc_term)
        if brk_dir and v5_d > 0.05:
            f1_raw = min(1.35, f1_raw + 0.45)

        # Family 2: Classified traded-volume pressure (discounted linearly by unclassified fraction)
        f2_raw = 0.0
        if self.use_volume:
            vp5_d = sign * f.vol_pressure_5s
            rel15_d = sign * f.reliable_vol_pressure_15s
            p_acc_d = sign * f.pressure_accel_15s
            if rel15_d > 0.04 or (vp5_d * f.classified_ratio_5s) > 0.08:
                f2_raw = min(
                    0.85,
                    0.90 * max(0.0, rel15_d)
                    + 0.35 * max(0.0, vp5_d * f.classified_ratio_5s)
                    + (0.15 if p_acc_d > 0.05 else 0.0),
                )

        # Family 4: Futures VWAP alignment + pullback ignition / slope (zero static drift when flat!)
        f4_raw = 0.0
        if self.use_vwap_context:
            vwap_side = sign * f.vwap_z
            slope_d = sign * f.vwap_slope_60s
            has_motion = (f1_raw > 0.0) or brk_dir or pb_decel
            if vwap_side >= 0.0 and has_motion:
                f4_raw += 0.20 + (0.12 if slope_d > 0.005 else 0.0)
            elif vwap_side < -0.35:
                # Counter-VWAP penalty slows unsupported fade buildup
                f4_raw -= min(0.45, abs(vwap_side) * 0.18)
            if pb_decel and v5_d > 0.05 and vwap_side >= 0.0:
                f4_raw += 0.55
            if not f.spot_consistent:
                f4_raw -= 0.25

        # Family 3: Resting book (STRICTLY bounded secondary modifier; cannot activate alone)
        f3_raw = 0.0
        if self.use_resting_book and not f.cross_gap:
            ofi_d = sign * f.ofi_z
            kobp_d = sign * f.kobp_fut
            if ofi_d > 0.35:
                f3_raw += min(0.24, 0.10 * ofi_d)
            elif ofi_d < -0.5:
                f3_raw -= min(0.15, 0.06 * abs(ofi_d))
            if kobp_d > 0.10:
                f3_raw += min(0.10, 0.22 * kobp_d)
            f3_raw = max(-0.18, min(0.30, f3_raw))

        # Hard guard: if BOTH price/structure ignition AND volume ignition are zero, resting book alone
        # cannot push evidence past noisy small cap (<= 0.15/s).
        if f1_raw <= 0.0 and f2_raw <= 0.0 and not (pb_decel and v5_d > 0.05):
            total_rate = max(0.0, min(0.15, f3_raw))
        else:
            total_rate = max(0.0, f1_raw + f2_raw + f4_raw + f3_raw)

        scaled = total_rate * min(1.5, max(0.4, dt_eff))
        contrib = {
            "f1_disp": round(f1_raw * dt_eff, 4),
            "f2_vol": round(f2_raw * dt_eff, 4),
            "f3_book": round(f3_raw * dt_eff, 4),
            "f4_ctx": round(f4_raw * dt_eff, 4),
        }
        return scaled, contrib

    def update(self, features: FlowFeaturesSnapshot, *, degraded: bool = False) -> EvidenceSnapshot:
        """Update bounded directional evidence scores causally and return snapshot."""
        ts = float(features.ts)
        dt = (ts - self._last_ts) if self._last_ts is not None else 0.85
        dt = max(0.05, min(300.0, dt))
        self._last_ts = ts

        tau = self.tau_0dte_sec if features.dte_bucket == "DTE_0" else self.tau_wall_sec
        decay = math.exp(-dt / max(1.0, tau))
        self.ce_evidence *= decay
        self.pe_evidence *= decay

        if degraded or features.cross_gap or features.fut_health_score < self.degraded_health_floor:
            return EvidenceSnapshot(
                ts=ts,
                ce_evidence=round(self.ce_evidence, 4),
                pe_evidence=round(self.pe_evidence, 4),
                net_evidence=round(self.ce_evidence - self.pe_evidence, 4),
                ce_increment=0.0,
                pe_increment=0.0,
                decayed_only=True,
            )

        dt_eff = max(0.25, min(2.0, dt))
        inc_ce, c_ce = self._side_increment(features, sign=1.0, dt_eff=dt_eff)
        inc_pe, c_pe = self._side_increment(features, sign=-1.0, dt_eff=dt_eff)

        # Asymmetric contradiction suppression: opposite strong surge dampens prior buildup faster
        if inc_ce > inc_pe + 0.15:
            self.pe_evidence = max(0.0, self.pe_evidence - self.contradict_decay_rate * inc_ce)
        elif inc_pe > inc_ce + 0.15:
            self.ce_evidence = max(0.0, self.ce_evidence - self.contradict_decay_rate * inc_pe)

        self.ce_evidence = min(self.max_evidence, max(0.0, self.ce_evidence + inc_ce))
        self.pe_evidence = min(self.max_evidence, max(0.0, self.pe_evidence + inc_pe))

        return EvidenceSnapshot(
            ts=ts,
            ce_evidence=round(self.ce_evidence, 4),
            pe_evidence=round(self.pe_evidence, 4),
            net_evidence=round(self.ce_evidence - self.pe_evidence, 4),
            ce_increment=round(inc_ce, 4),
            pe_increment=round(inc_pe, 4),
            family_contributions_ce=c_ce,
            family_contributions_pe=c_pe,
            decayed_only=False,
        )

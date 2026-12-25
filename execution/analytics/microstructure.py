#!/usr/bin/env python3
"""Pure shadow microstructure signal library (no I/O, no orders, no vetoes).

Step 3 foundations from master plan v9:
1. Cont-Kukanov-Stoikov multi-level Order Flow Imbalance (CKS OFI).
2. Volume-bucketed tick-rule VPIN proxy (returns None while warming up).
3. Order-book spoof / pull / iceberg reload features.
4. Fresh-money breadth coherence (fraction aligned × weight-aligned sign coherence).
"""
from __future__ import annotations

from collections import deque
from typing import Deque, Dict, List, Optional, Sequence, Tuple


Level = Tuple[float, int]  # (price, quantity)
DEFAULT_LEVEL_WEIGHTS: Tuple[float, ...] = (0.40, 0.25, 0.15, 0.12, 0.08)


def normalize_levels(raw: Optional[Sequence[Dict[str, object]]], max_levels: int = 5) -> List[Level]:
    """Converts dict depth rows ({price/px, quantity/qty}) into clean sorted (price, qty) tuples."""
    if not raw:
        return []
    out: List[Level] = []
    for row in raw[:max_levels]:
        if not isinstance(row, dict):
            continue
        px = float(row.get("price") or row.get("px") or 0.0)
        qty = int(row.get("quantity") or row.get("qty") or 0)
        if px > 0.0 and qty > 0:
            out.append((px, qty))
    return out


def compute_cks_ofi(
    prev_bids: Sequence[Level],
    prev_asks: Sequence[Level],
    cur_bids: Sequence[Level],
    cur_asks: Sequence[Level],
    *,
    levels: int = 5,
    weights: Sequence[float] = DEFAULT_LEVEL_WEIGHTS,
) -> Dict[str, float]:
    """
    Cont-Kukanov-Stoikov multi-level Order Flow Imbalance:
      Bid contribution e_b = I(P_b >= P_b') * q_b - I(P_b <= P_b') * q_b'
      Ask contribution e_a = I(P_a <= P_a') * q_a - I(P_a >= P_a') * q_a'
      OFI_l = e_b - e_a
    Returns raw weighted OFI and normalized imbalance in [-1, 1].
    """
    n = max(1, min(int(levels), len(weights)))
    w_sum = 0.0
    ofi_weighted = 0.0
    depth_norm = 0.0
    per_level: List[float] = []

    for i in range(n):
        w = float(weights[i])
        pb_prev, qb_prev = prev_bids[i] if i < len(prev_bids) else (0.0, 0)
        pb_cur, qb_cur = cur_bids[i] if i < len(cur_bids) else (0.0, 0)
        pa_prev, qa_prev = prev_asks[i] if i < len(prev_asks) else (0.0, 0)
        pa_cur, qa_cur = cur_asks[i] if i < len(cur_asks) else (0.0, 0)

        eb = (qb_cur if pb_cur >= pb_prev else 0) - (qb_prev if pb_cur <= pb_prev else 0)
        ea = (qa_cur if pa_cur <= pa_prev else 0) - (qa_prev if pa_cur >= pa_prev else 0)
        ofi_l = float(eb - ea)
        per_level.append(round(ofi_l, 2))
        ofi_weighted += w * ofi_l
        depth_norm += w * max(1.0, float(qb_cur + qb_prev + qa_cur + qa_prev) * 0.5)
        w_sum += w

    raw_ofi = ofi_weighted / max(1e-9, w_sum)
    norm_denom = depth_norm / max(1e-9, w_sum)
    ofi_norm = max(-1.0, min(1.0, raw_ofi / max(1.0, norm_denom)))
    return {
        "ofi_weighted": round(raw_ofi, 2),
        "ofi_norm": round(ofi_norm, 4),
        "level1_ofi": per_level[0] if per_level else 0.0,
    }


class VolumeBucketVPIN:
    """Volume-bucketed tick-rule VPIN estimator (returns None until `n_buckets` fill)."""

    def __init__(self, bucket_volume: float, n_buckets: int = 20) -> None:
        if bucket_volume <= 0:
            raise ValueError("bucket_volume must be positive")
        self.bucket_volume = float(bucket_volume)
        self.n_buckets = max(2, int(n_buckets))
        self._buckets: Deque[Tuple[float, float]] = deque(maxlen=self.n_buckets)
        self._cur_buy = 0.0
        self._cur_sell = 0.0
        self._cur_vol = 0.0
        self._last_px: Optional[float] = None
        self._last_sign = 1  # tick-rule memory

    def update(self, price: float, volume_delta: float, *, aggressor: Optional[int] = None) -> Optional[float]:
        """Feeds one trade print; returns VPIN in [0, 1] once warm, else None."""
        px = float(price or 0.0)
        vol = max(0.0, float(volume_delta or 0.0))
        if px <= 0.0 or vol <= 0.0:
            return self.value()

        if aggressor in (1, -1):
            sign = int(aggressor)
        elif self._last_px is None or px == self._last_px:
            sign = self._last_sign
        else:
            sign = 1 if px > self._last_px else -1
        self._last_px = px
        self._last_sign = sign

        rem = vol
        while rem > 0.0:
            room = self.bucket_volume - self._cur_vol
            take = min(rem, room)
            if sign > 0:
                self._cur_buy += take
            else:
                self._cur_sell += take
            self._cur_vol += take
            rem -= take
            if self._cur_vol >= self.bucket_volume - 1e-9:
                self._buckets.append((self._cur_buy, self._cur_sell))
                self._cur_buy = 0.0
                self._cur_sell = 0.0
                self._cur_vol = 0.0
        return self.value()

    def value(self) -> Optional[float]:
        if len(self._buckets) < self.n_buckets:
            return None
        num = sum(abs(b - s) for b, s in self._buckets)
        denom = self.n_buckets * self.bucket_volume
        return round(max(0.0, min(1.0, num / max(1e-9, denom))), 4)


def compute_book_features(
    bids: Sequence[Level],
    asks: Sequence[Level],
    prev_bids: Optional[Sequence[Level]] = None,
    prev_asks: Optional[Sequence[Level]] = None,
    traded_qty: float = 0.0,
) -> Dict[str, Optional[float]]:
    """
    Computes shadow spoof / iceberg reload diagnostics from 5-20 level book snapshots:
    - concentration_bid/ask: top-level share of total displayed depth (high + fast vanish = spoof risk)
    - pulled_bid/ask_ratio: fraction of top-level displayed qty removed without matching traded_qty
    - iceberg_reload_score: traded_qty exceeding prior top qty while top price held
    """
    bid_tot = sum(q for _, q in bids)
    ask_tot = sum(q for _, q in asks)
    conc_bid = round(bids[0][1] / max(1, bid_tot), 4) if bids and bid_tot > 0 else None
    conc_ask = round(asks[0][1] / max(1, ask_tot), 4) if asks and ask_tot > 0 else None

    pulled_bid_ratio: Optional[float] = None
    pulled_ask_ratio: Optional[float] = None
    iceberg_score: Optional[float] = None

    if prev_bids and bids and bids[0][0] <= prev_bids[0][0]:
        dropped = max(0.0, float(prev_bids[0][1] - (bids[0][1] if bids[0][0] == prev_bids[0][0] else 0)))
        pulled = max(0.0, dropped - max(0.0, float(traded_qty)))
        pulled_bid_ratio = round(min(1.0, pulled / max(1.0, float(prev_bids[0][1]))), 4)
        if bids[0][0] == prev_bids[0][0] and traded_qty > prev_bids[0][1]:
            iceberg_score = round(min(5.0, float(traded_qty) / max(1.0, float(prev_bids[0][1]))), 2)

    if prev_asks and asks and asks[0][0] >= prev_asks[0][0]:
        dropped_a = max(0.0, float(prev_asks[0][1] - (asks[0][1] if asks[0][0] == prev_asks[0][0] else 0)))
        pulled_a = max(0.0, dropped_a - max(0.0, float(traded_qty)))
        pulled_ask_ratio = round(min(1.0, pulled_a / max(1.0, float(prev_asks[0][1]))), 4)
        if iceberg_score is None and asks[0][0] == prev_asks[0][0] and traded_qty > prev_asks[0][1]:
            iceberg_score = round(min(5.0, float(traded_qty) / max(1.0, float(prev_asks[0][1]))), 2)

    return {
        "concentration_bid": conc_bid,
        "concentration_ask": conc_ask,
        "pulled_bid_ratio": pulled_bid_ratio,
        "pulled_ask_ratio": pulled_ask_ratio,
        "iceberg_reload_score": iceberg_score,
    }


def compute_breadth_coherence(
    changes_pct: Sequence[float],
    weights: Optional[Sequence[float]] = None,
) -> Dict[str, float]:
    """
    Separates broad institutional flow from narrow 1-stock index squeezes:
    - count_coherence in [-1, 1]: (advancers - decliners) / n
    - weight_coherence in [-1, 1]: weighted sign sum / total weight
    - divergence: |weight_coherence - count_coherence| (high = narrow squeeze!)
    """
    if not changes_pct:
        return {"count_coherence": 0.0, "weight_coherence": 0.0, "divergence": 0.0, "narrow_squeeze_flag": 0.0}
    n = len(changes_pct)
    ws = list(weights) if (weights and len(weights) == n) else [1.0] * n
    adv = sum(1 for c in changes_pct if c > 0.0)
    dec = sum(1 for c in changes_pct if c < 0.0)
    cnt_coh = (adv - dec) / float(n)
    w_tot = sum(max(0.0, float(w)) for w in ws)
    w_signed = sum(max(0.0, float(w)) * (1.0 if c > 0 else (-1.0 if c < 0 else 0.0)) for c, w in zip(changes_pct, ws))
    w_coh = (w_signed / w_tot) if w_tot > 0 else cnt_coh
    div = abs(w_coh - cnt_coh)
    return {
        "count_coherence": round(cnt_coh, 4),
        "weight_coherence": round(w_coh, 4),
        "divergence": round(div, 4),
        "narrow_squeeze_flag": 1.0 if div >= 0.45 else 0.0,
    }

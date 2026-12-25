#!/usr/bin/env python3
"""Tests for Step 3 Commit G: CKS OFI, VolumeBucketVPIN, spoof/iceberg features, breadth coherence, DhanDepthStream."""
from __future__ import annotations

import struct

import pytest

from execution.analytics.microstructure import (
    VolumeBucketVPIN,
    compute_breadth_coherence,
    compute_book_features,
    compute_cks_ofi,
)
from execution.data.dhan_depth_stream import DhanDepthStream


def _make_depth_pkt(resp_code: int, sec_id: int, levels) -> bytes:
    # Dhan 20-depth packet: 12-byte header (<h B B i i) + 20 * 16-byte level (<d I I)
    body = bytearray()
    for i in range(20):
        px, qty, orders = levels[i] if i < len(levels) else (0.0, 0, 0)
        body.extend(struct.pack("<dII", float(px), int(qty), int(orders)))
    msg_len = 12 + len(body)
    hdr = struct.pack("<hBBii", msg_len, resp_code, 1, sec_id, 0)
    return bytes(hdr + body)


def test_cks_ofi_sign_and_normalization() -> None:
    prev_b = [(100.0, 500), (99.9, 400)]
    prev_a = [(100.1, 500), (100.2, 400)]
    # Buyers step up price and add size while sellers retreat -> strongly positive OFI
    cur_b = [(100.05, 700), (100.0, 500)]
    cur_a = [(100.15, 200), (100.25, 300)]
    res = compute_cks_ofi(prev_b, prev_a, cur_b, cur_a, levels=2)
    assert res["ofi_weighted"] > 0
    assert 0.5 < res["ofi_norm"] <= 1.0


def test_volume_bucket_vpin_warmup_and_imbalance() -> None:
    vpin = VolumeBucketVPIN(bucket_volume=100.0, n_buckets=4)
    # Warming up -> None
    assert vpin.update(100.0, 50.0, aggressor=1) is None
    assert vpin.update(101.0, 150.0) is None  # 2 buckets filled
    assert vpin.update(102.0, 100.0) is None  # 3 buckets filled
    val = vpin.update(103.0, 100.0)  # 4th bucket filled, all buys
    assert val == pytest.approx(1.0, abs=1e-6)


def test_book_spoof_iceberg_and_breadth_coherence() -> None:
    prev_b = [(100.0, 1000), (99.9, 100)]
    cur_b = [(100.0, 100), (99.9, 100)]
    feats = compute_book_features(cur_b, [(100.1, 500)], prev_bids=prev_b, traded_qty=50.0)
    assert feats["pulled_bid_ratio"] == pytest.approx(0.85, abs=1e-3)

    ice = compute_book_features([(100.0, 1000)], [(100.1, 500)], prev_bids=[(100.0, 500)], traded_qty=1200.0)
    assert ice["iceberg_reload_score"] == pytest.approx(2.4, abs=1e-2)

    # 1 heavyweight green (+50% weight) while 7 other stocks red -> narrow squeeze flagged!
    coh = compute_breadth_coherence([+1.0, -0.5, -0.5, -0.5, -0.5, -0.5, -0.5, -0.5], weights=[50, 7, 7, 7, 7, 7, 7, 8])
    assert coh["narrow_squeeze_flag"] == 1.0
    assert coh["count_coherence"] < 0


def test_dhan_depth_stream_default_off_and_ring_buffer_stale_flag() -> None:
    st = DhanDepthStream(enabled=False, stale_after_s=2.0)
    assert st.start() is False  # refuses to open socket while disabled!
    st.register_instrument("NIFTY", "NSE_FNO", "53219")

    bid_pkt1 = _make_depth_pkt(41, 53219, [(25400.0, 150, 3)])
    ask_pkt1 = _make_depth_pkt(51, 53219, [(25401.0, 150, 3)])
    assert st.ingest_packet(bid_pkt1, recv_ts=1000.0, label_override="NIFTY") is None
    f1 = st.ingest_packet(ask_pkt1, recv_ts=1000.0, label_override="NIFTY")
    assert f1 is not None and f1["label"] == "NIFTY"

    bid_pkt2 = _make_depth_pkt(41, 53219, [(25400.5, 300, 5)])
    ask_pkt2 = _make_depth_pkt(51, 53219, [(25401.5, 100, 2)])
    st.ingest_packet(bid_pkt2, recv_ts=1001.0, label_override="NIFTY")
    f2 = st.ingest_packet(ask_pkt2, recv_ts=1001.0, label_override="NIFTY")
    assert f2 is not None and f2["ofi"]["ofi_weighted"] > 0

    fresh = st.get_latest("NIFTY", now_ts=1002.0)
    assert fresh["status"] == "OK" and fresh["stale"] is False
    stale = st.get_latest("NIFTY", now_ts=1010.0)
    assert stale["status"] == "STALE" and stale["stale"] is True

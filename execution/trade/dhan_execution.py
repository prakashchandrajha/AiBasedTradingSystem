#!/usr/bin/env python3
"""Live DhanHQ v2 Real-Money Execution Broker (Trading API + SEBI SL-L + Reconciler)."""
from __future__ import annotations

from collections import deque
import os
import re
import threading
import time
import uuid
from typing import Any, Deque, Dict, List, Optional, Tuple

from execution.core.trading_policy import TradingPolicy, get_trading_policy
from execution.data.dhan_feed import DhanFeed
from execution.data.live_kite_feed import LiveKiteFeed
from execution.trade.broker_execution import (
    BaseExecutionBroker,
    ComplianceGuard,
    LiveKiteExecutionBroker,
    _simulate_depth_walk_px,
    emit_live_order_rejected_alert,
    resolve_trade_mark_from_quotes,
    round_nse_tick,
    trade_action_lock,
)
from execution.trade.paper_ledger import AIPaperLedger


_DHAN_SUCCESS_STATUSES = {"TRADED", "FILLED", "COMPLETE"}
_DHAN_TERMINAL_FAIL_STATUSES = {"REJECTED", "CANCELLED", "EXPIRED"}
_DHAN_ACTIVE_STATUSES = {"PENDING", "TRANSIT", "PART_TRADED"}
_DHAN_MAX_ORDER_MODS = 25
_DHAN_ROTATE_MOD_AT = 20  # Keep 5 modifications in reserve before Dhan's 25-mod cap
_REF_30S_WINDOW_S = 30.0
_SL_L_LPP_SYNC_COOLDOWN_S = 25.0
_MOD_LIMIT_ERR_PAT = re.compile(r"(modif.*limit|max.*modif|25\s*modif|exceeded.*modif|modification.*count)", re.I)
_MONTH_ABBR = ("", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _dhan_const(client: Any, attr: str, default: str) -> str:
    val = getattr(client, attr, None) if client is not None else None
    return str(val) if val else default


def _extract_data_dict(resp: Any) -> Dict[str, Any]:
    if not isinstance(resp, dict):
        return {}
    data = resp.get("data")
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return resp


def _is_dhan_ok(resp: Any, *, require_explicit_status: bool = False) -> bool:
    if not isinstance(resp, dict):
        return False
    status = str(resp.get("status") or "").strip().lower()
    allowed = ("success", "ok") if require_explicit_status else ("success", "ok", "")
    if status not in allowed:
        return False
    data = _extract_data_dict(resp)
    remarks = resp.get("remarks") if isinstance(resp.get("remarks"), dict) else {}
    return "errorCode" not in data and "error_code" not in data and "error_code" not in remarks and "errorCode" not in remarks


def _format_meta_as_kite_symbol(meta: Dict[str, Any]) -> str:
    """Formats Dhan scrip metadata back to canonical NSE F&O symbol."""
    underlying = str(meta.get("underlying") or "").upper()
    opt_type = str(meta.get("option_type") or "").upper()
    exp = str(meta.get("expiry") or "")
    strike = meta.get("strike")
    exp_flag = str(meta.get("expiry_flag") or "").upper()
    if underlying and exp and opt_type in ("CE", "PE") and strike is not None:
        parts = exp.split("-")
        if len(parts) == 3:
            yy = parts[0][-2:]
            mm = int(parts[1])
            dd = int(parts[2])
            strike_str = str(int(strike)) if float(strike).is_integer() else f"{float(strike):g}"
            if 1 <= mm <= 12:
                mon = _MONTH_ABBR[mm]
                is_weekly = (exp_flag == "W") or (not exp_flag and underlying == "NIFTY" and dd <= 24)
                if is_weekly:
                    m_code = str(mm) if mm <= 9 else {10: "O", 11: "N", 12: "D"}[mm]
                    return f"{underlying}{yy}{m_code}{dd:02d}{strike_str}{opt_type}"
                return f"{underlying}{yy}{mon}{strike_str}{opt_type}"
    return str(meta.get("trading_symbol") or underlying).upper()


class LiveDhanExecutionBroker(BaseExecutionBroker):
    """
    Live Real-Money Execution Broker via DhanHQ v2 API (`dhanhq`).

    Invariants (shared PAPER/LIVE parity):
    - Fail-closed pre-flight check that `activeSegment` includes Derivatives (`D`).
    - Places LPP-clamped Marketable Limit orders (never naked entry MARKET orders).
    - Immediately places a resting SEBI-compliant `SL-L` catastrophe stop on single-leg entries,
      tracks 30s rolling LPP bounds & Dhan's 25-modification cap (rotating cleanly at 20 mods),
      and checks/cancels it before exit to prevent double-sell shorting.
    - Uses `correlationId` lookup + cancel-race inspection on ambiguous timeouts.
    - Implements `get_open_positions()` so `reconciler.py` compares SQLite against live Dhan `/v2/positions`.
    """

    is_paper_broker: bool = False
    supports_exchange_sl_l: bool = True

    def __init__(
        self,
        ledger: Optional[AIPaperLedger] = None,
        feed: Optional[LiveKiteFeed] = None,
        dhan_feed: Optional[DhanFeed] = None,
        policy: Optional[TradingPolicy] = None,
        compliance: Optional[ComplianceGuard] = None,
        dhan_client: Optional[Any] = None,
        poll_attempts: int = 12,
        poll_interval_seconds: float = 0.15,
    ) -> None:
        self.ledger = ledger or AIPaperLedger()
        self.feed = feed or LiveKiteFeed()
        self.dhan_feed = dhan_feed or DhanFeed()
        self.policy = policy or get_trading_policy()
        self.compliance = compliance or ComplianceGuard(
            max_ops_per_sec=float(getattr(self.policy, "max_ops_per_sec", 8.0))
        )
        self._explicit_dhan = dhan_client
        self._cached_creds: Optional[Tuple[str, str]] = None
        self._cached_client: Optional[Any] = None
        self.poll_attempts = max(1, int(poll_attempts))
        self.poll_interval_seconds = max(0.0, float(poll_interval_seconds))
        self._state_lock = threading.RLock()
        self._ref_30s_samples: Dict[str, Deque[Tuple[float, float]]] = {}
        self._sl_mod_counts: Dict[str, int] = {}
        self._sl_order_meta: Dict[str, Dict[str, float]] = {}
        self._last_cancel_sl_status: str = ""
        self._last_partial_exit_info: Optional[Dict[str, Any]] = None
        self._missing_sl_last_try: Dict[int, float] = {}

    def record_ref_price(self, contract: str, price: float, now_ts: Optional[float] = None) -> None:
        """Records an observed option trade/mark into the 30-second rolling LPP reference window."""
        sym = str(contract or "").upper().strip()
        px = float(price or 0.0)
        if not sym or px <= 0.0:
            return
        ts = float(time.monotonic() if now_ts is None else now_ts)
        with self._state_lock:
            buf = self._ref_30s_samples.setdefault(sym, deque(maxlen=64))
            buf.append((ts, px))
            cutoff = ts - _REF_30S_WINDOW_S
            while len(buf) > 1 and buf[0][0] < cutoff:
                buf.popleft()

    def estimate_ref_30s(self, contract: str, fallback: float = 0.0, now_ts: Optional[float] = None) -> float:
        """Estimates NSE 30-second simple-average LPP reference price for `contract`."""
        sym = str(contract or "").upper().strip()
        ts = float(time.monotonic() if now_ts is None else now_ts)
        cutoff = ts - _REF_30S_WINDOW_S
        with self._state_lock:
            buf = self._ref_30s_samples.get(sym)
            if buf:
                recent = [p for t, p in buf if t >= cutoff]
                if recent:
                    return round(sum(recent) / len(recent), 2)
                return round(float(buf[-1][1]), 2)
        fb = float(fallback or 0.0)
        return round(fb, 2) if fb > 0.0 else 0.0

    def get_mode(self) -> str:
        return "LIVE"

    def _get_dhan(self) -> Any:
        if self._explicit_dhan is not None:
            return self._explicit_dhan

        prof = self.dhan_feed.fetch_profile(cache_ttl_s=15.0)
        if not prof:
            raise RuntimeError("DHAN_SESSION_INVALID: /v2/profile unavailable or token rejected")
        if not bool(prof.get("fno_active")):
            raise RuntimeError(
                f"DHAN_FNO_SEGMENT_INACTIVE: activeSegment={prof.get('active_segment_raw')!r} lacks Derivatives (D)"
            )

        sessions = self.dhan_feed._iter_sessions()
        if not sessions:
            raise RuntimeError("DHAN_SESSION_MISSING: no client_id/access_token available")
        cid = str(sessions[0]["client_id"])
        tok = str(sessions[0]["access_token"])
        if self._cached_client is not None and self._cached_creds == (cid, tok):
            return self._cached_client

        from dhanhq import DhanContext, dhanhq  # type: ignore

        ctx = DhanContext(cid, tok)
        client = dhanhq(ctx)
        self._cached_creds = (cid, tok)
        self._cached_client = client
        return client

    def _resolve_product(self, dhan: Any) -> str:
        pref = str(getattr(self.policy, "exchange_product", "NRML") or "NRML").upper()
        if pref == "NRML":
            return _dhan_const(dhan, "MARGIN", "MARGIN")
        return _dhan_const(dhan, "INTRA", "INTRA")

    @staticmethod
    def _extract_order_id(resp: Any) -> str:
        data = _extract_data_dict(resp)
        oid = data.get("orderId") or data.get("order_id") or ""
        return str(oid).strip()

    @staticmethod
    def _extract_order_status(info: Any) -> str:
        data = _extract_data_dict(info)
        return str(data.get("orderStatus") or data.get("status") or "UNKNOWN").upper().strip()

    @staticmethod
    def _extract_fill_price(info: Any, fallback: float) -> float:
        data = _extract_data_dict(info)
        for key in ("averageTradedPrice", "tradedPrice", "average_price", "price"):
            try:
                px = float(data.get(key) or 0.0)
                if px > 0.0:
                    return round(px, 2)
            except (TypeError, ValueError):
                continue
        return round(float(fallback), 2)

    @staticmethod
    def _extract_filled_qty(info: Any, default_qty: int) -> int:
        data = _extract_data_dict(info)
        for key in ("filledQty", "tradedQty", "filled_quantity"):
            if key in data and data.get(key) is not None:
                try:
                    return max(0, int(data.get(key) or 0))
                except (TypeError, ValueError):
                    pass
        st = str(data.get("orderStatus") or data.get("status") or "").upper()
        if st in _DHAN_SUCCESS_STATUSES:
            try:
                q = int(data.get("quantity") or default_qty)
                return max(0, q)
            except (TypeError, ValueError):
                return default_qty
        return 0

    def _query_order(self, dhan: Any, order_id: str, corr_tag: str) -> Dict[str, Any]:
        if order_id and hasattr(dhan, "get_order_by_id"):
            try:
                resp = dhan.get_order_by_id(order_id)
                data = _extract_data_dict(resp)
                if data:
                    return data
            except Exception:
                pass
        if corr_tag and hasattr(dhan, "get_order_by_correlationID"):
            try:
                resp = dhan.get_order_by_correlationID(corr_tag)
                data = _extract_data_dict(resp)
                if data:
                    return data
            except Exception:
                pass
        return {}

    def _poll_order(
        self, dhan: Any, order_id: str, corr_tag: str, expected_qty: int
    ) -> Tuple[str, Dict[str, Any]]:
        latest: Dict[str, Any] = {}
        status = "UNKNOWN"
        for idx in range(self.poll_attempts):
            latest = self._query_order(dhan, order_id, corr_tag)
            status = self._extract_order_status(latest)
            if status in _DHAN_SUCCESS_STATUSES or status in _DHAN_TERMINAL_FAIL_STATUSES:
                return status, latest
            if idx + 1 < self.poll_attempts and self.poll_interval_seconds > 0:
                time.sleep(self.poll_interval_seconds)
        return status, latest

    def _cancel_and_recheck(
        self, dhan: Any, order_id: str, corr_tag: str, expected_qty: int
    ) -> Tuple[str, Dict[str, Any]]:
        if order_id and hasattr(dhan, "cancel_order"):
            try:
                self.compliance.acquire()
                dhan.cancel_order(order_id)
            except Exception:
                pass
        info = self._query_order(dhan, order_id, corr_tag)
        st = self._extract_order_status(info)
        if st in _DHAN_ACTIVE_STATUSES:
            if self.poll_interval_seconds > 0:
                time.sleep(min(0.1, self.poll_interval_seconds))
            recheck = self._query_order(dhan, order_id, corr_tag)
            if recheck:
                info = recheck
                st = self._extract_order_status(info)
        return st, info

    def _clamp_dhan_exit_qty(
        self, dhan: Any, sec_id: str, desired_qty: int, expected_side: str = "LONG"
    ) -> int:
        if not hasattr(dhan, "get_positions"):
            return desired_qty
        try:
            resp = dhan.get_positions()
            rows = resp.get("data") if isinstance(resp, dict) else resp
            if not isinstance(rows, list):
                return desired_qty
            total_nq = 0
            matched = False
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if str(row.get("securityId") or "").strip() == str(sec_id):
                    matched = True
                    total_nq += int(row.get("netQty") or 0)
            if not matched:
                # Explicit position list returned, symbol not held (netQty == 0)
                return 0
            if expected_side == "LONG":
                return max(0, min(desired_qty, total_nq)) if total_nq > 0 else 0
            return max(0, min(desired_qty, abs(total_nq))) if total_nq < 0 else 0
        except Exception:
            return desired_qty

    def _book_walked_limit_px(
        self,
        tradingsymbol: str,
        trans_type: str,
        quantity: int,
        ref_price: float,
        slippage_pct: float,
    ) -> float:
        """Uses live order-book depth to bound marketable limit prices instead of paying blind slippage."""
        ref = float(ref_price or 0.0)
        is_buy = str(trans_type or "").upper() == "BUY"
        cap_px = (
            round_nse_tick(ref * (1.0 + slippage_pct))
            if is_buy
            else round_nse_tick(max(0.05, ref * (1.0 - slippage_pct)))
        )
        if not hasattr(self.feed, "fetch_contract_quotes") or quantity <= 0:
            return cap_px
        try:
            qmap = self.feed.fetch_contract_quotes([tradingsymbol]) or {}
            qrow = qmap.get(tradingsymbol)
        except Exception:
            qrow = None
        if not isinstance(qrow, dict):
            return cap_px
        depth = qrow.get("depth") if isinstance(qrow.get("depth"), dict) else {}
        levels = list(depth.get("sell" if is_buy else "buy") or [])
        if not levels:
            levels = list(qrow.get("asks" if is_buy else "bids") or [])
        valid: List[Tuple[float, int]] = []
        for lv in levels:
            if isinstance(lv, dict):
                px_l = float(lv.get("price") or lv.get("px") or 0.0)
                q_l = int(lv.get("quantity") or lv.get("qty") or 0)
            elif isinstance(lv, (list, tuple)) and len(lv) >= 2:
                px_l = float(lv[0] or 0.0)
                q_l = int(lv[1] or 0)
            else:
                continue
            if px_l > 0 and q_l > 0:
                valid.append((px_l, q_l))
        if not valid:
            return cap_px
        # Walk up to the worst level needed for full fill quantity (plus 2 ticks buffer), capped by slippage_pct.
        rem = int(quantity)
        worst_px = valid[0][0]
        for px, qty_lvl in valid:
            worst_px = px
            rem -= qty_lvl
            if rem <= 0:
                break
        walk_vwap = _simulate_depth_walk_px(qrow, trans_type, quantity, ref)
        if is_buy:
            target = max(ref, walk_vwap, worst_px) + 0.10
            return round_nse_tick(min(cap_px, max(ref, target)))
        target = min(ref, walk_vwap, worst_px) - 0.10
        return round_nse_tick(max(cap_px, min(ref, max(0.05, target))))

    def _place_protected_limit(
        self,
        dhan: Any,
        tradingsymbol: str,
        trans_type: str,
        quantity: int,
        ref_price: float = 0.0,
        slippage_pct: float = 0.02,
        allow_market_exit_recovery: bool = True,
        validity: str = "DAY",
    ) -> Tuple[str, float, int]:
        """Places LPP-clamped marketable Limit order (book-walked when depth exists; MARKET exit recovery on 17070)."""
        sec_id, exch_seg = self.dhan_feed.resolve_contract(tradingsymbol)
        product = self._resolve_product(dhan)
        txn = _dhan_const(dhan, trans_type.upper(), trans_type.upper())
        seg = _dhan_const(dhan, exch_seg, exch_seg)
        val = _dhan_const(dhan, validity.upper(), validity.upper())

        has_limit = float(ref_price or 0.0) > 0.0
        if has_limit:
            raw_lim = self._book_walked_limit_px(
                tradingsymbol=tradingsymbol,
                trans_type=trans_type,
                quantity=int(quantity),
                ref_price=float(ref_price),
                slippage_pct=float(slippage_pct),
            )
            limit_px = self.compliance.clamp_limit_price(raw_lim, ref_price, trans_type)
            otype = _dhan_const(dhan, "LIMIT", "LIMIT")
        else:
            limit_px = 0.0
            otype = _dhan_const(dhan, "MARKET", "MARKET")

        corr_tag = f"AI{uuid.uuid4().hex[:14].upper()}"
        self.compliance.acquire()
        resp = dhan.place_order(
            security_id=sec_id,
            exchange_segment=seg,
            transaction_type=txn,
            quantity=int(quantity),
            order_type=otype,
            product_type=product,
            price=float(limit_px),
            trigger_price=0.0,
            validity=val,
            tag=corr_tag,
        )

        # Retry SELL exit as MARKET if broker rejected LPP band (Error 17070 / 2231)
        if not _is_dhan_ok(resp):
            err_msg = str(_extract_data_dict(resp).get("errorMessage") or resp)
            if (
                has_limit
                and trans_type.upper() == "SELL"
                and allow_market_exit_recovery
                and self.compliance.is_lpp_rejection(err_msg)
            ):
                self.compliance.lpp_recoveries += 1
                corr_tag = f"AI{uuid.uuid4().hex[:14].upper()}"
                self.compliance.acquire()
                resp = dhan.place_order(
                    security_id=sec_id,
                    exchange_segment=seg,
                    transaction_type=txn,
                    quantity=int(quantity),
                    order_type=_dhan_const(dhan, "MARKET", "MARKET"),
                    product_type=product,
                    price=0.0,
                    trigger_price=0.0,
                    validity="DAY",
                    tag=corr_tag,
                )
            if not _is_dhan_ok(resp):
                # Recover via correlationId before declaring rejection in case of ambiguous gateway ack
                info = self._query_order(dhan, "", corr_tag)
                st = self._extract_order_status(info)
                if st in _DHAN_SUCCESS_STATUSES:
                    oid = self._extract_order_id(info) or corr_tag
                    return (
                        oid,
                        self._extract_fill_price(info, ref_price),
                        self._extract_filled_qty(info, int(quantity)) or int(quantity),
                    )
                if st in _DHAN_ACTIVE_STATUSES:
                    oid = self._extract_order_id(info)
                    final_st, final_info = self._cancel_and_recheck(dhan, oid, corr_tag, int(quantity))
                    final_filled = self._extract_filled_qty(final_info, int(quantity))
                    if final_st in _DHAN_SUCCESS_STATUSES or final_filled > 0:
                        return (
                            oid or self._extract_order_id(final_info) or corr_tag,
                            self._extract_fill_price(final_info, ref_price),
                            final_filled or int(quantity),
                        )
                raise RuntimeError(f"Dhan order rejected for {tradingsymbol}: {resp}")

        order_id = self._extract_order_id(resp)
        st, info = self._poll_order(dhan, order_id, corr_tag, int(quantity))
        resolved_oid = order_id or self._extract_order_id(info) or corr_tag
        filled_qty = self._extract_filled_qty(info, int(quantity))

        if st in _DHAN_SUCCESS_STATUSES and filled_qty > 0:
            return resolved_oid, self._extract_fill_price(info, ref_price), filled_qty

        if st in _DHAN_TERMINAL_FAIL_STATUSES:
            if filled_qty > 0:
                return resolved_oid, self._extract_fill_price(info, ref_price), filled_qty
            reason = _extract_data_dict(info).get("omsErrorDescription") or st
            raise RuntimeError(f"Dhan order {resolved_oid} {st}: {reason}")

        # Still pending/unknown after poll window: cancel safely and verify cancel didn't race a fill
        final_st, final_info = self._cancel_and_recheck(dhan, order_id, corr_tag, int(quantity))
        final_filled = self._extract_filled_qty(final_info, int(quantity))
        if final_st in _DHAN_SUCCESS_STATUSES or final_filled > 0:
            return resolved_oid, self._extract_fill_price(final_info, ref_price), final_filled or int(quantity)
        raise RuntimeError(f"Dhan order {resolved_oid} timed out unfilled (status={final_st})")

    def _sll_limit_price(
        self,
        trigger_price: float,
        cushion_mult: float = 0.90,
        ref_30s: float = 0.0,
    ) -> Tuple[float, float]:
        """Computes LPP-clamped SL-L (trigger, limit) pair kept inside 30s NSE LPP band when known."""
        trig = round_nse_tick(float(trigger_price))
        raw_lim = round_nse_tick(max(0.05, trig * cushion_mult))
        lim = self.compliance.clamp_limit_price(raw_lim, trig, "SELL")
        ref_px = float(ref_30s or 0.0)
        if ref_px > 0.0:
            lpp_low, _ = self.compliance.nse_option_lpp_band(ref_px)
            safe_floor = round_nse_tick(lpp_low + 0.25)
            if trig > safe_floor:
                lim = max(lim, safe_floor)
            elif trig > lpp_low:
                lim = max(lim, round_nse_tick(lpp_low))
        if trig > 0.05 and lim >= trig:
            lim = round_nse_tick(trig - 0.05)
        return trig, max(0.05, lim)

    def _clear_sl_tracking(self, sl_order_id: Optional[str]) -> None:
        if not sl_order_id:
            return
        oid = str(sl_order_id)
        with self._state_lock:
            self._sl_mod_counts.pop(oid, None)
            self._sl_order_meta.pop(oid, None)

    def _place_catastrophe_sl_l(
        self,
        dhan: Any,
        tradingsymbol: str,
        quantity: int,
        trigger_price: float,
        *,
        ref_30s: float = 0.0,
    ) -> Optional[str]:
        """Places a SEBI-compliant LPP-clamped resting SELL SL-L order with one LPP-band retry."""
        if quantity <= 0 or trigger_price <= 0:
            return None
        last_err: Any = None
        ref_px = float(ref_30s or 0.0) or self.estimate_ref_30s(tradingsymbol)
        try:
            sec_id, exch_seg = self.dhan_feed.resolve_contract(tradingsymbol)
            for idx, cushion in enumerate((0.90, 0.95)):
                trig, lim = self._sll_limit_price(trigger_price, cushion_mult=cushion, ref_30s=ref_px)
                sl_tag = f"SL{uuid.uuid4().hex[:14].upper()}"
                self.compliance.acquire()
                resp = dhan.place_order(
                    security_id=sec_id,
                    exchange_segment=_dhan_const(dhan, exch_seg, exch_seg),
                    transaction_type=_dhan_const(dhan, "SELL", "SELL"),
                    quantity=int(quantity),
                    order_type=_dhan_const(dhan, "SL", "SL"),
                    product_type=self._resolve_product(dhan),
                    price=float(lim),
                    trigger_price=float(trig),
                    validity=_dhan_const(dhan, "DAY", "DAY"),
                    tag=sl_tag,
                )
                if _is_dhan_ok(resp):
                    oid = self._extract_order_id(resp) or None
                    if not oid:
                        q_info = self._query_order(dhan, "", sl_tag)
                        oid = self._extract_order_id(q_info) or None
                    if oid:
                        now_m = float(time.monotonic())
                        with self._state_lock:
                            self._sl_mod_counts[str(oid)] = 0
                            self._sl_order_meta[str(oid)] = {
                                "trigger": float(trig),
                                "limit": float(lim),
                                "last_lpp_sync_ts": now_m,
                            }
                        if ref_px > 0.0:
                            lpp_low, _ = self.compliance.nse_option_lpp_band(ref_px)
                            if trig <= lpp_low:
                                try:
                                    from execution.cockpit.trader_cockpit import append_alert

                                    append_alert(
                                        "WARN",
                                        "LIVE_SL_L_LPP_BOUND",
                                        f"SL-L trigger ₹{trig:.2f} for {tradingsymbol} sits at/below 30s LPP_low ₹{lpp_low:.2f} (Ref_30s=₹{ref_px:.2f})",
                                        {"contract": tradingsymbol, "order_id": oid, "trigger": trig, "lpp_low": lpp_low, "ref_30s": ref_px},
                                    )
                                except Exception:
                                    pass
                        return oid
                    last_err = f"SL_L_MISSING_ORDER_ID:{resp}"
                else:
                    last_err = _extract_data_dict(resp).get("errorMessage") or resp
                if idx == 0 and not self.compliance.is_lpp_rejection(last_err):
                    break
        except Exception as exc:
            last_err = str(exc)
        try:
            from execution.cockpit.trader_cockpit import append_alert

            append_alert(
                "ERROR",
                "LIVE_SL_L_UNPROTECTED",
                f"Failed to place resting SL-L for {tradingsymbol} qty={quantity} trig=₹{trigger_price:.2f}: {last_err}",
                {"contract": tradingsymbol, "quantity": quantity, "trigger_price": trigger_price},
            )
        except Exception:
            pass
        return None

    def _rotate_catastrophe_sl_l(
        self,
        dhan: Any,
        sl_order_id: str,
        contract: str,
        quantity: int,
        new_trigger_price: float,
        *,
        ref_30s: float = 0.0,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Safely cancels an old resting SL-L near Dhan's 25-mod cap and places a fresh one."""
        already_traded, filled_oid, fill_px = self._cancel_sl_before_exit(dhan, sl_order_id, new_trigger_price)
        if already_traded:
            self._clear_sl_tracking(sl_order_id)
            return "ALREADY_TRADED", {"orderId": filled_oid or str(sl_order_id), "filledPrice": fill_px}
        if self._last_cancel_sl_status in _DHAN_ACTIVE_STATUSES:
            try:
                from execution.cockpit.trader_cockpit import append_alert

                append_alert(
                    "WARN",
                    "SL_L_ROTATE_CANCEL_PENDING",
                    f"Aborted SL-L rotation for {contract}: prior order {sl_order_id} still {self._last_cancel_sl_status}",
                    {"contract": contract, "order_id": sl_order_id, "order_status": self._last_cancel_sl_status},
                )
            except Exception:
                pass
            return "FAILED", {
                "error": "SL_L_CANCEL_NOT_CONFIRMED",
                "replaced_order_id": str(sl_order_id),
                "order_status": self._last_cancel_sl_status,
            }
        self._clear_sl_tracking(sl_order_id)
        new_oid = self._place_catastrophe_sl_l(
            dhan, contract, quantity, new_trigger_price, ref_30s=ref_30s
        )
        if new_oid:
            try:
                from execution.cockpit.trader_cockpit import append_alert

                append_alert(
                    "INFO",
                    "SL_L_MOD_ROTATED",
                    f"Rotated Dhan SL-L {sl_order_id} -> {new_oid} for {contract} @ trig ₹{new_trigger_price:.2f}",
                    {"contract": contract, "old_order_id": sl_order_id, "new_order_id": new_oid, "trigger_price": new_trigger_price},
                )
            except Exception:
                pass
            return "ROTATED", {"orderId": new_oid, "replaced_order_id": str(sl_order_id), "triggerPrice": round_nse_tick(new_trigger_price)}
        return "FAILED", {"error": "SL_L_ROTATE_FAILED", "replaced_order_id": str(sl_order_id)}

    def _modify_catastrophe_sl_l(
        self,
        dhan: Any,
        sl_order_id: str,
        quantity: int,
        new_trigger_price: float,
        *,
        contract: str = "",
        ref_30s: float = 0.0,
        allow_rotate: bool = True,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Modifies resting SL-L order; rotates near Dhan 25-mod limit or returns ('ALREADY_TRADED', info)."""
        if not sl_order_id:
            return "NO_ORDER", None
        sl_oid = str(sl_order_id)
        info = self._query_order(dhan, sl_oid, "")
        if self._extract_order_status(info) in _DHAN_SUCCESS_STATUSES:
            self._clear_sl_tracking(sl_oid)
            return "ALREADY_TRADED", info

        ref_px = float(ref_30s or 0.0) or (self.estimate_ref_30s(contract, fallback=new_trigger_price) if contract else 0.0)
        with self._state_lock:
            mod_count = int(self._sl_mod_counts.get(sl_oid, 0))
        if allow_rotate and contract and mod_count >= _DHAN_ROTATE_MOD_AT:
            return self._rotate_catastrophe_sl_l(
                dhan, sl_oid, contract, quantity, new_trigger_price, ref_30s=ref_px
            )

        trig, lim = self._sll_limit_price(new_trigger_price, cushion_mult=0.90, ref_30s=ref_px)
        try:
            self.compliance.acquire()
            resp = dhan.modify_order(
                order_id=sl_oid,
                order_type=_dhan_const(dhan, "SL", "SL"),
                leg_name="ENTRY_LEG",
                quantity=int(quantity),
                price=float(lim),
                trigger_price=float(trig),
                disclosed_quantity=0,
                validity=_dhan_const(dhan, "DAY", "DAY"),
            )
            data = _extract_data_dict(resp)
            if _is_dhan_ok(resp, require_explicit_status=True):
                now_m = float(time.monotonic())
                with self._state_lock:
                    self._sl_mod_counts[sl_oid] = mod_count + 1
                    self._sl_order_meta[sl_oid] = {
                        "trigger": float(trig),
                        "limit": float(lim),
                        "last_lpp_sync_ts": now_m,
                    }
                return "MODIFIED", data
            err_msg = str(data.get("errorMessage") or data.get("message") or resp or "")
            if allow_rotate and contract and (_MOD_LIMIT_ERR_PAT.search(err_msg) or self.compliance.is_lpp_rejection(err_msg)):
                return self._rotate_catastrophe_sl_l(
                    dhan, sl_oid, contract, quantity, new_trigger_price, ref_30s=ref_px
                )
            return "FAILED", data
        except Exception as exc:
            if allow_rotate and contract and _MOD_LIMIT_ERR_PAT.search(str(exc)):
                return self._rotate_catastrophe_sl_l(
                    dhan, sl_oid, contract, quantity, new_trigger_price, ref_30s=ref_px
                )
            return "FAILED", {"error": str(exc)}

    def _cancel_sl_before_exit(
        self, dhan: Any, sl_order_id: Optional[str], fallback_px: float
    ) -> Tuple[bool, Optional[str], float]:
        """Checks/cancels resting SL-L before market exit. Returns (already_traded, oid, fill_px)."""
        self._last_cancel_sl_status = ""
        if not sl_order_id:
            return False, None, fallback_px
        info = self._query_order(dhan, sl_order_id, "")
        pre_st = self._extract_order_status(info)
        if pre_st in _DHAN_SUCCESS_STATUSES:
            self._last_cancel_sl_status = pre_st
            self._clear_sl_tracking(sl_order_id)
            return True, str(sl_order_id), self._extract_fill_price(info, fallback_px)
        if hasattr(dhan, "cancel_order"):
            try:
                self.compliance.acquire()
                dhan.cancel_order(str(sl_order_id))
            except Exception:
                pass
        # Re-verify after cancel in case execution raced with cancel (re-poll once if still pending)
        post = self._query_order(dhan, sl_order_id, "")
        st = self._extract_order_status(post)
        if st:
            self._last_cancel_sl_status = st
        elif pre_st in _DHAN_ACTIVE_STATUSES:
            self._last_cancel_sl_status = pre_st
        if st in _DHAN_SUCCESS_STATUSES:
            self._clear_sl_tracking(sl_order_id)
            return True, str(sl_order_id), self._extract_fill_price(post, fallback_px)
        if st in _DHAN_ACTIVE_STATUSES:
            if self.poll_interval_seconds > 0:
                time.sleep(min(0.1, self.poll_interval_seconds))
            post2 = self._query_order(dhan, sl_order_id, "")
            st2 = self._extract_order_status(post2)
            if st2:
                self._last_cancel_sl_status = st2
                st = st2
            if st in _DHAN_SUCCESS_STATUSES:
                self._clear_sl_tracking(sl_order_id)
                return True, str(sl_order_id), self._extract_fill_price(post2, fallback_px)
            if st in _DHAN_ACTIVE_STATUSES:
                return False, None, fallback_px
        elif not st and pre_st in _DHAN_ACTIVE_STATUSES:
            return False, None, fallback_px
        self._clear_sl_tracking(sl_order_id)
        return False, None, fallback_px

    def monitor_resting_sl_l(
        self,
        trade: Dict[str, Any],
        *,
        current_mark: float = 0.0,
        regime: str = "NORMAL_DAY",
    ) -> Optional[Dict[str, Any]]:
        """Polls a live single-leg trade's resting exchange SL-L order; re-arms on post-gap LPP rejection, clamps LPP drift, or reconciles if filled."""
        if not trade or trade.get("short_contract"):
            return None
        tid = int(trade.get("trade_id") or 0)
        if tid <= 0:
            return None

        with trade_action_lock(self.ledger.db_path, tid):
            open_now = next((t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == tid), None)
            if not open_now or open_now.get("short_contract"):
                return None
            trade = dict(open_now)
            contract = str(trade.get("symbol") or "").upper()
            qty = int(trade.get("quantity") or 0)
            sl_px = float(trade.get("stop_loss") or 0.0)
            if not contract or qty <= 0 or sl_px <= 0.0:
                return None

            if current_mark > 0.0:
                self.record_ref_price(contract, float(current_mark))

            sl_oid = str(trade.get("exchange_sl_order_id") or "").strip()
            if not sl_oid:
                if float(current_mark or 0.0) <= 0.0:
                    return None
                with self._state_lock:
                    last_try = float(self._missing_sl_last_try.get(tid, 0.0))
                    now_m = float(time.monotonic())
                    if last_try > 0.0 and (now_m - last_try) < _SL_L_LPP_SYNC_COOLDOWN_S:
                        return None
                    self._missing_sl_last_try[tid] = now_m
                dhan = self._get_dhan()
                try:
                    sec_long, _ = self.dhan_feed.resolve_contract(contract)
                    if sec_long and self._clamp_dhan_exit_qty(dhan, sec_long, qty, expected_side="LONG") <= 0:
                        return None
                except Exception:
                    pass
                ref_px = self.estimate_ref_30s(contract, fallback=current_mark)
                new_oid = self._place_catastrophe_sl_l(dhan, contract, qty, sl_px, ref_30s=ref_px)
                if new_oid:
                    self.ledger.update_exchange_sl_order_id(tid, new_oid)
                    with self._state_lock:
                        self._missing_sl_last_try.pop(tid, None)
                    try:
                        from execution.cockpit.trader_cockpit import append_alert

                        append_alert(
                            "WARN",
                            "LIVE_SL_L_REARMED",
                            f"Missing resting SL-L for #{tid} {contract}; armed #{new_oid} @ trig ₹{sl_px:.2f}",
                            {"trade_id": tid, "contract": contract, "old_order_id": None, "new_order_id": new_oid, "prior_status": "MISSING"},
                        )
                    except Exception:
                        pass
                    return {"status": "SL_L_REARMED", "trade_id": tid, "old_order_id": None, "new_order_id": new_oid, "prior_status": "MISSING"}
                return {"status": "SL_L_REARM_FAILED", "trade_id": tid, "old_order_id": None, "prior_status": "MISSING"}

            dhan = self._get_dhan()
            info = self._query_order(dhan, sl_oid, "")
            st = self._extract_order_status(info)
            if st in _DHAN_SUCCESS_STATUSES:
                self._clear_sl_tracking(sl_oid)
                fill_px = self._extract_fill_price(info, current_mark or sl_px)
                res = self.execute_exit(
                    trade=trade,
                    mark=round(fill_px, 2),
                    action="EXIT",
                    reason="EXCHANGE_SL_ALREADY_TRADED",
                    regime=regime,
                )
                return {"status": "ALREADY_TRADED", "trade_id": tid, "order_id": sl_oid, "exit_result": res}

            ref_px = self.estimate_ref_30s(contract, fallback=current_mark)
            if st not in _DHAN_TERMINAL_FAIL_STATUSES:
                with self._state_lock:
                    meta = dict(self._sl_order_meta.get(sl_oid) or {})
                    if not meta and isinstance(info, dict):
                        info_lim = float(info.get("price") or 0.0)
                        info_trig = float(info.get("triggerPrice") or sl_px)
                        if info_lim > 0.0:
                            meta = {
                                "trigger": info_trig,
                                "limit": info_lim,
                                "last_lpp_sync_ts": 0.0,
                            }
                            self._sl_order_meta[sl_oid] = dict(meta)
                    mod_count = int(self._sl_mod_counts.get(sl_oid, 0))
                if meta and mod_count < 15:
                    now_m = float(time.monotonic())
                    cur_lim = float(meta.get("limit") or 0.0)
                    cur_trig = float(meta.get("trigger") or sl_px)
                    trigger_drifted = abs(cur_trig - sl_px) >= 0.05
                    lpp_low = 0.0
                    lpp_drift = False
                    if ref_px > 0.0:
                        lpp_low, _ = self.compliance.nse_option_lpp_band(ref_px)
                        lpp_drift = (
                            cur_lim > 0.0
                            and cur_lim < lpp_low
                            and sl_px > round_nse_tick(lpp_low + 0.25)
                            and (now_m - float(meta.get("last_lpp_sync_ts") or 0.0)) >= _SL_L_LPP_SYNC_COOLDOWN_S
                        )
                    if trigger_drifted or lpp_drift:
                        st_mod, mod_info = self._modify_catastrophe_sl_l(
                            dhan, sl_oid, qty, sl_px, contract=contract, ref_30s=ref_px
                        )
                        if st_mod == "MODIFIED":
                            try:
                                from execution.cockpit.trader_cockpit import append_alert

                                msg = (
                                    f"Synced drifted resting SL-L {sl_oid} trigger for {contract} to ₹{sl_px:.2f} (was ₹{cur_trig:.2f})"
                                    if trigger_drifted
                                    else f"Synced resting SL-L {sl_oid} limit for {contract} to NSE LPP band >= ₹{lpp_low:.2f} (ref_30s ₹{ref_px:.2f})"
                                )
                                append_alert(
                                    "INFO",
                                    "LPP_SYNC",
                                    msg,
                                    {"contract": contract, "order_id": sl_oid, "prev_limit": cur_lim, "lpp_low": round(lpp_low, 2), "ref_30s": round(ref_px, 2), "trigger": sl_px},
                                )
                            except Exception:
                                pass
                            return {
                                "status": "SL_L_LPP_SYNCED",
                                "trade_id": tid,
                                "order_id": sl_oid,
                                "prev_limit": cur_lim,
                                "lpp_low": round(lpp_low, 2),
                                "prior_status": "LPP_SYNC",
                            }
                        if st_mod == "ROTATED" and isinstance(mod_info, dict) and mod_info.get("orderId"):
                            new_oid = str(mod_info["orderId"])
                            self.ledger.update_exchange_sl_order_id(tid, new_oid)
                            return {"status": "SL_L_REARMED", "trade_id": tid, "old_order_id": sl_oid, "new_order_id": new_oid, "prior_status": "LPP_SYNC"}
                        if st_mod == "ALREADY_TRADED" and isinstance(mod_info, dict):
                            fill_px = self._extract_fill_price(mod_info, current_mark or sl_px)
                            ex_res = self.execute_exit(
                                trade=trade, mark=round(fill_px, 2), action="EXIT", reason="EXCHANGE_SL_ALREADY_TRADED", regime=regime
                            )
                            return {"status": "ALREADY_TRADED", "trade_id": tid, "order_id": sl_oid, "exit_result": ex_res}
                return None

            # Resting SL-L died on exchange (e.g. post-gap LPP band rejection or expiry). Re-arm ONLY if broker long qty > 0.
            self._clear_sl_tracking(sl_oid)
            try:
                sec_long, _ = self.dhan_feed.resolve_contract(contract)
                if sec_long and self._clamp_dhan_exit_qty(dhan, sec_long, qty, expected_side="LONG") <= 0:
                    self.ledger.update_exchange_sl_order_id(tid, None)
                    return None
            except Exception:
                pass
            new_oid = self._place_catastrophe_sl_l(dhan, contract, qty, sl_px, ref_30s=ref_px)
            self.ledger.update_exchange_sl_order_id(tid, new_oid)
            if new_oid:
                with self._state_lock:
                    self._missing_sl_last_try.pop(tid, None)
                try:
                    from execution.cockpit.trader_cockpit import append_alert

                    append_alert(
                        "WARN",
                        "LIVE_SL_L_REARMED",
                        f"Resting SL-L {sl_oid} for #{tid} {contract} became {st}; re-armed #{new_oid} @ trig ₹{sl_px:.2f}",
                        {"trade_id": tid, "contract": contract, "old_order_id": sl_oid, "new_order_id": new_oid, "prior_status": st},
                    )
                except Exception:
                    pass
                return {"status": "SL_L_REARMED", "trade_id": tid, "old_order_id": sl_oid, "new_order_id": new_oid, "prior_status": st}

            with self._state_lock:
                self._missing_sl_last_try[tid] = float(time.monotonic())
            return {"status": "SL_L_REARM_FAILED", "trade_id": tid, "old_order_id": sl_oid, "prior_status": st}

    def _place_second_leg_with_chase(
        self,
        dhan: Any,
        short_tsym: str,
        contract: str,
        qty: int,
        ref_price: float,
        long_fill_px: float,
    ) -> Dict[str, Any]:
        max_steps = max(0, int(getattr(self.policy, "spread_legging_chase_steps", 2)))
        window_s = max(1.0, float(getattr(self.policy, "spread_legging_window_seconds", 10.0)))
        deadline = time.monotonic() + window_s

        filled_so_far = 0
        weighted_px_num = 0.0
        last_oid = ""

        for step in range(max_steps + 1):
            remaining = int(qty) - filled_so_far
            if remaining <= 0:
                break
            rem_budget = max(0.0, deadline - time.monotonic())
            if step > 0 and rem_budget <= 0.05:
                break
            slip = 0.02 + step * 0.01
            try:
                oid, fpx, fqty = self._place_protected_limit(
                    dhan,
                    short_tsym,
                    "SELL",
                    remaining,
                    ref_price=ref_price,
                    slippage_pct=slip,
                    allow_market_exit_recovery=False,
                )
                last_oid = oid
                filled_so_far += fqty
                weighted_px_num += fpx * fqty
            except Exception:
                if time.monotonic() >= deadline:
                    break

        if filled_so_far >= int(qty):
            return {"status": "OK", "order_id": last_oid, "fill_px": round(weighted_px_num / max(1, filled_so_far), 2)}

        if filled_so_far > 0:
            unmatched = int(qty) - filled_so_far
            try:
                self._place_protected_limit(dhan, contract, "SELL", unmatched, ref_price=long_fill_px)
            except Exception as exc:
                LiveKiteExecutionBroker._write_reconciliation_required(
                    "LEG2_PARTIAL_UNWIND_FAILED",
                    {"contract": contract, "short": short_tsym, "unmatched_qty": unmatched, "error": str(exc)},
                )
                return {"status": "LEG2_RECONCILIATION_REQUIRED", "venue": "LIVE", "error": str(exc)}
            return {
                "status": "LEG2_PARTIAL_UNWOUND",
                "venue": "LIVE",
                "filled_qty": filled_so_far,
                "unwound_qty": unmatched,
            }

        try:
            self._place_protected_limit(dhan, contract, "SELL", int(qty), ref_price=long_fill_px)
        except Exception as exc:
            LiveKiteExecutionBroker._write_reconciliation_required(
                "LEG2_UNWIND_FAILED",
                {"contract": contract, "short": short_tsym, "qty": int(qty), "error": str(exc)},
            )
            return {"status": "LEG2_RECONCILIATION_REQUIRED", "venue": "LIVE", "error": str(exc)}
        return {"status": "LEG2_REJECTED_UNWOUND", "venue": "LIVE"}

    def get_open_positions(self) -> List[Dict[str, Any]]:
        """Reads live Dhan `/v2/positions` and maps securityIds back to ledger symbols for reconciler.py."""
        dhan = self._get_dhan()
        if not hasattr(dhan, "get_positions"):
            return []
        resp = dhan.get_positions()
        rows = resp.get("data") if isinstance(resp, dict) else resp
        if not isinstance(rows, list):
            return []

        # Map open ledger securityIds first so weekly/monthly naming conventions match 1:1
        secid_to_ledger_sym: Dict[str, str] = {}
        try:
            for t in self.ledger.get_open_trades():
                for key in ("symbol", "short_contract"):
                    sym = str(t.get(key) or "").upper().strip()
                    if not sym:
                        continue
                    try:
                        sid, _ = self.dhan_feed.resolve_contract(sym)
                        secid_to_ledger_sym[str(sid)] = sym
                    except Exception:
                        pass
        except Exception:
            pass

        out: List[Dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            prod_u = str(row.get("productType") or "").upper().strip()
            if prod_u in ("CNC", "MTF"):
                continue
            seg_u = str(row.get("exchangeSegment") or "").upper().strip()
            if seg_u and "FNO" not in seg_u:
                continue
            nq = int(row.get("netQty") or 0)
            if nq == 0:
                continue
            sid = str(row.get("securityId") or "").strip()
            sym = secid_to_ledger_sym.get(sid)
            if not sym and sid:
                meta = self.dhan_feed.resolve_secid_meta(sid)
                if meta:
                    sym = _format_meta_as_kite_symbol(meta)
            if not sym:
                sym = str(row.get("tradingSymbol") or sid).upper().strip()
            out.append(
                {
                    "symbol": sym,
                    "quantity": nq,
                    "security_id": sid,
                    "product": str(row.get("productType") or ""),
                }
            )
        return out

    def execute_entry(
        self,
        symbol: str,
        direction: str,
        contract: str,
        lots: int,
        lot_size: int,
        exec_px: float,
        sl: float,
        target: float,
        thesis: str,
        clock: Dict[str, Any],
        max_risk: float,
        ticket: float,
        spot_stop_loss: Optional[float] = None,
        short_contract: Optional[str] = None,
        short_exec_px: Optional[float] = None,
        prefetched_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        try:
            dhan = self._get_dhan()
        except Exception as exc:
            emit_live_order_rejected_alert("dhan", contract, exc, clock=clock, stage="session")
            return {"status": "LIVE_ORDER_REJECTED", "venue": "LIVE", "error": str(exc)}

        qty = int(lots) * int(lot_size)
        d_norm = str(direction or "").upper().strip()
        trans_type = "SELL" if d_norm.startswith("SELL") or d_norm == "SHORT" else "BUY"
        sl_order_id: Optional[str] = None

        if short_contract:
            short_ref = float(short_exec_px or 0.0)
            long_ref = round(exec_px + short_ref, 2) if short_ref > 0 else exec_px
            try:
                long_oid, long_px, filled_long_qty = self._place_protected_limit(
                    dhan, contract, "BUY", qty, ref_price=long_ref
                )
            except Exception as exc:
                emit_live_order_rejected_alert("dhan", contract, exc, clock=clock, stage="spread_long")
                return {"status": "LIVE_ORDER_REJECTED", "venue": "LIVE", "error": str(exc)}

            leg2 = self._place_second_leg_with_chase(
                dhan,
                short_tsym=short_contract,
                contract=contract,
                qty=filled_long_qty,
                ref_price=short_ref,
                long_fill_px=long_px,
            )
            if leg2.get("status") != "OK":
                return leg2
            short_oid = leg2["order_id"]
            short_px = leg2["fill_px"]
            net_entry = round(max(0.05, long_px - short_px), 2)
            order_tag = f"{long_oid}/{short_oid}"
            actual_qty = filled_long_qty
            actual_lots = max(1, actual_qty // max(1, int(lot_size)))
        else:
            try:
                order_tag, net_entry, actual_qty = self._place_protected_limit(
                    dhan, contract, trans_type, qty, ref_price=exec_px
                )
            except Exception as exc:
                emit_live_order_rejected_alert("dhan", contract, exc, clock=clock, stage="entry")
                return {"status": "LIVE_ORDER_REJECTED", "venue": "LIVE", "error": str(exc)}
            short_px = None
            actual_lots = max(1, actual_qty // max(1, int(lot_size)))
            if trans_type == "BUY":
                self.record_ref_price(contract, float(net_entry))
                sl_order_id = self._place_catastrophe_sl_l(
                    dhan, contract, actual_qty, sl, ref_30s=float(net_entry)
                )

        tid = self.ledger.open_trade(
            underlying=symbol,
            symbol=contract,
            direction=direction,
            entry_price=net_entry,
            stop_loss=round(sl, 2),
            target=round(target, 2),
            lots=actual_lots,
            lot_size=lot_size,
            thesis=thesis,
            source_tag=f"LIVE_EXCHANGE:{order_tag}",
            spot_stop_loss=spot_stop_loss,
            short_contract=short_contract,
            short_entry_price=round(short_px, 2) if short_px is not None else None,
            entry_ts=(clock or {}).get("now_ist"),
            exchange_sl_order_id=sl_order_id,
        )
        actual_risk = (
            round(max(0.05, float(net_entry) - float(sl)) * int(actual_qty), 2)
            if not short_contract and trans_type == "BUY"
            else round(float(max_risk), 2)
        )
        self.ledger.log_cio_decision(
            action="ENTER",
            trade_id=tid,
            underlying=symbol,
            contract=contract,
            regime=clock.get("expiry_regime", "NORMAL_DAY"),
            reasoning=thesis,
            context={
                "venue": "LIVE",
                "broker": "dhan",
                "exchange_order_id": order_tag,
                "exchange_sl_order_id": sl_order_id,
                "entry": net_entry,
                "sl": round(sl, 2),
                "target": round(target, 2),
                "spot_stop_loss": spot_stop_loss,
                "short_contract": short_contract,
                "short_entry_price": short_px,
                "lots": actual_lots,
                "qty": actual_qty,
                "risk_inr": actual_risk,
                "quoted_risk_inr": round(max_risk, 2),
            },
        )
        out: Dict[str, Any] = {
            "status": "OPENED_TRADE",
            "venue": "LIVE",
            "exchange_order_id": order_tag,
            "exchange_sl_order_id": sl_order_id,
            "trade_id": tid,
            "contract": contract,
            "entry_price": net_entry,
            "sl": round(sl, 2),
            "target": round(target, 2),
            "lots": actual_lots,
            "quantity": actual_qty,
            "ticket_inr": round(net_entry * actual_qty, 2),
            "max_risk_inr": actual_risk,
            "quoted_max_risk_inr": round(max_risk, 2),
        }
        if short_contract:
            out["short_contract"] = short_contract
            out["short_entry_price"] = round(short_px, 2) if short_px is not None else None
        if spot_stop_loss is not None:
            out["spot_stop_loss"] = spot_stop_loss
        return out

    def _exit_live_position(
        self,
        dhan: Any,
        trade: Dict[str, Any],
        exit_qty: int,
        net_mark: float,
        short_mark: Optional[float],
        is_partial: bool,
    ) -> Tuple[Optional[str], float, Optional[float], Optional[str]]:
        self._last_partial_exit_info = None
        trade_id = int(trade["trade_id"])
        contract = str(trade["symbol"])
        short_sym = trade.get("short_contract")
        sl_oid = trade.get("exchange_sl_order_id")

        if short_sym:
            short_ref = float(short_mark if short_mark is not None else (trade.get("short_entry_price") or 0.0))
            long_ref = round(net_mark + short_ref, 2) if short_ref > 0 else net_mark
            sec_short, _ = self.dhan_feed.resolve_contract(str(short_sym))
            sec_long, _ = self.dhan_feed.resolve_contract(contract)
            short_qty = self._clamp_dhan_exit_qty(dhan, sec_short, exit_qty, expected_side="SHORT")
            long_qty = self._clamp_dhan_exit_qty(dhan, sec_long, exit_qty, expected_side="LONG")
            if short_qty <= 0 and long_qty <= 0:
                return None, net_mark, short_mark, "ANTI_SHORT_LOCK:ZERO_LIVE_POSITION"

            short_oid = "SKIPPED_ZERO"
            actual_short_ex = short_ref
            filled_s_qty = 0
            if short_qty > 0:
                try:
                    short_oid, filled_s, filled_s_qty = self._place_protected_limit(
                        dhan, str(short_sym), "BUY", short_qty, ref_price=short_ref
                    )
                    actual_short_ex = filled_s
                except Exception as exc:
                    return None, net_mark, short_mark, str(exc)

            target_long_qty = (
                min(long_qty, filled_s_qty) if (short_qty > 0 and 0 < filled_s_qty < long_qty) else long_qty
            )
            long_oid = "SKIPPED_ZERO"
            actual_long_ex = long_ref
            filled_l_qty = 0
            if target_long_qty > 0:
                try:
                    long_oid, filled_l, filled_l_qty = self._place_protected_limit(
                        dhan, contract, "SELL", target_long_qty, ref_price=long_ref
                    )
                    actual_long_ex = filled_l
                except Exception as exc:
                    if not is_partial and target_long_qty == int(trade["quantity"]):
                        old_short_in = float(trade.get("short_entry_price") or 0.0)
                        long_in = round(float(trade["entry_price"]) + old_short_in, 2)
                        spread_stop_dist = max(0.05, float(trade["entry_price"]) - float(trade["stop_loss"]))
                        self.ledger.detach_short_leg(
                            trade_id,
                            new_entry_price=long_in,
                            new_stop_loss=round(max(0.05, long_in - spread_stop_dist), 2),
                            actual_short_exit_price=round(actual_short_ex, 2),
                        )
                    return None, net_mark, actual_short_ex, f"LONG_LEG_EXIT_FAILED_AFTER_SHORT_CLOSE:{exc}"
            matched_filled = min(
                filled_s_qty if short_qty > 0 else target_long_qty,
                filled_l_qty if target_long_qty > 0 else filled_s_qty,
            )
            requested_sp_qty = min(short_qty or exit_qty, long_qty or exit_qty)
            if requested_sp_qty > 0 and 0 < matched_filled < requested_sp_qty:
                lot_sz = max(1, int(trade.get("quantity") or 0) // max(1, int(trade.get("lots") or 1)))
                rem_qty = max(0, int(trade.get("quantity") or 0) - int(matched_filled))
                net_fill = max(0.05, round(actual_long_ex - actual_short_ex, 2))
                self._last_partial_exit_info = {
                    "trade_id": trade_id,
                    "order_id": f"{short_oid}/{long_oid}",
                    "requested_qty": int(requested_sp_qty),
                    "filled_qty": int(matched_filled),
                    "lot_size": lot_sz,
                    "filled_lots": int(matched_filled) // lot_sz,
                    "remaining_qty": rem_qty,
                    "fill_price": net_fill,
                    "new_sl_order_id": None,
                }
                return f"{short_oid}/{long_oid}", net_fill, round(actual_short_ex, 2), "PARTIAL_EXIT_FILL"
            return f"{short_oid}/{long_oid}", max(0.05, round(actual_long_ex - actual_short_ex, 2)), round(actual_short_ex, 2), None

        # Single-leg: check/cancel resting SL-L FIRST so we NEVER double-sell short if exchange SL already filled
        if not is_partial and sl_oid:
            already_traded, sl_fill_oid, sl_fill_px = self._cancel_sl_before_exit(dhan, str(sl_oid), net_mark)
            if already_traded:
                self.ledger.update_exchange_sl_order_id(trade_id, None)
                return str(sl_fill_oid), round(sl_fill_px, 2), None, None

        sec_long, _ = self.dhan_feed.resolve_contract(contract)
        clamped_qty = self._clamp_dhan_exit_qty(dhan, sec_long, exit_qty, expected_side="LONG")
        if clamped_qty <= 0:
            return None, net_mark, None, "ANTI_SHORT_LOCK:ZERO_LIVE_LONG_POSITION"
        sl_shrunk_to: Optional[int] = None
        if is_partial and sl_oid:
            rem_qty = max(0, int(trade["quantity"]) - int(clamped_qty))
            if rem_qty > 0:
                ref_px = self.estimate_ref_30s(contract, fallback=net_mark)
                st_mod, mod_info = self._modify_catastrophe_sl_l(
                    dhan, str(sl_oid), rem_qty, float(trade["stop_loss"]), contract=contract, ref_30s=ref_px
                )
                if st_mod == "ALREADY_TRADED":
                    fill_px = self._extract_fill_price(mod_info or {}, float(trade.get("stop_loss") or net_mark))
                    self.ledger.update_exchange_sl_order_id(trade_id, None)
                    return str(sl_oid), round(fill_px, 2), None, "EXCHANGE_SL_ALREADY_TRADED"
                if st_mod == "ROTATED" and isinstance(mod_info, dict) and mod_info.get("orderId"):
                    new_oid = str(mod_info["orderId"])
                    self.ledger.update_exchange_sl_order_id(trade_id, new_oid)
                    trade["exchange_sl_order_id"] = new_oid
                    sl_oid = new_oid
                    sl_shrunk_to = rem_qty
                elif st_mod == "FAILED" and isinstance(mod_info, dict) and mod_info.get("error") == "SL_L_ROTATE_FAILED":
                    self.ledger.update_exchange_sl_order_id(trade_id, None)
                    trade["exchange_sl_order_id"] = None
                    sl_oid = None
                elif st_mod == "MODIFIED":
                    sl_shrunk_to = rem_qty

        try:
            oid, filled_px, filled_qty = self._place_protected_limit(
                dhan, contract, "SELL", clamped_qty, ref_price=net_mark
            )
        except Exception as exc:
            if sl_shrunk_to is not None and sl_oid:
                try:
                    ref_px = self.estimate_ref_30s(contract, fallback=net_mark)
                    st_restore, mod_restore = self._modify_catastrophe_sl_l(
                        dhan, str(sl_oid), int(trade["quantity"]), float(trade["stop_loss"]), contract=contract, ref_30s=ref_px
                    )
                    if st_restore == "ROTATED" and isinstance(mod_restore, dict) and mod_restore.get("orderId"):
                        self.ledger.update_exchange_sl_order_id(trade_id, str(mod_restore["orderId"]))
                except Exception:
                    pass
            return None, net_mark, None, str(exc)

        if 0 < int(filled_qty or 0) < int(clamped_qty):
            lot_sz = max(1, int(trade.get("quantity") or 0) // max(1, int(trade.get("lots") or 1)))
            rem_qty = max(0, int(trade.get("quantity") or 0) - int(filled_qty))
            new_sl_oid: Optional[str] = None
            if rem_qty > 0:
                live_rem = self._clamp_dhan_exit_qty(dhan, sec_long, rem_qty, expected_side="LONG")
                if live_rem > 0:
                    ref_px = self.estimate_ref_30s(contract, fallback=float(filled_px or net_mark))
                    if sl_shrunk_to is not None and sl_oid:
                        st_mod, mod_info = self._modify_catastrophe_sl_l(
                            dhan, str(sl_oid), live_rem, float(trade["stop_loss"]), contract=contract, ref_30s=ref_px
                        )
                        if st_mod == "MODIFIED":
                            new_sl_oid = str(sl_oid)
                        elif st_mod == "ROTATED" and isinstance(mod_info, dict) and mod_info.get("orderId"):
                            new_sl_oid = str(mod_info["orderId"])
                    if not new_sl_oid:
                        new_sl_oid = self._place_catastrophe_sl_l(
                            dhan, contract, live_rem, float(trade["stop_loss"]), ref_30s=ref_px
                        )
                self.ledger.update_exchange_sl_order_id(trade_id, new_sl_oid)
                trade["exchange_sl_order_id"] = new_sl_oid
            fill_out = round(filled_px or net_mark, 2)
            self._last_partial_exit_info = {
                "trade_id": trade_id,
                "order_id": oid,
                "requested_qty": int(clamped_qty),
                "filled_qty": int(filled_qty),
                "lot_size": lot_sz,
                "filled_lots": int(filled_qty) // lot_sz,
                "remaining_qty": rem_qty,
                "fill_price": fill_out,
                "new_sl_order_id": new_sl_oid,
            }
            return oid, fill_out, None, "PARTIAL_EXIT_FILL"

        if not is_partial:
            self.ledger.update_exchange_sl_order_id(trade_id, None)
        return oid, round(filled_px or net_mark, 2), None, None

    def _sync_sl_modification(
        self,
        dhan: Any,
        trade: Dict[str, Any],
        sl_oid: str,
        quantity: int,
        new_sl: float,
        ref_mark: float,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Modifies resting SL-L with Ref_30s clamp and persists any rotated/cleared orderId."""
        trade_id = int(trade["trade_id"])
        contract = str(trade["symbol"])
        ref_px = self.estimate_ref_30s(contract, fallback=ref_mark)
        st_mod, mod_info = self._modify_catastrophe_sl_l(
            dhan, str(sl_oid), int(quantity), float(new_sl), contract=contract, ref_30s=ref_px
        )
        if st_mod == "ROTATED" and isinstance(mod_info, dict) and mod_info.get("orderId"):
            new_oid = str(mod_info["orderId"])
            self.ledger.update_exchange_sl_order_id(trade_id, new_oid)
            trade["exchange_sl_order_id"] = new_oid
        elif st_mod == "FAILED" and isinstance(mod_info, dict) and mod_info.get("error") == "SL_L_ROTATE_FAILED":
            self.ledger.update_exchange_sl_order_id(trade_id, None)
            trade["exchange_sl_order_id"] = None
        return st_mod, mod_info

    def _apply_partial_exit_fill(
        self,
        *,
        trade: Dict[str, Any],
        order_id: str,
        fill_net: float,
        fill_short: Optional[float],
        action: str,
        reason: str,
        regime: str,
        apply_runner_sl: bool = False,
        new_sl: Optional[float] = None,
        new_spot_sl: Optional[float] = None,
        exit_ts: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        pinfo = dict(self._last_partial_exit_info or {})
        trade_id = int(trade["trade_id"])
        contract = str(trade["symbol"])
        filled_lots = int(pinfo.get("filled_lots") or 0)
        open_lots = int(trade.get("lots") or 1)
        if not (0 < filled_lots < open_lots):
            return None, pinfo
        res = self.ledger.partial_close_trade(
            trade_id,
            filled_lots,
            fill_net,
            exit_reason=f"PARTIAL_EXIT_FILL:{order_id}",
            short_exit_price=fill_short,
            exit_ts=exit_ts,
        )
        if not res:
            return None, pinfo
        if apply_runner_sl:
            self._apply_partial_runner_sl(trade, res, new_sl, new_spot_sl)
        try:
            from execution.cockpit.trader_cockpit import append_alert

            append_alert(
                "WARN",
                "PARTIAL_EXIT_FILL",
                f"Exit for #{trade_id} {contract} partially filled ({pinfo.get('filled_qty')}/{pinfo.get('requested_qty')}); kept {open_lots - filled_lots} lot(s) OPEN with SL-L={pinfo.get('new_sl_order_id')}",
                {"trade_id": trade_id, "contract": contract, **pinfo},
            )
        except Exception:
            pass
        self.ledger.log_cio_decision(
            action=action,
            trade_id=trade_id,
            underlying=trade["underlying"],
            contract=contract,
            regime=regime,
            reasoning=f"PARTIAL_EXIT_FILL:{reason}",
            context={**res, **pinfo, "venue": "LIVE", "broker": "dhan", "exchange_order_id": order_id},
        )
        return res, pinfo

    def execute_exit(
        self,
        trade: Dict[str, Any],
        mark: float,
        action: str,
        reason: str,
        regime: str,
        exit_lots: Optional[int] = None,
        new_sl: Optional[float] = None,
        short_mark: Optional[float] = None,
        new_spot_sl: Optional[float] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        trade_id = int(trade["trade_id"])
        act = str(action or "").upper()
        with trade_action_lock(self.ledger.db_path, trade_id):
            open_now = next((t for t in self.ledger.get_open_trades() if int(t["trade_id"]) == trade_id), None)
            if not open_now:
                return {"status": "ERROR", "reason": "OPEN_TRADE_NOT_FOUND"}
            trade = dict(open_now)
            contract = str(trade["symbol"])
            if not trade.get("short_contract") and float(mark or 0.0) > 0.0:
                self.record_ref_price(contract, float(mark))

            if act == "TRAIL_SL":
                res = self._validate_and_execute_trail(
                    trade=trade,
                    mark=mark,
                    reason=reason,
                    regime=regime,
                    venue_label="LIVE",
                    new_sl=new_sl,
                    new_spot_sl=new_spot_sl,
                )
                if res.get("status") == "SL_UPDATED" and res.get("new_sl") is not None:
                    sl_oid = trade.get("exchange_sl_order_id")
                    if sl_oid:
                        try:
                            dhan = self._get_dhan()
                            st_mod, mod_info = self._sync_sl_modification(
                                dhan, trade, str(sl_oid), int(trade["quantity"]), float(res["new_sl"]), float(mark)
                            )
                            if st_mod == "ALREADY_TRADED" and mod_info is not None:
                                fill_px = self._extract_fill_price(mod_info, float(trade.get("stop_loss") or res["new_sl"]))
                                self.ledger.update_exchange_sl_order_id(trade_id, None)
                                self.ledger.close_trade(trade_id, fill_px, f"LIVE_EXCHANGE_EXIT:{sl_oid}", exit_ts=exit_ts)
                                return {"status": "CLOSED", "venue": "LIVE", "exchange_order_id": sl_oid, "exit_price": fill_px}
                            res["exchange_sl_status"] = st_mod
                            if st_mod == "ROTATED" and isinstance(mod_info, dict) and mod_info.get("orderId"):
                                res["exchange_sl_order_id"] = str(mod_info["orderId"])
                        except Exception as exc:
                            res["exchange_sl_status"] = f"MODIFY_ERR:{exc}"
                return res

            try:
                dhan = self._get_dhan()
            except Exception as exc:
                return {"status": "LIVE_EXIT_REJECTED", "venue": "LIVE", "error": str(exc)}

            if act in ("BOOK_PROFIT", "EXIT"):
                qty = int(trade["quantity"])
                order_id, fill_net, fill_short, err = self._exit_live_position(
                    dhan, trade, qty, mark, short_mark, is_partial=False
                )
                if err == "PARTIAL_EXIT_FILL":
                    res_p, pinfo = self._apply_partial_exit_fill(
                        trade=trade,
                        order_id=str(order_id or ""),
                        fill_net=fill_net,
                        fill_short=fill_short,
                        action="PARTIAL_BOOK",
                        reason=reason,
                        regime=regime,
                        exit_ts=exit_ts,
                    )
                    if res_p:
                        return {
                            "status": "PARTIAL_BOOKED",
                            "venue": "LIVE",
                            "reason": "PARTIAL_EXIT_FILL",
                            "exchange_order_id": order_id,
                            **pinfo,
                            **res_p,
                        }
                    return {"status": "LIVE_EXIT_REJECTED", "venue": "LIVE", "error": err, **pinfo}
                if err:
                    return {"status": "LIVE_EXIT_REJECTED", "venue": "LIVE", "error": err}
                reason_prefix = (
                    reason
                    if reason.startswith(("GUARDIAN_", "HARD_EOD_", "HARD_E5_", "STOP_LOSS_"))
                    else "LIVE_EXCHANGE_EXIT"
                )
                res = self.ledger.close_trade(
                    trade_id, fill_net, exit_reason=f"{reason_prefix}:{order_id}", short_exit_price=fill_short, exit_ts=exit_ts
                )
                if res:
                    self.ledger.log_cio_decision(
                        action=act,
                        trade_id=trade_id,
                        underlying=trade["underlying"],
                        contract=contract,
                        regime=regime,
                        reasoning=reason,
                        context={**res, "venue": "LIVE", "broker": "dhan", "exchange_order_id": order_id},
                    )
                return (
                    {"status": "CLOSED", "venue": "LIVE", "reason": reason, "exchange_order_id": order_id, **res}
                    if res
                    else {"status": "ERROR", "reason": "CLOSE_FAILED"}
                )

            if act == "PARTIAL_BOOK":
                open_lots = int(trade["lots"])
                book_lots = int(exit_lots) if (exit_lots is not None and int(exit_lots) > 0) else max(1, open_lots // 2)
                if book_lots >= open_lots:
                    return self.execute_exit(
                        trade=trade,
                        mark=mark,
                        action="EXIT",
                        reason=reason,
                        regime=regime,
                        exit_lots=None,
                        new_sl=new_sl,
                        short_mark=short_mark,
                        new_spot_sl=new_spot_sl,
                        exit_ts=exit_ts,
                    )
                lot_size = max(1, int(trade["quantity"]) // max(1, open_lots))
                order_id, fill_net, fill_short, err = self._exit_live_position(
                    dhan, trade, book_lots * lot_size, mark, short_mark, is_partial=True
                )
                if err == "EXCHANGE_SL_ALREADY_TRADED":
                    closed_res = self.ledger.close_trade(trade_id, fill_net, f"LIVE_EXCHANGE_EXIT:{order_id}", exit_ts=exit_ts)
                    if closed_res:
                        self.ledger.log_cio_decision(
                            action="EXIT",
                            trade_id=trade_id,
                            underlying=trade["underlying"],
                            contract=contract,
                            regime=regime,
                            reasoning="EXCHANGE_SL_ALREADY_TRADED",
                            context={**closed_res, "venue": "LIVE", "broker": "dhan", "exchange_order_id": order_id},
                        )
                        return {"status": "CLOSED", "venue": "LIVE", "reason": "EXCHANGE_SL_ALREADY_TRADED", "exchange_order_id": order_id, **closed_res}
                if err == "PARTIAL_EXIT_FILL":
                    res_p, pinfo = self._apply_partial_exit_fill(
                        trade=trade,
                        order_id=str(order_id or ""),
                        fill_net=fill_net,
                        fill_short=fill_short,
                        action=act,
                        reason=reason,
                        regime=regime,
                        apply_runner_sl=True,
                        new_sl=new_sl,
                        new_spot_sl=new_spot_sl,
                        exit_ts=exit_ts,
                    )
                    if res_p:
                        rem_qty = int(pinfo.get("remaining_qty") or 0)
                        if new_sl is not None and trade.get("exchange_sl_order_id") and rem_qty > 0:
                            try:
                                st_sl, sl_info = self._sync_sl_modification(
                                    dhan,
                                    trade,
                                    str(trade["exchange_sl_order_id"]),
                                    rem_qty,
                                    float(res_p.get("runner_new_sl") or trade["stop_loss"]),
                                    float(mark),
                                )
                                res_p["exchange_sl_status"] = st_sl
                                if isinstance(sl_info, dict) and sl_info.get("orderId"):
                                    res_p["exchange_sl_order_id"] = str(sl_info["orderId"])
                            except Exception as exc:
                                res_p["exchange_sl_status"] = f"FAILED:{exc}"
                        return {
                            "status": "PARTIAL_BOOKED",
                            "venue": "LIVE",
                            "reason": "PARTIAL_EXIT_FILL",
                            "exchange_order_id": order_id,
                            **pinfo,
                            **res_p,
                        }
                    return {"status": "LIVE_PARTIAL_REJECTED", "venue": "LIVE", "error": err, **pinfo}
                if err:
                    return {"status": "LIVE_PARTIAL_REJECTED", "venue": "LIVE", "error": err}
                res = self.ledger.partial_close_trade(
                    trade_id, book_lots, fill_net, exit_reason=f"LIVE_EXCHANGE_PARTIAL:{order_id}", short_exit_price=fill_short, exit_ts=exit_ts
                )
                if res:
                    self._apply_partial_runner_sl(trade, res, new_sl, new_spot_sl)
                    if new_sl is not None and trade.get("exchange_sl_order_id"):
                        rem_qty = int(trade["quantity"]) - book_lots * lot_size
                        if rem_qty > 0:
                            try:
                                st_sl, sl_info = self._sync_sl_modification(
                                    dhan,
                                    trade,
                                    str(trade["exchange_sl_order_id"]),
                                    rem_qty,
                                    float(res.get("runner_new_sl") or trade["stop_loss"]),
                                    float(mark),
                                )
                                res["exchange_sl_status"] = st_sl
                                if isinstance(sl_info, dict) and sl_info.get("orderId"):
                                    res["exchange_sl_order_id"] = str(sl_info["orderId"])
                            except Exception as exc:
                                res["exchange_sl_status"] = f"FAILED:{exc}"
                    self.ledger.log_cio_decision(
                        action=act,
                        trade_id=trade_id,
                        underlying=trade["underlying"],
                        contract=contract,
                        regime=regime,
                        reasoning=reason,
                        context={**res, "venue": "LIVE", "broker": "dhan", "exchange_order_id": order_id},
                    )
                return (
                    {"status": "PARTIAL_BOOKED", "venue": "LIVE", "reason": reason, "exchange_order_id": order_id, **res}
                    if res
                    else {"status": "ERROR", "reason": "PARTIAL_BOOK_FAILED"}
                )

            return {"status": "ERROR", "reason": f"UNSUPPORTED_ACTION:{act}"}

    def square_off_all(
        self,
        open_trades: List[Dict[str, Any]],
        live_quotes: Dict[str, Any],
        reason: str,
        last_known_marks: Optional[Dict[int, Tuple[float, Optional[float]]]] = None,
        exit_ts: Optional[str] = None,
    ) -> Dict[str, Any]:
        dhan = self._get_dhan()
        closed_count = 0
        failed_count = 0
        total_realized_net = 0.0
        total_friction = 0.0

        for t in open_trades:
            tid = int(t["trade_id"])
            sym = str(t["symbol"])
            qty = int(t["quantity"])
            net_mark, short_mark = resolve_trade_mark_from_quotes(t, live_quotes, last_known_marks=last_known_marks)
            order_id, fill_net, fill_short, err = self._exit_live_position(
                dhan, t, qty, net_mark, short_mark, is_partial=False
            )
            if err == "PARTIAL_EXIT_FILL":
                res_p, pinfo = self._apply_partial_exit_fill(
                    trade=t,
                    order_id=str(order_id or ""),
                    fill_net=fill_net,
                    fill_short=fill_short,
                    action="PARTIAL_BOOK",
                    reason=reason,
                    regime="EOD",
                    exit_ts=exit_ts,
                )
                if res_p:
                    total_friction += res_p.get("friction", 0.0)
                    total_realized_net += res_p.get("net_pnl", 0.0)
                print(
                    f"🛑 [DHAN LIVE EOD PARTIAL] Squared off {pinfo.get('filled_qty')}/{qty} for #{tid} ({sym}); keeping remainder OPEN."
                )
                failed_count += 1
                continue
            if err:
                print(f"🛑 [DHAN LIVE EOD ERROR] Could not square off #{tid} ({sym}): {err}. Keeping OPEN.")
                failed_count += 1
                continue
            res = self.ledger.close_trade(tid, fill_net, f"{reason}:{order_id}", short_exit_price=fill_short, exit_ts=exit_ts)
            total_friction += res.get("friction", 0.0)
            total_realized_net += res.get("net_pnl", 0.0)
            closed_count += 1

        return {
            "status": "ALL_SQUARED_OFF" if failed_count == 0 else "PARTIAL_SQUAREOFF_RETRY_NEEDED",
            "venue": "LIVE",
            "broker": "dhan",
            "closed_count": closed_count,
            "failed_count": failed_count,
            "total_realized_net": total_realized_net,
            "total_friction": total_friction,
        }

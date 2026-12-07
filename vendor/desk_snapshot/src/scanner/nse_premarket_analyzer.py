"""nse_premarket_analyzer.py
Autonomous Quantitative Pre-Market Intelligence Engine for NSE Index Options.

Parses official NSE Clearing and Pre-Open auction data:
1. Participant Open Interest (fao_participant_oi_*.csv):
   - Computes FII vs Client vs Pro vs DII net index futures and net options.
   - Identifies retail put-writer margin trap liability and institutional short squeeze fuel.
2. Pre-Open Call Auction Data (premarket.json):
   - Computes 50-stock advance/decline breadth ratio.
   - Extracts locked 09:05 AM At-The-Open (ATO) market order imbalance.
   - Extracts heavyweight Indicative Equilibrium Prices (IEP).
3. Synthesizes high-conviction session regime:
   - BULLISH_SQUEEZE (FII short squeeze + green auction) -> CALL_BIAS
   - BEARISH_LIQUIDATION (Retail margin trap + red auction) -> PUT_BIAS
   - NEUTRAL_CHOP (Conflicting forces) -> NEUTRAL
"""
from __future__ import annotations

import csv
import json
import logging
import math
from dataclasses import dataclass, asdict
from datetime import datetime, date
from pathlib import Path
from typing import Any, Mapping

from src.core.clock import ist_trading_date, IST

logger = logging.getLogger("NSEPreMarketAnalyzer")

DATA_DIR = Path("data")


@dataclass
class ParticipantPositioning:
    fii_net_futures: int
    fii_net_calls: int
    fii_net_puts: int
    client_net_futures: int
    client_net_calls: int
    client_net_puts: int
    pro_net_futures: int
    pro_net_calls: int
    pro_net_puts: int
    dii_net_futures: int
    fii_directional_bias: str
    client_squeeze_risk: str


@dataclass
class PreOpenAuctionBreadth:
    advances: int
    declines: int
    unchanged: int
    breadth_ratio: float
    total_ato_buy_qty: int
    total_ato_sell_qty: int
    ato_imbalance: float
    heavyweight_status: dict[str, Any]


@dataclass
class SessionMarketBias:
    regime: str  # BULLISH_SQUEEZE, BEARISH_LIQUIDATION, NEUTRAL_CHOP
    primary_bias: str  # CALL_BIAS, PUT_BIAS, NEUTRAL
    confidence_score: float  # -1.0 to +1.0
    key_drivers: list[str]
    max_recommended_spread_ticks: int


def parse_participant_oi(csv_path: Path) -> ParticipantPositioning | None:
    """Parse NSE Clearing participant-wise open interest CSV."""
    if not csv_path.exists():
        logger.warning("Participant OI file not found: %s", csv_path)
        return None

    try:
        with csv_path.open("r", encoding="utf-8") as f:
            rows = list(csv.reader(f))

        if len(rows) < 4:
            logger.warning("Participant OI CSV has insufficient rows: %d", len(rows))
            return None

        parsed: dict[str, dict[str, int]] = {}
        for r in rows:
            if not r or len(r) < 9:
                continue
            name = r[0].strip().replace('"', "")
            if name in ("Client", "DII", "FII", "Pro"):
                try:
                    parsed[name] = {
                        "fut_idx_long": int(r[1].strip()),
                        "fut_idx_short": int(r[2].strip()),
                        "opt_call_long": int(r[5].strip()),
                        "opt_put_long": int(r[6].strip()),
                        "opt_call_short": int(r[7].strip()),
                        "opt_put_short": int(r[8].strip()),
                    }
                except (ValueError, IndexError) as row_err:
                    logger.debug("Skipping malformed participant row for %s: %s", name, row_err)
                    continue

        if not parsed:
            return None

        fii = parsed.get("FII", {})
        client = parsed.get("Client", {})
        pro = parsed.get("Pro", {})
        dii = parsed.get("DII", {})

        fii_net_fut = fii.get("fut_idx_long", 0) - fii.get("fut_idx_short", 0)
        fii_net_call = fii.get("opt_call_long", 0) - fii.get("opt_call_short", 0)
        fii_net_put = fii.get("opt_put_long", 0) - fii.get("opt_put_short", 0)

        client_net_fut = client.get("fut_idx_long", 0) - client.get("fut_idx_short", 0)
        client_net_call = client.get("opt_call_long", 0) - client.get("opt_call_short", 0)
        client_net_put = client.get("opt_put_long", 0) - client.get("opt_put_short", 0)

        pro_net_fut = pro.get("fut_idx_long", 0) - pro.get("fut_idx_short", 0)
        pro_net_call = pro.get("opt_call_long", 0) - pro.get("opt_call_short", 0)
        pro_net_put = pro.get("opt_put_long", 0) - pro.get("opt_put_short", 0)

        dii_net_fut = dii.get("fut_idx_long", 0) - dii.get("fut_idx_short", 0)

        if fii_net_fut < -50_000 and fii_net_put > 100_000:
            fii_bias = "EXTREME_BEARISH_HEDGE"
        elif fii_net_fut < -20_000:
            fii_bias = "BEARISH_FUTURES"
        elif fii_net_fut > 20_000:
            fii_bias = "BULLISH_FUTURES"
        else:
            fii_bias = "NEUTRAL"

        if client_net_put < -200_000 and client_net_fut > 50_000:
            client_risk = "HIGH_PUT_WRITER_MARGIN_VULNERABILITY"
        elif client_net_put < -100_000:
            client_risk = "MODERATE_PUT_WRITER_RISK"
        else:
            client_risk = "NORMAL"

        return ParticipantPositioning(
            fii_net_futures=fii_net_fut,
            fii_net_calls=fii_net_call,
            fii_net_puts=fii_net_put,
            client_net_futures=client_net_fut,
            client_net_calls=client_net_call,
            client_net_puts=client_net_put,
            pro_net_futures=pro_net_fut,
            pro_net_calls=pro_net_call,
            pro_net_puts=pro_net_put,
            dii_net_futures=dii_net_fut,
            fii_directional_bias=fii_bias,
            client_squeeze_risk=client_risk,
        )
    except Exception as exc:
        logger.error("Failed parsing participant OI: %s", exc)
        return None


def parse_preopen_auction(json_path: Path) -> PreOpenAuctionBreadth | None:
    """Parse NSE pre-open auction JSON payload."""
    if not json_path.exists():
        logger.warning("Premarket JSON file not found: %s", json_path)
        return None

    try:
        with json_path.open("r", encoding="utf-8") as f:
            data = json.load(f)

        po = data.get("pre_open", {})
        adv = int(po.get("advances", 0) or 0)
        dec = int(po.get("declines", 0) or 0)
        unc = int(po.get("unchanged", 0) or 0)
        breadth_ratio = round(adv / max(1, dec), 2) if (adv > 0 or dec > 0) else 1.0

        items = po.get("data", []) or data.get("data", [])
        total_ato_buy = 0
        total_ato_sell = 0
        heavyweights: dict[str, Any] = {}
        target_heavyweights = {"RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS"}

        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                meta = item.get("metadata", {})
                sym = meta.get("symbol", "")
                detail = item.get("detail", {}).get("preOpenMarket", {})
                ato_buy = detail.get("atoBuyQty", 0) or 0
                ato_sell = detail.get("atoSellQty", 0) or 0
                total_ato_buy += ato_buy
                total_ato_sell += ato_sell

                if sym in target_heavyweights:
                    heavyweights[sym] = {
                        "iep": detail.get("IEP", meta.get("lastPrice")),
                        "pChange": detail.get("perChange", meta.get("pChange")),
                        "atoBuy": ato_buy,
                        "atoSell": ato_sell,
                        "totalTradedVolume": detail.get("totalTradedVolume", meta.get("finalQuantity")),
                    }

        ato_denom = max(1, total_ato_buy + total_ato_sell)
        ato_imbalance = round((total_ato_buy - total_ato_sell) / ato_denom, 4)

        return PreOpenAuctionBreadth(
            advances=adv,
            declines=dec,
            unchanged=unc,
            breadth_ratio=breadth_ratio,
            total_ato_buy_qty=total_ato_buy,
            total_ato_sell_qty=total_ato_sell,
            ato_imbalance=ato_imbalance,
            heavyweight_status=heavyweights,
        )
    except Exception as exc:
        logger.error("Failed parsing preopen auction: %s", exc)
        return None


def synthesize_session_bias(
    part: ParticipantPositioning | None,
    auction: PreOpenAuctionBreadth | None,
) -> SessionMarketBias:
    """Synthesize participant positioning and pre-open auction into session bias."""
    key_drivers: list[str] = []
    score = 0.0

    if auction and (auction.advances > 0 or auction.declines > 0):
        # Breadth contribution (-0.4 to +0.4)
        if auction.breadth_ratio >= 2.5:
            score += 0.35
            key_drivers.append(f"Strong positive breadth ({auction.advances} Adv / {auction.declines} Dec, {auction.breadth_ratio}x)")
        elif auction.breadth_ratio >= 1.3:
            score += 0.15
            key_drivers.append(f"Moderate positive breadth ({auction.breadth_ratio}x)")
        elif auction.breadth_ratio <= 0.4:
            score -= 0.35
            key_drivers.append(f"Severe negative breadth ({auction.advances} Adv / {auction.declines} Dec, {auction.breadth_ratio}x)")
        elif auction.breadth_ratio <= 0.7:
            score -= 0.15
            key_drivers.append(f"Moderate negative breadth ({auction.breadth_ratio}x)")

        # ATO Locked Imbalance contribution (-0.25 to +0.25)
        if auction.ato_imbalance > 0.2:
            score += 0.25
            key_drivers.append(f"Institutional ATO buy lock (+{auction.ato_imbalance:.1%})")
        elif auction.ato_imbalance < -0.2:
            score -= 0.25
            key_drivers.append(f"Institutional ATO sell lock ({auction.ato_imbalance:.1%})")

    if part:
        # FII & Client structural tension
        if part.fii_net_futures < -100_000:
            if score > 0.1:
                score += 0.25
                key_drivers.append(f"FII heavily short futures ({part.fii_net_futures:,}) against positive breadth: SQUEEZE FUEL")
            elif score < -0.1:
                score -= 0.20
                key_drivers.append(f"FII short futures ({part.fii_net_futures:,}) aligned with negative breadth: BEARISH CONCORDANCE")
        elif part.fii_net_futures > 50_000:
            if score > 0:
                score += 0.20
                key_drivers.append(f"FII long futures ({part.fii_net_futures:,}) confirming bullish open")

        if part.client_squeeze_risk == "HIGH_PUT_WRITER_MARGIN_VULNERABILITY":
            if score < -0.1:
                score -= 0.20
                key_drivers.append(f"Retail put-writers trapped ({part.client_net_puts:,}); down gap risks liquidation cascade")

    score = round(max(-1.0, min(1.0, score)), 2)

    if score >= 0.30:
        regime = "BULLISH_SQUEEZE"
        primary_bias = "CALL_BIAS"
    elif score <= -0.30:
        regime = "BEARISH_LIQUIDATION"
        primary_bias = "PUT_BIAS"
    else:
        regime = "NEUTRAL_CHOP"
        primary_bias = "NEUTRAL"

    if not key_drivers:
        key_drivers.append("Balanced pre-market equilibrium; awaiting 09:30 range breakout")

    return SessionMarketBias(
        regime=regime,
        primary_bias=primary_bias,
        confidence_score=score,
        key_drivers=key_drivers,
        max_recommended_spread_ticks=2,
    )


def run_premarket_analysis(
    target_date: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Run end-to-end premarket analysis on active date and publish artifacts."""
    base_data = data_dir or DATA_DIR
    if not target_date:
        d_val = ist_trading_date()
        target_date = d_val.isoformat() if hasattr(d_val, "isoformat") else str(d_val)

    roots_to_try = [base_data]
    if base_data == Path("data"):
        roots_to_try.append(Path("desk/data"))
    elif base_data == Path("desk/data"):
        roots_to_try.append(Path("data"))
    elif not base_data.is_absolute():
        for cand in (Path("desk/data"), Path("data")):
            if cand not in roots_to_try:
                roots_to_try.append(cand)

    csv_path = None
    for r in roots_to_try:
        c1 = r / "by_date" / target_date / "nse" / "participant_oi.csv"
        if c1.exists():
            csv_path = c1
            break
        c2 = r / "by_date" / target_date / "inputs" / "participant_oi.csv"
        if c2.exists():
            csv_path = c2
            break
    default_nse_dir = roots_to_try[0] / "by_date" / target_date / "nse"
    if csv_path is None:
        csv_path = default_nse_dir / "participant_oi.csv"

    json_path = None
    for r in roots_to_try:
        j1 = r / "by_date" / target_date / "nse" / "premarket.json"
        if j1.exists():
            json_path = j1
            break
        j2 = r / "by_date" / target_date / "inputs" / "premarket.json"
        if j2.exists():
            json_path = j2
            break
        j3 = r / "premarket.json"
        if j3.exists():
            json_path = j3
            break
    if json_path is None:
        json_path = default_nse_dir / "premarket.json"

    part = parse_participant_oi(csv_path)
    auction = parse_preopen_auction(json_path)
    bias = synthesize_session_bias(part, auction)

    report = {
        "trading_date": target_date,
        "analyzed_at": datetime.now(IST).isoformat(),
        "bias": asdict(bias),
        "participant_positioning": asdict(part) if part else None,
        "auction_breadth": asdict(auction) if auction else None,
    }

    # Write artifact to nse/premarket_analysis.json in active root and mirror
    for r in roots_to_try:
        target_nse_dir = r / "by_date" / target_date / "nse"
        try:
            target_nse_dir.mkdir(parents=True, exist_ok=True)
            out_file = target_nse_dir / "premarket_analysis.json"
            with out_file.open("w", encoding="utf-8") as f:
                json.dump(report, f, indent=2)
            logger.info("Published premarket analysis to: %s", out_file)
        except OSError as err:
            logger.warning("Could not write premarket_analysis.json to %s: %s", target_nse_dir, err)

    return report


if __name__ == "__main__":
    rep = run_premarket_analysis()
    b = rep["bias"]
    print("\n" + "=" * 65)
    print("      NSE PRE-MARKET QUANT ANALYSIS REPORT (OFFICIAL)")
    print("=" * 65)
    print(f" Trading Date:       {rep['trading_date']}")
    print(f" Market Regime:      {b['regime']}")
    print(f" Primary Bias:       {b['primary_bias']} (Confidence Score: {b['confidence_score']:+0.2f})")
    print(f" Max Spread Gate:    {b['max_recommended_spread_ticks']} ticks (₹0.10)")
    print("-" * 65)
    print(" Microstructural Drivers:")
    for d in b["key_drivers"]:
        print(f"  • {d}")
    print("-" * 65)
    p = rep.get("participant_positioning")
    if p:
        print(f" FII Net Futures:    {p['fii_net_futures']:,} contracts")
        print(f" FII Net Calls/Puts: {p['fii_net_calls']:,} CE / {p['fii_net_puts']:,} PE")
        print(f" Client Net Put:     {p['client_net_puts']:,} (Short Put Liabilities)")
    a = rep.get("auction_breadth")
    if a and (a["advances"] > 0 or a["declines"] > 0):
        print(f" Auction Breadth:    {a['advances']} Advances / {a['declines']} Declines ({a['breadth_ratio']}x)")
        print(f" ATO Locked Imbal:   {a['ato_imbalance']:+.2%}")
    print("=" * 65 + "\n")

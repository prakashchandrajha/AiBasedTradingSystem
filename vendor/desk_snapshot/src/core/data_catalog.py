"""Data Provenance Catalog & Unified Datewise Asset Registry.

Ensures every byte of market data, pre-market scan, instrument master,
raw tick tape, and trade fill is strictly classified datewise inside
``SmartTrading/data/`` with full provenance:
- WHAT data was collected (category, file name, schema, record count)
- WHEN it was collected (UTC/IST timestamp)
- WHERE it came from (source URL / origin API)
- WHY it was collected (pipeline purpose and algorithmic consumer)
- HOW it was collected (ingestion script, WebSocket stream, receiver daemon)
- INTEGRITY (SHA-256 hash, byte size, exact record/tick count)
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from src.core.clock import DB_TS_FORMAT, ist_trading_date, parse_db_timestamp, to_ist, utc_now_iso
from src.core.config import DATA_DIR, MASTER_DB, ROOT_DIR, get_db_connection
from src.core.expiry_regime import ExpiryRegimeManager
from src.database.schema import setup_database
from src.scanner.pre_market_contract import (
    KITE_INSTRUMENTS_URL,
    MARKETLENS_STOCKS_URL,
    NSE_PREMARKET_URL,
    UNIVERSE_SOURCE,
)

logger = logging.getLogger("DataCatalog")


@dataclass
class DataAsset:
    trading_date: str
    category: str
    name: str
    file_path: str
    source_origin: str
    source_url: str
    purpose: str
    collected_at: str
    record_count: int
    file_size_bytes: int
    sha256_hash: str
    metadata_json: str = "{}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def sha256_of_file(file_path: Path | str) -> str:
    """Compute hex SHA-256 of file in 64KB chunks."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


class DataCatalog:
    """Central registry and provenance manager for datewise project data inside SmartTrading/desk/data/."""

    def __init__(self, db_path: Path | str | None = None, root_dir: Path | str | None = None):
        self.root_dir = Path(root_dir or ROOT_DIR.parent)
        self.data_dir = self.root_dir / "data"
        self.by_date_dir = self.data_dir / "by_date"
        self.db_path = Path(db_path or MASTER_DB)
        setup_database(force=False, db_path=self.db_path)

    def _get_conn(self) -> sqlite3.Connection:
        conn = get_db_connection(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def register_asset(self, asset: DataAsset) -> None:
        """Register or update an asset in data_provenance_catalog."""
        conn = self._get_conn()
        try:
            conn.execute(
                """
                INSERT INTO data_provenance_catalog (
                    trading_date, category, name, file_path, source_origin,
                    source_url, purpose, collected_at, record_count,
                    file_size_bytes, sha256_hash, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trading_date, category) DO UPDATE SET
                    name = excluded.name,
                    file_path = excluded.file_path,
                    source_origin = excluded.source_origin,
                    source_url = excluded.source_url,
                    purpose = excluded.purpose,
                    collected_at = excluded.collected_at,
                    record_count = excluded.record_count,
                    file_size_bytes = excluded.file_size_bytes,
                    sha256_hash = excluded.sha256_hash,
                    metadata_json = excluded.metadata_json
            """,
                (
                    asset.trading_date,
                    asset.category,
                    asset.name,
                    asset.file_path,
                    asset.source_origin,
                    asset.source_url,
                    asset.purpose,
                    asset.collected_at,
                    asset.record_count,
                    asset.file_size_bytes,
                    asset.sha256_hash,
                    asset.metadata_json,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _first_existing(self, candidates: list[Path]) -> Optional[Path]:
        for c in candidates:
            if c.exists():
                return c
        return None

    def _safe_copy_or_link(self, src: Path, dest: Path) -> None:
        """Copy or hardlink src to dest safely."""
        if not src.exists():
            return
        if src.resolve() == dest.resolve():
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Attempt hard link first (instant O(1), zero disk space duplication)
            if dest.exists() or dest.is_symlink():
                dest.unlink()
            os.link(str(src), str(dest))
        except Exception as exc:
            logger.debug("Hardlink failed, falling back to copy: %s", exc)
            shutil.copy2(str(src), str(dest))

    def _place_asset_file(
        self, target_subfolder: Path, filename: str, candidates: list[Path], date_dir: Path
    ) -> Path:
        """Move or copy candidate file into target_subfolder and create convenience symlink in date_dir."""
        dest = target_subfolder / filename
        symlink_in_date_dir = date_dir / filename

        # If dest already exists as a non-symlink file, it's already in place
        if not (dest.exists() and not dest.is_symlink()):
            src = self._first_existing(candidates)
            if src and src != dest:
                if src == symlink_in_date_dir and not src.is_symlink():
                    # Move existing flat file into subfolder
                    shutil.move(str(src), str(dest))
                else:
                    self._safe_copy_or_link(src, dest)

        # Ensure flat convenience symlink exists in date_dir pointing to subfolder file
        if dest.exists():
            if not symlink_in_date_dir.is_symlink() or symlink_in_date_dir.resolve() != dest.resolve():
                if symlink_in_date_dir.exists() or symlink_in_date_dir.is_symlink():
                    if symlink_in_date_dir.is_dir() and not symlink_in_date_dir.is_symlink():
                        shutil.rmtree(symlink_in_date_dir)
                    else:
                        symlink_in_date_dir.unlink()
                rel = os.path.relpath(dest, date_dir)
                symlink_in_date_dir.symlink_to(rel)

        return dest

    def organize_date(self, target_date: str) -> Path:
        """Consolidate, organize, and document all date assets inside data/by_date/YYYY-MM-DD/."""
        date_dir = self.by_date_dir / target_date
        date_dir.mkdir(parents=True, exist_ok=True)

        inputs_dir = date_dir / "inputs"
        strategy_dir = date_dir / "strategy"
        execution_dir = date_dir / "execution"
        tape_dir = date_dir / "tape"
        zerodha_dir = date_dir / "zerodha"
        nse_dir = date_dir / "nse"

        for d in (inputs_dir, strategy_dir, execution_dir, tape_dir, zerodha_dir, nse_dir):
            d.mkdir(parents=True, exist_ok=True)

        # 1. Premarket -> nse/premarket.json & inputs/premarket.json
        self._place_asset_file(
            nse_dir,
            "premarket.json",
            [
                nse_dir / "premarket.json",
                inputs_dir / "premarket.json",
                date_dir / "premarket.json",
                self.root_dir / "database" / "scalping" / f"premarket_{target_date}.json",
                self.data_dir / f"premarket_{target_date}.json",
                self.root_dir / "database" / "scalping" / "premarket.json",
            ],
            date_dir,
        )
        self._safe_copy_or_link(nse_dir / "premarket.json", inputs_dir / "premarket.json")
        if (nse_dir / "participant_oi.csv").exists():
            self._safe_copy_or_link(nse_dir / "participant_oi.csv", inputs_dir / "participant_oi.csv")

        # 2. Fundamentals -> inputs/fundamentals.json
        self._place_asset_file(
            inputs_dir,
            "fundamentals.json",
            [
                inputs_dir / "fundamentals.json",
                date_dir / "fundamentals.json",
                self.root_dir / "database" / "scalping" / f"fundamentals_{target_date}.json",
                self.data_dir / f"fundamentals_{target_date}.json",
                self.root_dir / "database" / "scalping" / "fundamentals.json",
            ],
            date_dir,
        )

        # 3. Zerodha Instruments Master -> zerodha/instruments.json & inputs/instruments.json
        self._place_asset_file(
            zerodha_dir,
            "instruments.json",
            [
                zerodha_dir / "instruments.json",
                inputs_dir / "instruments.json",
                date_dir / "instruments.json",
                self.data_dir / f"instruments_{target_date}.json",
                self.data_dir / "instruments.json",
            ],
            date_dir,
        )
        self._safe_copy_or_link(zerodha_dir / "instruments.json", inputs_dir / "instruments.json")

        # 3b. Zerodha Instruments CSV -> zerodha/instruments.csv & inputs/instruments.csv
        self._place_asset_file(
            zerodha_dir,
            "instruments.csv",
            [
                zerodha_dir / "instruments.csv",
                inputs_dir / "instruments.csv",
                self.data_dir / f"instruments_{target_date}.csv",
                self.data_dir / "instruments.csv",
                self.root_dir / f"instruments_{target_date}.csv",
                date_dir / "instruments.csv",
            ],
            date_dir,
        )
        self._safe_copy_or_link(zerodha_dir / "instruments.csv", inputs_dir / "instruments.csv")

        # 4. Universe -> strategy/universe.json
        self._place_asset_file(
            strategy_dir,
            "universe.json",
            [
                strategy_dir / "universe.json",
                date_dir / "universe.json",
                self.data_dir / f"universe_{target_date}.json",
                self.data_dir / "universe.json",
            ],
            date_dir,
        )

        # 5. Zerodha Ticks Tape -> zerodha/tick_history.db & tape/tick_history.db
        self._place_asset_file(
            zerodha_dir,
            "tick_history.db",
            [
                zerodha_dir / "tick_history.db",
                tape_dir / "tick_history.db",
                date_dir / "tick_history.db",
                self.root_dir / "database" / "scalping" / f"tick_history_{target_date}.db",
                self.data_dir / f"tick_history_{target_date}.db",
            ],
            date_dir,
        )
        self._safe_copy_or_link(zerodha_dir / "tick_history.db", tape_dir / "tick_history.db")

        # 6. Export Trades from smart_trading.db -> execution/trades.json & execution/trades.csv
        self._export_trades_to_date_dir(target_date, execution_dir, date_dir)

        # 7. Write README.md and manifest.json
        self._write_date_readme(target_date, date_dir)
        self._write_date_manifest(target_date, date_dir)

        # 8. Setup backwards compatibility symlinks
        self._setup_backward_compat_symlinks(target_date, date_dir)

        # 9. Update master data/README.md
        self._write_master_data_readme()

        # 10. Scan and update database catalog
        self.scan_and_register(target_date)

        return date_dir

    def _export_trades_to_date_dir(self, target_date: str, execution_dir: Path, date_dir: Path) -> None:
        """Export executed trades for target_date to JSON and CSV in execution_dir, and symlink to date_dir."""
        conn = self._get_conn()
        try:
            cursor = conn.execute(
                """
                SELECT trade_id, trade_tag, trading_date, ticker, direction, entry_price,
                       stop_loss, target, quantity, status, entry_timestamp, exit_timestamp,
                       exit_price, pnl_rupees, pnl_pct, product_type, sl_trigger, atr,
                       exit_reason
                FROM paper_trades
                WHERE trading_date = ?
                ORDER BY trade_id ASC
            """,
                (target_date,),
            )
            rows = [dict(r) for r in cursor.fetchall()]

            # Export JSON
            trades_json_path = execution_dir / "trades.json"
            trades_json_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")

            # Export CSV
            trades_csv_path = execution_dir / "trades.csv"
            if rows:
                with open(trades_csv_path, "w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                    writer.writeheader()
                    writer.writerows(rows)
            else:
                trades_csv_path.write_text("No trades recorded for this date.\n", encoding="utf-8")

            # Flat convenience symlinks in date_dir
            for fname in ("trades.json", "trades.csv"):
                link_path = date_dir / fname
                src_path = execution_dir / fname
                if not link_path.is_symlink() or link_path.resolve() != src_path.resolve():
                    if link_path.exists() or link_path.is_symlink():
                        link_path.unlink()
                    link_path.symlink_to(f"execution/{fname}")
        finally:
            conn.close()

    def _write_date_readme(self, target_date: str, date_dir: Path) -> None:
        """Write a comprehensive human-readable README for this specific trading date."""
        session = self.get_daily_summary(target_date) or self.update_daily_session(target_date)
        regime = session.get("regime", "NORMAL_DAY")
        total_trades = session.get("total_trades", 0)
        wins = session.get("wins", 0)
        losses = session.get("losses", 0)
        net_pnl = session.get("net_pnl", 0.0)
        gross_pnl = session.get("gross_pnl", 0.0)
        fees = session.get("total_fees", 0.0)
        win_rate = session.get("win_rate_pct", 0.0)

        # Query trades for summary
        conn = self._get_conn()
        trades = []
        try:
            trades = [
                dict(r)
                for r in conn.execute(
                    "SELECT trade_tag, ticker, direction, entry_price, exit_price, quantity, pnl_rupees, status, entry_timestamp, exit_timestamp FROM paper_trades WHERE trading_date = ? ORDER BY trade_id ASC",
                    (target_date,),
                ).fetchall()
            ]
        finally:
            conn.close()

        readme_lines = [
            f"# Trading Session Data: {target_date}",
            "",
            f"> **Regime**: `{regime}`  ",
            f"> **Session Status**: `{session.get('status', 'CLOSED')}` | **Total Trades**: `{total_trades}` (`{wins}W / {losses}L`, Win Rate: `{win_rate}%`)  ",
            f"> **PnL Ledger**: Net Realized: **₹{net_pnl:,.2f}** | Gross: ₹{gross_pnl:,.2f} | Friction/Fees: ₹{fees:,.2f}",
            "",
            "---",
            "",
            "## 📁 Data Inventory & Provenance",
            "",
            "This folder contains the complete, uncorrupted, auditable market data collected for this trading date.",
            "",
            "| Asset File | Category | Origin / Source | Records | Size | Purpose & Microstructure Role |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]

        # Inventory entries
        files_meta = [
            (
                "inputs/premarket.json",
                "PREMARKET",
                "NSE India Pre-Market Auction API",
                "Pre-market auction order gap & executed volume analysis",
            ),
            (
                "inputs/fundamentals.json",
                "FUNDAMENTALS",
                "MarketLens API",
                "Advance/Decline market breadth & market cap qualification",
            ),
            (
                "inputs/instruments.json",
                "INSTRUMENTS",
                "Zerodha Kite Connect Master Directory",
                "Instrument token mapping, strike prices, lot sizes",
            ),
            (
                "strategy/universe.json",
                "UNIVERSE",
                "Derived Universe Engine (`src.scanner.build_universe`)",
                "Top-momentum filtered scalping universe selected for the session",
            ),
            (
                "tape/tick_history.db",
                "TICKS",
                "Kite Connect WebSocket Stream (TickerDaemon)",
                "Nanosecond L2 market depth (5 bid/ask levels) and tick tape for replay",
            ),
            (
                "execution/trades.json",
                "TRADES",
                "PaperBroker Execution Engine",
                "Executed orders, Cover Order protective legs, slippage, and realized PnL",
            ),
            (
                "execution/trades.csv",
                "TRADES_CSV",
                "PaperBroker Execution Engine",
                "Spreadsheet export of daily fills for accounting & analytics",
            ),
        ]

        for fname, cat, origin, purpose in files_meta:
            fpath = date_dir / fname
            if fpath.exists():
                size = fpath.stat().st_size
                size_str = f"{size / 1024:.1f} KB" if size < 1048576 else f"{size / 1048576:.2f} MB"
                recs = self._get_quick_record_count(fpath)
                readme_lines.append(f"| `{fname}` | `{cat}` | {origin} | {recs:,} | {size_str} | {purpose} |")

        readme_lines.extend([
            "",
            "### 📂 Session Deck Architecture",
            "- `inputs/`: Raw exchange and broker pre-market telemetry (`premarket.json`, `fundamentals.json`, `instruments.json`).",
            "- `strategy/`: Internal quantitative model selections and filter weights (`universe.json`).",
            "- `execution/`: Auditable order fills, execution slippage, and PnL ledger (`trades.json`, `trades.csv`).",
            "- `tape/`: Nanosecond tick-by-tick L2 market depth stream for deterministic replay (`tick_history.db`).",
            "*(Convenience symlinks in the session root provide dual-mode flat access so legacy scripts and callers never break).* ",
            "",
            "---",
            "",
            "## 📊 Executed Trades Ledger",
            "",
        ])

        if trades:
            readme_lines.append(
                "| Tag | Ticker | Side | Qty | Entry Price | Exit Price | PnL (₹) | Status | Entry (IST) | Exit (IST) |"
            )
            readme_lines.append(
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |"
            )
            for t in trades:
                pnl = t["pnl_rupees"] or 0.0
                pnl_str = f"+₹{pnl:.2f}" if pnl > 0 else f"-₹{abs(pnl):.2f}"
                entry_ist = to_ist(parse_db_timestamp(t["entry_timestamp"])).strftime("%H:%M:%S") if t["entry_timestamp"] else "-"
                exit_ist = to_ist(parse_db_timestamp(t["exit_timestamp"])).strftime("%H:%M:%S") if t["exit_timestamp"] else "-"
                readme_lines.append(
                    f"| `{t['trade_tag']}` | **{t['ticker']}** | `{t['direction']}` | {t['quantity']} | ₹{t['entry_price']:.2f} | ₹{t['exit_price'] or 0.0:.2f} | **{pnl_str}** | `{t['status']}` | {entry_ist} | {exit_ist} |"
                )
        else:
            readme_lines.append("No trades were executed on this date.")

        readme_lines.extend([
            "",
            "---",
            "",
            "## 🔐 Cryptographic Integrity",
            "Run integrity audit from the repository root at any time:",
            f"```bash\npython3 -m src.core.data_catalog --audit --date {target_date}\n```",
            "",
        ])

        (date_dir / "README.md").write_text("\n".join(readme_lines), encoding="utf-8")

    def _write_date_manifest(self, target_date: str, date_dir: Path) -> None:
        """Write machine-readable manifest.json in date_dir recursively indexing subfolder assets."""
        items = {}
        for p in date_dir.rglob("*"):
            if p.is_file() and not p.is_symlink() and p.name != "manifest.json":
                rel_to_date = str(p.relative_to(date_dir))
                info = {
                    "path": rel_to_date,
                    "size_bytes": p.stat().st_size,
                    "sha256": sha256_of_file(p),
                    "modified_at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(),
                }
                items[rel_to_date] = info
                # Also store by basename for backwards compatibility with tests and callers
                if p.name not in items:
                    items[p.name] = info
        manifest = {
            "trading_date": target_date,
            "generated_at": utc_now_iso(),
            "files": items,
        }
        (date_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    def _get_quick_record_count(self, path: Path) -> int:
        if path.suffix == ".json":
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return len(data)
                if isinstance(data, dict):
                    if "data" in data:
                        d = data["data"]
                        if isinstance(d, list):
                            return len(d)
                        if isinstance(d, dict):
                            for key in ("contracts", "strikes", "options"):
                                if key in d and isinstance(d[key], list):
                                    return len(d[key])
                    if "raw" in data and isinstance(data["raw"], list):
                        return len(data["raw"])
                    if "symbols" in data and isinstance(data["symbols"], list):
                        return len(data["symbols"])
                    return len(data)
            except Exception as exc:
                logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                return 0
        elif path.suffix == ".db":
            try:
                conn = sqlite3.connect(str(path))
                row = conn.execute("SELECT count(*) FROM recorded_ticks").fetchone()
                conn.close()
                return row[0] if row else 0
            except Exception as exc:
                logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                return 0
        elif path.suffix == ".csv":
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return max(0, sum(1 for _ in f) - 1)
            except Exception as exc:
                logger.debug("Suppressed %s in fallback: %s", type(exc).__name__, exc)
                return 0
        return 0

    def _setup_backward_compat_symlinks(self, target_date: str, date_dir: Path) -> None:
        """Create relative symlinks so that active session pointers in data/ continue resolving."""
        all_dates = self.list_trading_dates()
        latest_date = max(all_dates) if all_dates else target_date
        if target_date < latest_date:
            logger.info("Preserving active data/ pointers: %s is older than latest date %s", target_date, latest_date)
            return

        instruments_src = date_dir / "zerodha" / "instruments.json"
        if not instruments_src.exists():
            instruments_src = date_dir / "inputs" / "instruments.json"

        premarket_src = (
            date_dir / "nse" / "premarket.json"
            if (date_dir / "nse" / "premarket.json").exists()
            else date_dir / "inputs" / "premarket.json"
        )
        links = [
            (self.data_dir / "instruments.json", instruments_src),
            (self.data_dir / "universe.json", date_dir / "strategy" / "universe.json"),
            (self.data_dir / "premarket.json", premarket_src),
            (self.data_dir / "fundamentals.json", date_dir / "inputs" / "fundamentals.json"),
        ]

        for link_target, target_file in links:
            if not target_file.exists():
                continue
            if link_target.resolve() == target_file.resolve():
                continue
            try:
                if link_target.exists() or link_target.is_symlink():
                    link_target.unlink()
                # Compute relative path from link_target parent to target_file
                rel_target = os.path.relpath(target_file, link_target.parent)
                link_target.symlink_to(rel_target)
            except Exception as e:
                logger.debug("Symlink error for %s -> %s: %s", link_target, target_file, e)

    def _write_master_data_readme(self) -> None:
        """Write master SmartTrading/desk/data/README.md guide."""
        readme_path = self.data_dir / "README.md"
        dates = self.list_trading_dates()

        content = [
            "# SmartTrading Data Repository",
            "",
            "This directory is the **single canonical repository** for all market, fundamental, pre-market, master instrument, raw tick tape, and execution data used by the SmartTrading institutional execution system.",
            "",
            "---",
            "",
            "## 🗂️ Directory Layout",
            "",
            "```text",
            "SmartTrading/data/         (desk/data/ symlinks directly here)",
            "├── README.md               # This taxonomy and provenance guide",
            "├── smart_trading.db        # Symlink to database/smart_trading.db",
            "├── database/",
            "│   └── smart_trading.db         # Persistent SQLite WAL ledger (paper_trades, daily_sessions, provenance)",
            "├── by_date/                # Date-partitioned session decks",
        ]

        for d in dates:
            content.append(f"│   ├── {d}/")
            content.append(f"│   │   ├── README.md       # Date session summary & field documentation")
            content.append(f"│   │   ├── manifest.json   # Checksums & file metadata")
            content.append(f"│   │   ├── inputs/")
            content.append(f"│   │   │   ├── premarket.json    # NSE Pre-market auction order gap & volume")
            content.append(f"│   │   │   ├── fundamentals.json # MarketLens advance/decline breadth & market cap")
            content.append(f"│   │   │   └── instruments.json  # Kite Connect full contract master directory")
            content.append(f"│   │   ├── strategy/")
            content.append(f"│   │   │   └── universe.json     # Filtered top-momentum scalping symbols")
            content.append(f"│   │   ├── execution/")
            content.append(f"│   │   │   ├── trades.json       # Daily fills and execution ledger")
            content.append(f"│   │   │   └── trades.csv        # Spreadsheet export for accounting")
            content.append(f"│   │   └── tape/")
            content.append(f"│   │       └── tick_history.db   # Nanosecond L2 tick tape & depth database")

        content.extend([
            "├── premarket.json          # Symlink to latest active session premarket.json",
            "├── fundamentals.json       # Symlink to latest active session fundamentals.json",
            "├── instruments.json        # Symlink to latest active session instruments.json",
            "└── universe.json           # Symlink to latest active session universe.json",
            "```",
            "",
            "---",
            "",
            "## ⏱️ Daily Session Data Lifecycle",
            "",
            "Every trading day follows a deterministic, 7-stage data collection and validation sequence:",
            "",
            "1. **08:00 IST — Instrument Master (`instruments.json`)**  ",
            "   - **Source**: `https://api.kite.trade/instruments`  ",
            "   - **Collector**: `scripts/fetch_instruments.py`  ",
            "   - **Why**: Resolves NFO weekly/monthly index options strikes, lot sizes, and tick sizes.  ",
            "",
            "2. **09:07 IST — Morning Intelligence (`morning_intel.json`)**  ",
            "   - **Source**: GIFT NIFTY, India VIX, Crude Oil, USDINR  ",
            "   - **Collector**: `scripts/fetch_ai_premarket.py`  ",
            "   - **Why**: Captures macro regime bias and baseline index levels before market open.  ",
            "",
            "3. **09:08 IST — Options Strike Matrix Selection (`universe.json`)**  ",
            "   - **Source**: `src/scanner/options_premarket.py` & `src/scanner/build_universe.py`  ",
            "   - **Why**: Resolves exact 19-symbol pure options universe: 5 Macro Spots, 2 Near Futures, and 12 ATM/ITM/OTM Strike Pairs.  ",
            "",
            "5. **09:15–15:30 IST — Nanosecond Tick Stream (`tick_history.db`)**  ",
            "   - **Source**: Kite Connect WebSocket -> ZMQ (`tcp://127.0.0.1:9898` regular + `tcp://127.0.0.1:9897` derivative priority) -> `src/scalping/data_recorder.py`  ",
            "   - **Why**: Records Level-2 5-depth order books and microsecond trade prints for Order Flow Imbalance (OFI) calculation and offline replay.  ",
            "",
            "6. **09:15–15:30 IST — Execution Ledger (`scalping.db`, `trades.json`, `trades.csv`)**  ",
            "   - **Source**: `src/broker/paper_broker.py` & `src/broker/live_broker.py`  ",
            "   - **Why**: Stores immutable execution fills, Cover Order stop loss legs, slippage, and PnL.  ",
            "",
            "7. **15:30 IST — EOD Session Audit & Reconciliation**  ",
            "   - **Source**: `src/execution/eod_auditor.py` & `src/core/data_catalog.py`  ",
            "   - **Why**: Closes open positions, reconciles fees/STT friction, computes win rate, and seals the date's cryptographic manifest.  ",
            "",
            "---",
            "",
            "## 🛠️ CLI Commands",
            "",
            "- **Inspect Date Report**:",
            "  ```bash",
            "  python3 -m src.core.data_catalog --date YYYY-MM-DD",
            "  ```",
            "- **List All Trading Dates**:",
            "  ```bash",
            "  python3 -m src.core.data_catalog --list-dates",
            "  ```",
            "- **Verify Cryptographic Hashes**:",
            "  ```bash",
            "  python3 -m src.core.data_catalog --audit --date YYYY-MM-DD",
            "  ```",
            "- **Organize & Consolidate Date Data**:",
            "  ```bash",
            "  python3 -m src.core.data_catalog --organize --date YYYY-MM-DD",
            "  ```",
            "",
        ])

        readme_path.write_text("\n".join(content), encoding="utf-8")

    def scan_date(self, target_date: str) -> list[DataAsset]:
        """Scan disk and databases for all artifacts matching target_date."""
        assets: list[DataAsset] = []
        date_dir = self.by_date_dir / target_date

        # 1. Pre-market Scans
        pm_path = self._first_existing([
            date_dir / "inputs" / "premarket.json",
            date_dir / "premarket.json",
            self.root_dir / "database" / "scalping" / f"premarket_{target_date}.json",
            self.data_dir / f"premarket_{target_date}.json",
            self.root_dir / "database" / "scalping" / "premarket.json",
        ])
        if pm_path and self._file_matches_date(pm_path, target_date):
            assets.append(self._inspect_premarket_file(pm_path, target_date))

        # 2. Fundamental & Advance/Decline Scans
        fund_path = self._first_existing([
            date_dir / "inputs" / "fundamentals.json",
            date_dir / "fundamentals.json",
            self.root_dir / "database" / "scalping" / f"fundamentals_{target_date}.json",
            self.data_dir / f"fundamentals_{target_date}.json",
            self.root_dir / "database" / "scalping" / "fundamentals.json",
        ])
        if fund_path and self._file_matches_date(fund_path, target_date):
            assets.append(self._inspect_fundamentals_file(fund_path, target_date))

        # 3. Instrument Master
        inst_path = self._first_existing([
            date_dir / "inputs" / "instruments.json",
            date_dir / "instruments.json",
            self.data_dir / f"instruments_{target_date}.json",
            self.data_dir / "instruments.json",
        ])
        if inst_path and self._file_matches_date(inst_path, target_date):
            assets.append(self._inspect_instruments_file(inst_path, target_date))

        # 4. Momentum Scalping Universe
        univ_path = self._first_existing([
            date_dir / "strategy" / "universe.json",
            date_dir / "universe.json",
            self.data_dir / f"universe_{target_date}.json",
            self.data_dir / "universe.json",
        ])
        if univ_path and self._file_matches_date(univ_path, target_date):
            assets.append(self._inspect_universe_file(univ_path, target_date))

        # 5. Raw High-Frequency Ticks Database
        tick_path = self._first_existing([
            date_dir / "tape" / "tick_history.db",
            date_dir / "tick_history.db",
            self.root_dir / "database" / "scalping" / f"tick_history_{target_date}.db",
            self.data_dir / f"tick_history_{target_date}.db",
        ])
        if tick_path:
            assets.append(self._inspect_tick_database(tick_path, target_date))

        # 6. Paper Trading Ledger
        paper_asset = self._inspect_ledger_trades(target_date, table_name="paper_trades")
        if paper_asset:
            assets.append(paper_asset)

        # 7. Live Trading Ledger
        live_asset = self._inspect_ledger_trades(target_date, table_name="live_trades")
        if live_asset:
            assets.append(live_asset)

        return assets

    def _file_matches_date(self, path: Path, target_date: str) -> bool:
        """Check if file modified date or content metadata matches target_date."""
        try:
            # If path is inside date_dir (subfolder or flat), it automatically matches
            if target_date in path.parts:
                return True
            if f"_{target_date}" in path.name:
                return True
            mtime = datetime.fromtimestamp(path.stat().st_mtime)
            if to_ist(mtime).date().isoformat() == target_date:
                return True
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                if data.get("trading_date") == target_date:
                    return True
                lineage = data.get("lineage", {})
                if lineage.get("trading_date") == target_date:
                    return True
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as err:
            logger.debug("Failed checking trading date for file %s: %s", path, err)
        return False

    def _inspect_premarket_file(self, path: Path, target_date: str) -> DataAsset:
        file_size = path.stat().st_size
        sha256 = sha256_of_file(path)
        record_count = 0
        meta = {}
        collected_at = utc_now_iso()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                rows = data.get("data", [])
                record_count = len(rows) if isinstance(rows, list) else 0
                lineage = data.get("lineage", {})
                if lineage.get("received_at"):
                    collected_at = lineage["received_at"]
                meta = {
                    "schema": lineage.get("schema", "nse.premarket.v1"),
                    "advances": data.get("advances"),
                    "declines": data.get("declines"),
                }
        except Exception as e:
            logger.warning("Error inspecting premarket file %s: %s", path, e)

        return DataAsset(
            trading_date=target_date,
            category="PREMARKET",
            name=path.name,
            file_path=str(path.relative_to(self.root_dir)),
            source_origin="NSE India Pre-Market Auction API",
            source_url=NSE_PREMARKET_URL,
            purpose="Pre-market auction order gap & volume analysis for dynamic universe selection",
            collected_at=collected_at,
            record_count=record_count,
            file_size_bytes=file_size,
            sha256_hash=sha256,
            metadata_json=json.dumps(meta),
        )

    def _inspect_fundamentals_file(self, path: Path, target_date: str) -> DataAsset:
        file_size = path.stat().st_size
        sha256 = sha256_of_file(path)
        record_count = 0
        meta = {}
        collected_at = utc_now_iso()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                inner_data = data.get("data", {})
                if isinstance(inner_data, list):
                    record_count = len(inner_data)
                elif isinstance(inner_data, dict):
                    records = inner_data.get("contracts") or inner_data.get("strikes") or inner_data.get("options", [])
                    record_count = len(records) if isinstance(records, list) else len(inner_data)
                else:
                    record_count = 0
                lineage = data.get("lineage", {})
                if lineage.get("received_at"):
                    collected_at = lineage["received_at"]
                meta = {"schema": lineage.get("schema", "marketlens.fundamentals.v1")}
        except Exception as e:
            logger.warning("Error inspecting fundamentals file %s: %s", path, e)

        return DataAsset(
            trading_date=target_date,
            category="FUNDAMENTALS",
            name=path.name,
            file_path=str(path.relative_to(self.root_dir)),
            source_origin="MarketLens API",
            source_url=MARKETLENS_STOCKS_URL,
            purpose="Market capitalization & advance/decline breadth validation",
            collected_at=collected_at,
            record_count=record_count,
            file_size_bytes=file_size,
            sha256_hash=sha256,
            metadata_json=json.dumps(meta),
        )

    def _inspect_instruments_file(self, path: Path, target_date: str) -> DataAsset:
        file_size = path.stat().st_size
        sha256 = sha256_of_file(path)
        record_count = 0
        meta = {}
        collected_at = utc_now_iso()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                record_count = len(data)
            elif isinstance(data, dict):
                if isinstance(data.get("raw"), list):
                    record_count = len(data["raw"])
                elif isinstance(data.get("map"), dict):
                    record_count = len(data["map"])
                else:
                    items = data.get("data", data.get("instruments", []))
                    record_count = len(items) if isinstance(items, list) else len(data)
                lineage = data.get("lineage", {})
                if lineage.get("received_at"):
                    collected_at = lineage["received_at"]
                meta = {"schema": lineage.get("schema", "kite.instruments.v1")}
        except Exception as e:
            logger.warning("Error inspecting instruments file %s: %s", path, e)

        return DataAsset(
            trading_date=target_date,
            category="INSTRUMENTS",
            name=path.name,
            file_path=str(path.relative_to(self.root_dir)),
            source_origin="Zerodha Kite Connect Master Directory",
            source_url=KITE_INSTRUMENTS_URL,
            purpose="Trading tokens, strike prices, lot sizes, and contract master resolution",
            collected_at=collected_at,
            record_count=record_count,
            file_size_bytes=file_size,
            sha256_hash=sha256,
            metadata_json=json.dumps(meta),
        )

    def _inspect_universe_file(self, path: Path, target_date: str) -> DataAsset:
        file_size = path.stat().st_size
        sha256 = sha256_of_file(path)
        record_count = 0
        meta = {}
        collected_at = utc_now_iso()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                symbols = data.get("symbols", [])
                record_count = len(symbols)
                lineage = data.get("lineage", {})
                if lineage.get("received_at"):
                    collected_at = lineage["received_at"]
                meta = {
                    "status": data.get("status"),
                    "symbols": symbols,
                    "reasons": data.get("reasons", []),
                }
        except Exception as e:
            logger.warning("Error inspecting universe file %s: %s", path, e)

        return DataAsset(
            trading_date=target_date,
            category="UNIVERSE",
            name=path.name,
            file_path=str(path.relative_to(self.root_dir)),
            source_origin="Derived Universe Engine (src.scanner.build_universe)",
            source_url=f"internal://{UNIVERSE_SOURCE}",
            purpose="Active filtered high-momentum universe selected for scalping execution",
            collected_at=collected_at,
            record_count=record_count,
            file_size_bytes=file_size,
            sha256_hash=sha256,
            metadata_json=json.dumps(meta),
        )

    def _inspect_tick_database(self, path: Path, target_date: str) -> DataAsset:
        file_size = path.stat().st_size
        sha256 = sha256_of_file(path)
        record_count = 0
        meta = {}
        collected_at = utc_now_iso()
        try:
            conn = sqlite3.connect(str(path))
            row = conn.execute("SELECT count(*) FROM recorded_ticks").fetchone()
            record_count = row[0] if row else 0

            first_ts = conn.execute("SELECT receipt_ts FROM recorded_ticks ORDER BY id ASC LIMIT 1").fetchone()
            last_ts = conn.execute("SELECT receipt_ts FROM recorded_ticks ORDER BY id DESC LIMIT 1").fetchone()
            conn.close()

            if first_ts and first_ts[0]:
                collected_at = datetime.fromtimestamp(float(first_ts[0])).astimezone().isoformat()
            if first_ts and last_ts:
                meta = {
                    "first_receipt_ts": first_ts[0],
                    "last_receipt_ts": last_ts[0],
                    "duration_seconds": round(float(last_ts[0]) - float(first_ts[0]), 2),
                }
        except Exception as e:
            logger.warning("Error inspecting tick db %s: %s", path, e)

        return DataAsset(
            trading_date=target_date,
            category="TICKS",
            name=path.name,
            file_path=str(path.relative_to(self.root_dir)),
            source_origin="Kite Connect Ticker WebSocket Stream",
            source_url="tcp://127.0.0.1:9898 regular + tcp://127.0.0.1:9897 derivative priority (ZMQ PubSub)",
            purpose="Raw nanosecond/millisecond market depth, bids/asks, and tick tape for replay",
            collected_at=collected_at,
            record_count=record_count,
            file_size_bytes=file_size,
            sha256_hash=sha256,
            metadata_json=json.dumps(meta),
        )

    def _inspect_ledger_trades(self, target_date: str, table_name: str = "paper_trades") -> Optional[DataAsset]:
        conn = self._get_conn()
        try:
            t_exists = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
            ).fetchone()
            if not t_exists:
                return None

            rows = conn.execute(
                f"""
                SELECT trade_id, trade_tag, ticker, direction, entry_price, exit_price,
                       quantity, pnl_rupees, pnl_pct, status, entry_timestamp, exit_timestamp
                FROM {table_name}
                WHERE trading_date = ?
                ORDER BY trade_id ASC
            """,
                (target_date,),
            ).fetchall()

            if not rows:
                return None

            record_count = len(rows)
            tickers = sorted(list({r["ticker"] for r in rows}))
            statuses = dict()
            for r in rows:
                st = r["status"]
                statuses[st] = statuses.get(st, 0) + 1

            meta = {
                "tickers": tickers,
                "statuses": statuses,
                "table": table_name,
            }
            earliest_entry = rows[0]["entry_timestamp"] if rows else utc_now_iso()

            trade_hash = self._hash_trade_rows(rows)

            return DataAsset(
                trading_date=target_date,
                category="TRADES_" + ("PAPER" if table_name == "paper_trades" else "LIVE"),
                name=f"{table_name}:{target_date}",
                file_path=str(self.db_path.relative_to(self.root_dir)),
                source_origin="PaperBroker Execution Engine" if table_name == "paper_trades" else "LiveBroker",
                source_url=f"sqlite://{self.db_path.name}#{table_name}",
                purpose="Institutional fill records, Cover Order protective legs, slippage, and realized PnL",
                collected_at=earliest_entry,
                record_count=record_count,
                file_size_bytes=self.db_path.stat().st_size,
                sha256_hash=trade_hash,
                metadata_json=json.dumps(meta),
            )
        finally:
            conn.close()

    @staticmethod
    def _hash_trade_rows(rows: list[sqlite3.Row]) -> str:
        """Hash the canonical, ordered trade summary used by the catalog."""
        trade_summary_bytes = json.dumps(
            [dict(row) for row in rows], sort_keys=True
        ).encode("utf-8")
        return hashlib.sha256(trade_summary_bytes).hexdigest()

    def _current_ledger_hash(self, target_date: str, table_name: str) -> Optional[str]:
        """Rebuild a ledger hash from current rows instead of trusting the catalog."""
        if table_name not in {"paper_trades", "live_trades"}:
            raise ValueError(f"Unsupported ledger table: {table_name}")

        conn = self._get_conn()
        try:
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()
            if not table_exists:
                return None

            rows = conn.execute(
                f"""
                SELECT trade_id, trade_tag, ticker, direction, entry_price, exit_price,
                       quantity, pnl_rupees, pnl_pct, status, entry_timestamp, exit_timestamp
                FROM {table_name}
                WHERE trading_date = ?
                ORDER BY trade_id ASC
                """,
                (target_date,),
            ).fetchall()
            return self._hash_trade_rows(rows)
        finally:
            conn.close()

    def update_daily_session(self, target_date: str) -> dict[str, Any]:
        """Aggregate performance for target_date and record in daily_sessions table."""
        conn = self._get_conn()
        try:
            cursor = conn.execute(
                """
                SELECT pnl_rupees, status, entry_timestamp, exit_timestamp, entry_price, exit_price, quantity, direction
                FROM paper_trades
                WHERE trading_date = ?
            """,
                (target_date,),
            )
            rows = cursor.fetchall()

            total_trades = len(rows)
            wins = 0
            losses = 0
            net_pnl = 0.0

            total_fees = 0.0

            start_ts = None
            end_ts = None
            is_active = False

            for r in rows:
                pnl = r["pnl_rupees"] or 0.0
                st = r["status"]
                if st == "OPEN":
                    is_active = True
                net_pnl += pnl
                if pnl > 0:
                    wins += 1
                elif pnl < 0:
                    losses += 1

                ts_entry = r["entry_timestamp"]
                ts_exit = r["exit_timestamp"]
                if ts_entry and (start_ts is None or ts_entry < start_ts):
                    start_ts = ts_entry
                if ts_exit and (end_ts is None or ts_exit > end_ts):
                    end_ts = ts_exit
                # Recompute the statutory round-trip friction from the recorded
                # execution prices.  The legacy paper_trades schema has no
                # per-fill fee column, so this is the ledger's derivable fee
                # basis rather than a fabricated fixed per-trade estimate.
                if r["exit_price"] is not None and r["entry_price"] is not None and r["quantity"]:
                    try:
                        entry_p = float(r["entry_price"])
                        exit_p = float(r["exit_price"])
                        qty = int(r["quantity"])
                        direction = str(r["direction"]).upper()
                        from src.math.trading_calcy import TradingCalcy

                        trade_result = TradingCalcy.calculate_exit_pnl(
                            entry_price=entry_p,
                            exit_price=exit_p,
                            qty=qty,
                            direction=direction,
                            instrument_type="OPT",
                        )
                        total_fees += float(trade_result["friction"])
                    except (KeyError, ValueError, TypeError) as fee_err:
                        logger.warning("Friction calculation failed for trade: %s", fee_err)

            win_rate = (wins / total_trades * 100.0) if total_trades > 0 else 0.0
            total_fees = round(total_fees, 2)
            gross_pnl = round(net_pnl + total_fees, 2)

            try:
                dt_obj = datetime.strptime(target_date, "%Y-%m-%d").date()
                resolver = getattr(self, "option_resolver", None)
                if resolver is None:
                    inst_path = Path(__file__).resolve().parents[2] / "data" / "instruments.json"
                    if inst_path.exists():
                        from src.scanner.option_resolver import OptionResolver
                        resolver = OptionResolver(inst_path)
                regime_profile = ExpiryRegimeManager.get_regime_profile(dt_obj, resolver=resolver)
                regime_str = (
                    f"{regime_profile.regime} ({', '.join(regime_profile.active_expiries)})"
                    if regime_profile.active_expiries
                    else regime_profile.regime
                )
            except (ValueError, TypeError, OSError) as cat_err:
                logger.warning("Regime profile calculation failed for %s: %s", target_date, cat_err)
                regime_str = "DATA_UNAVAILABLE"

            session_status = "ACTIVE" if is_active else ("CLOSED" if total_trades > 0 else "NO_TRADES")

            conn.execute(
                """
                INSERT INTO daily_sessions (
                    trading_date, trading_mode, regime, total_trades, wins, losses,
                    win_rate_pct, gross_pnl, net_pnl, total_fees, max_drawdown,
                    session_started, session_ended, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trading_date) DO UPDATE SET
                    regime = excluded.regime,
                    total_trades = excluded.total_trades,
                    wins = excluded.wins,
                    losses = excluded.losses,
                    win_rate_pct = excluded.win_rate_pct,
                    gross_pnl = excluded.gross_pnl,
                    net_pnl = excluded.net_pnl,
                    total_fees = excluded.total_fees,
                    max_drawdown = excluded.max_drawdown,
                    session_started = excluded.session_started,
                    session_ended = excluded.session_ended,
                    status = excluded.status
            """,
                (
                    target_date,
                    "PAPER",
                    regime_str,
                    total_trades,
                    wins,
                    losses,
                    round(win_rate, 2),
                    gross_pnl,
                    round(net_pnl, 2),
                    total_fees,
                    0.0,
                    start_ts,
                    end_ts,
                    session_status,
                ),
            )
            conn.commit()

            return {
                "trading_date": target_date,
                "regime": regime_str,
                "total_trades": total_trades,
                "wins": wins,
                "losses": losses,
                "win_rate_pct": round(win_rate, 2),
                "gross_pnl": gross_pnl,
                "net_pnl": round(net_pnl, 2),
                "total_fees": total_fees,
                "status": session_status,
            }
        finally:
            conn.close()

    def scan_and_register(self, target_date: Optional[str] = None) -> list[DataAsset]:
        """Scan all datewise assets, register them into the provenance catalog, and summarize."""
        date_str = target_date or ist_trading_date().isoformat()
        assets = self.scan_date(date_str)
        for asset in assets:
            self.register_asset(asset)
        self.update_daily_session(date_str)
        return assets

    def get_provenance(self, target_date: str) -> list[dict[str, Any]]:
        """Return all catalog entries for target_date."""
        conn = self._get_conn()
        try:
            cursor = conn.execute(
                """
                SELECT * FROM data_provenance_catalog
                WHERE trading_date = ?
                ORDER BY category ASC, name ASC
            """,
                (target_date,),
            )
            return [dict(r) for r in cursor.fetchall()]
        finally:
            conn.close()

    def get_daily_summary(self, target_date: str) -> Optional[dict[str, Any]]:
        """Return daily_sessions summary for target_date."""
        conn = self._get_conn()
        try:
            row = conn.execute(
                """
                SELECT * FROM daily_sessions WHERE trading_date = ?
            """,
                (target_date,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_trading_dates(self) -> list[str]:
        """List all distinct trading dates known to the catalog, database, or disk."""
        dates: set[str] = set()

        # From provenance table & trades
        conn = self._get_conn()
        try:
            for r in conn.execute("SELECT DISTINCT trading_date FROM data_provenance_catalog").fetchall():
                if r[0]:
                    dates.add(str(r[0]))
            for r in conn.execute("SELECT DISTINCT trading_date FROM paper_trades").fetchall():
                if r[0]:
                    dates.add(str(r[0]))
        finally:
            conn.close()

        # From by_date directory
        if self.by_date_dir.exists():
            for p in self.by_date_dir.iterdir():
                if p.is_dir() and len(p.name) == 10 and p.name.count("-") == 2:
                    dates.add(p.name)

        # From legacy disk files
        for path in (self.root_dir / "database" / "scalping").glob("*_*.json"):
            parts = path.stem.split("_")
            if len(parts) >= 2 and len(parts[-1]) == 10 and parts[-1].count("-") == 2:
                dates.add(parts[-1])
        for path in (self.root_dir / "database" / "scalping").glob("tick_history_*.db"):
            parts = path.stem.split("_")
            if len(parts) >= 3:
                dates.add(parts[-1])
        for path in self.data_dir.glob("*_*.json"):
            parts = path.stem.split("_")
            if len(parts) >= 2 and len(parts[-1]) == 10 and parts[-1].count("-") == 2:
                dates.add(parts[-1])

        return sorted(list(dates))

    def audit_integrity(self, target_date: str) -> dict[str, Any]:
        """Verify on-disk files against registered SHA-256 and record counts."""
        catalog_rows = self.get_provenance(target_date)
        results: list[dict[str, Any]] = []
        all_passed = True

        for row in catalog_rows:
            rel_path = row["file_path"]
            stored_hash = row["sha256_hash"]
            full_path = self.root_dir / rel_path
            if not full_path.exists():
                results.append({
                    "category": row["category"],
                    "name": row["name"],
                    "path": rel_path,
                    "status": "MISSING_FILE",
                    "passed": False,
                })
                all_passed = False
                continue

            if row["category"] == "TRADES_PAPER":
                current_hash = self._current_ledger_hash(target_date, "paper_trades")
            elif row["category"] == "TRADES_LIVE":
                current_hash = self._current_ledger_hash(target_date, "live_trades")
            else:
                current_hash = sha256_of_file(full_path)
            passed = current_hash == stored_hash
            if not passed:
                all_passed = False

            results.append({
                "category": row["category"],
                "name": row["name"],
                "path": rel_path,
                "status": "VERIFIED" if passed else "HASH_MISMATCH",
                "stored_hash": stored_hash[:12] + "..." if stored_hash else "None",
                "current_hash": current_hash[:12] + "..." if current_hash else "None",
                "passed": passed,
            })

        return {
            "trading_date": target_date,
            "total_audited": len(results),
            "all_passed": all_passed,
            "items": results,
        }

    def format_date_report(self, target_date: str) -> str:
        """Produce a formatted terminal report of all date-classified assets."""
        self.scan_and_register(target_date)
        provenance = self.get_provenance(target_date)
        session = self.get_daily_summary(target_date)

        lines: list[str] = []
        lines.append("")
        lines.append("=" * 86)
        lines.append(f"  📅 DATEWISE DATA & PROVENANCE REPORT: {target_date}")
        if session:
            lines.append(f"  Regime:       {session.get('regime')}")
            lines.append(f"  Session State:{session.get('status')} | Total Trades: {session.get('total_trades')}")
            lines.append(
                f"  PnL Ledger:   Gross: ₹{session.get('gross_pnl', 0.0):,.2f} | Fees: ₹{session.get('total_fees', 0.0):,.2f} | Net Realized: ₹{session.get('net_pnl', 0.0):,.2f}"
            )
            lines.append(f"  Win / Loss:   {session.get('wins')}W - {session.get('losses')}L (Win Rate: {session.get('win_rate_pct', 0.0)}%)")
        lines.append("=" * 86)
        lines.append("")
        lines.append("📁 REGISTERED DATA ASSETS & PROVENANCE:")
        lines.append(f"{'CATEGORY':<14} {'RECORDS':<10} {'SIZE':<10} {'ORIGIN / SOURCE':<32} {'ASSET / PATH'}")
        lines.append("-" * 86)

        for p in provenance:
            cat = p["category"]
            recs = f"{p['record_count']:,}"
            size_kb = f"{p['file_size_bytes'] / 1024:.1f} KB" if p["file_size_bytes"] < 1048576 else f"{p['file_size_bytes'] / 1048576:.2f} MB"
            origin = (p["source_origin"][:29] + "...") if len(p["source_origin"]) > 32 else p["source_origin"]
            path_display = p["name"]
            lines.append(f"{cat:<14} {recs:<10} {size_kb:<10} {origin:<32} {path_display}")
            lines.append(f"   ↳ Purpose: {p['purpose']}")
            lines.append(f"   ↳ SHA-256: {p['sha256_hash']}")
            lines.append("")

        lines.append("=" * 86)
        return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="SmartTrading Datewise Data Catalog & Provenance Manager")
    parser.add_argument("--date", "-d", type=str, help="Trading date (YYYY-MM-DD). Defaults to today.")
    parser.add_argument("--list-dates", "-l", action="store_true", help="List all dates with recorded data.")
    parser.add_argument("--audit", "-a", action="store_true", help="Run cryptographic integrity audit on assets.")
    parser.add_argument("--organize", "-o", action="store_true", help="Consolidate and organize date files in data/by_date/.")
    parser.add_argument("--sync", "-s", action="store_true", help="Re-scan and sync assets for date.")
    parser.add_argument("--json", action="store_true", help="Output raw JSON instead of formatted text.")

    args = parser.parse_args()
    catalog = DataCatalog()

    target_date = args.date or ist_trading_date().isoformat()

    if args.list_dates:
        dates = catalog.list_trading_dates()
        if args.json:
            print(json.dumps({"dates": dates}, indent=2))
        else:
            print(f"\n📅 Recorded Trading Dates ({len(dates)} total):")
            for d in dates:
                sess = catalog.get_daily_summary(d)
                trades_info = f"{sess['total_trades']} trades | Net PnL: ₹{sess['net_pnl']:,.2f}" if sess else "No ledger session"
                print(f"  • {d}  ({trades_info})")
            print("")
        return 0

    if args.organize:
        date_dir = catalog.organize_date(target_date)
        print(f"✅ Organized data for {target_date} into {date_dir}")
        print(catalog.format_date_report(target_date))
        return 0

    if args.audit:
        result = catalog.audit_integrity(target_date)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"\n🔐 Asset Cryptographic Integrity Audit for {target_date}:")
            print(f"  All Passed: {'✅ YES' if result['all_passed'] else '❌ NO'} ({result['total_audited']} checked)")
            for item in result["items"]:
                status_icon = "✅" if item["passed"] else "❌"
                print(f"  {status_icon} [{item['category']}] {item['name']}: {item['status']}")
            print("")
        return 0 if result["all_passed"] else 1

    # Default action: scan, sync, and print report
    if args.json:
        catalog.scan_and_register(target_date)
        res = {
            "date": target_date,
            "session": catalog.get_daily_summary(target_date),
            "provenance": catalog.get_provenance(target_date),
        }
        print(json.dumps(res, indent=2))
    else:
        print(catalog.format_date_report(target_date))

    return 0


if __name__ == "__main__":
    sys.exit(main())

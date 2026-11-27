"""Git-Tool Incremental Content-Addressable SQLite DAG Cache.

Maintains symbols, call edges, imports, and file digests for sub-second context radar and test slicing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


class IncrementalDAGCache:
    """Maintains the BLAKE2b content-addressable SQLite database storing AST symbols, edges, and imports."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS files_meta (
        file_path TEXT PRIMARY KEY,
        blake2b_hash TEXT NOT NULL,
        mtime_ns INTEGER NOT NULL,
        indexed_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS symbols (
        fqn TEXT PRIMARY KEY,
        file_path TEXT NOT NULL,
        kind TEXT NOT NULL,
        start_line INTEGER NOT NULL,
        end_line INTEGER NOT NULL,
        signature TEXT NOT NULL,
        docstring TEXT,
        raises TEXT,
        dynamic_calls TEXT,
        ast_hash TEXT NOT NULL,
        FOREIGN KEY(file_path) REFERENCES files_meta(file_path) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS edges (
        caller_fqn TEXT NOT NULL,
        callee_name TEXT NOT NULL,
        call_type TEXT NOT NULL,
        line_number INTEGER NOT NULL,
        PRIMARY KEY(caller_fqn, callee_name, line_number),
        FOREIGN KEY(caller_fqn) REFERENCES symbols(fqn) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS module_imports (
        source_file TEXT NOT NULL,
        imported_module TEXT NOT NULL,
        imported_name TEXT,
        alias TEXT,
        PRIMARY KEY(source_file, imported_module, imported_name),
        FOREIGN KEY(source_file) REFERENCES files_meta(file_path) ON DELETE CASCADE
    );

    CREATE INDEX IF NOT EXISTS idx_symbols_file_lines ON symbols(file_path, start_line, end_line);
    CREATE INDEX IF NOT EXISTS idx_edges_callee ON edges(callee_name);
    CREATE INDEX IF NOT EXISTS idx_imports_source ON module_imports(source_file);
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_db(self) -> None:
        with self._get_connection() as conn:
            conn.executescript(self.SCHEMA)
            existing_sym_cols = {row[1] for row in conn.execute("PRAGMA table_info(symbols)").fetchall()}
            for col in ("guards", "keys_read", "mutates"):
                if col not in existing_sym_cols:
                    conn.execute(f"ALTER TABLE symbols ADD COLUMN {col} TEXT;")
            existing_edge_cols = {row[1] for row in conn.execute("PRAGMA table_info(edges)").fetchall()}
            if "snippet" not in existing_edge_cols:
                conn.execute("ALTER TABLE edges ADD COLUMN snippet TEXT;")

    @staticmethod
    def compute_file_hash(content: bytes) -> str:
        return hashlib.blake2b(content, digest_size=20).hexdigest()

    def is_file_up_to_date(self, rel_path: str, content: bytes) -> bool:
        file_hash = self.compute_file_hash(content)
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT blake2b_hash FROM files_meta WHERE file_path = ?", (rel_path,))
            row = cursor.fetchone()
            return bool(row and row[0] == file_hash)

    def record_file(
        self,
        rel_path: str,
        content: bytes,
        symbols: List[Dict[str, Any]],
        edges: List[Dict[str, Any]],
        imports: List[Dict[str, Any]],
        mtime_ns: int = 0,
    ) -> None:
        file_hash = self.compute_file_hash(content)
        with self._get_connection() as conn:
            cursor = conn.cursor()
            # Remove old records for this file (cascade handles symbols & edges)
            cursor.execute("DELETE FROM files_meta WHERE file_path = ?", (rel_path,))
            cursor.execute(
                "INSERT INTO files_meta (file_path, blake2b_hash, mtime_ns, indexed_at) VALUES (?, ?, ?, strftime('%s','now'))",
                (rel_path, file_hash, mtime_ns),
            )

            for s in symbols:
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO symbols 
                    (fqn, file_path, kind, start_line, end_line, signature, docstring, raises, dynamic_calls, ast_hash, guards, keys_read, mutates)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        s["fqn"],
                        rel_path,
                        s.get("kind", "fn"),
                        s["start_line"],
                        s["end_line"],
                        s.get("signature", ""),
                        s.get("docstring", ""),
                        json.dumps(s.get("raises", [])),
                        json.dumps(s.get("dynamic_calls", [])),
                        s.get("ast_hash", ""),
                        json.dumps(s.get("guards", [])),
                        json.dumps(s.get("keys_read", {})),
                        json.dumps(s.get("mutates", [])),
                    ),
                )

            for e in edges:
                cursor.execute(
                    """
                    INSERT OR IGNORE INTO edges (caller_fqn, callee_name, call_type, line_number, snippet)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (e["caller_fqn"], e["callee_name"], e.get("call_type", "static"), e.get("line_number", 0), e.get("snippet", "")),
                )

            for imp in imports:
                cursor.execute(
                    """
                    INSERT OR IGNORE INTO module_imports (source_file, imported_module, imported_name, alias)
                    VALUES (?, ?, ?, ?)
                    """,
                    (rel_path, imp["imported_module"], imp.get("imported_name", ""), imp.get("alias", "")),
                )

    def _row_to_sym(self, row: Any) -> Dict[str, Any]:
        return {
            "fqn": row[0],
            "file_path": row[1],
            "kind": row[2],
            "start_line": row[3],
            "end_line": row[4],
            "signature": row[5],
            "docstring": row[6],
            "raises": json.loads(row[7]) if row[7] else [],
            "dynamic_calls": json.loads(row[8]) if row[8] else [],
            "ast_hash": row[9],
            "guards": json.loads(row[10]) if len(row) > 10 and row[10] else [],
            "keys_read": json.loads(row[11]) if len(row) > 11 and row[11] else {},
            "mutates": json.loads(row[12]) if len(row) > 12 and row[12] else [],
        }

    def get_symbol(self, query: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            # 1. Exact match on FQN or short name
            cursor.execute(
                """
                SELECT fqn, file_path, kind, start_line, end_line, signature, docstring, raises, dynamic_calls, ast_hash, guards, keys_read, mutates
                FROM symbols WHERE fqn = ? OR fqn LIKE ?
                LIMIT 1
                """,
                (query, f"%.{query}"),
            )
            row = cursor.fetchone()
            if row:
                return self._row_to_sym(row)

            # 2. Case-insensitive exact / suffix match
            cursor.execute(
                """
                SELECT fqn, file_path, kind, start_line, end_line, signature, docstring, raises, dynamic_calls, ast_hash, guards, keys_read, mutates
                FROM symbols WHERE fqn LIKE ? COLLATE NOCASE OR fqn LIKE ? COLLATE NOCASE
                ORDER BY length(fqn) ASC
                LIMIT 1
                """,
                (query, f"%.{query}"),
            )
            row = cursor.fetchone()
            if row:
                return self._row_to_sym(row)

            # 3. Substring match (e.g. 'vwap' -> 'src.scanner.scanner.VWAPTracker')
            cursor.execute(
                """
                SELECT fqn, file_path, kind, start_line, end_line, signature, docstring, raises, dynamic_calls, ast_hash, guards, keys_read, mutates
                FROM symbols WHERE fqn LIKE ? COLLATE NOCASE
                ORDER BY CASE 
                    WHEN kind = 'cls' THEN 1 
                    WHEN kind = 'fn' THEN 2 
                    ELSE 3 
                END, length(fqn) ASC
                LIMIT 1
                """,
                (f"%{query}%",),
            )
            row = cursor.fetchone()
            if row:
                return self._row_to_sym(row)
            return None

    def find_symbols(self, query: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Returns all candidate symbols matching query (case-insensitive substring)."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT fqn, file_path, kind, start_line, end_line, signature, docstring, raises, dynamic_calls, ast_hash, guards, keys_read, mutates
                FROM symbols WHERE fqn LIKE ? COLLATE NOCASE
                ORDER BY CASE 
                    WHEN fqn LIKE ? THEN 1
                    WHEN kind = 'cls' THEN 2
                    WHEN kind = 'fn' THEN 3
                    ELSE 4
                END, length(fqn) ASC
                LIMIT ?
                """,
                (f"%{query}%", f"%.{query}%", limit),
            )
            return [self._row_to_sym(r) for r in cursor.fetchall()]

    def get_class_members(self, class_fqn: str) -> List[Dict[str, Any]]:
        """Returns all method and inner symbols belonging to a class."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT fqn, file_path, kind, start_line, end_line, signature, docstring, raises, dynamic_calls, ast_hash, guards, keys_read, mutates
                FROM symbols WHERE fqn LIKE ? AND fqn != ?
                ORDER BY start_line ASC
                """,
                (f"{class_fqn}.%", class_fqn),
            )
            return [self._row_to_sym(r) for r in cursor.fetchall()]

    COMMON_METHOD_NAMES: frozenset[str] = frozenset({
        "update", "get", "items", "keys", "values", "pop", "clear",
        "append", "extend", "insert", "remove", "count", "index", "copy",
        "read", "write", "close", "flush", "seek", "strip", "split",
        "replace", "lower", "upper", "startswith", "endswith", "join",
        "format", "reset", "send", "connect", "open", "run", "start", "stop",
    })
    BUILTIN_PREFIXES: tuple[str, ...] = (
        "payload.", "holidays.", "env.", "digest.", "metadata.", "values.",
        "option_audit.", "busy.", "dict.", "set.", "list.", "os.", "sys.", "math.",
    )

    def get_callers(self, target_fqn: str, max_k: int = 12) -> List[Tuple[str, str, int]]:
        """Returns [(caller_fqn, caller_file, line_number), ...] filtered against built-in name collisions."""
        parts = target_fqn.split(".")
        short_name = parts[-1]
        is_class_method = len(parts) >= 2 and bool(parts[-2]) and parts[-2][0].isupper()
        parent_class = parts[-2] if is_class_method else None

        with self._get_connection() as conn:
            cursor = conn.cursor()
            if short_name.startswith("__"):
                cursor.execute(
                    """
                    SELECT s.fqn, s.file_path, e.line_number, COALESCE(e.snippet, '')
                    FROM edges e
                    JOIN symbols s ON e.caller_fqn = s.fqn
                    WHERE e.callee_name = ?
                    LIMIT ?
                    """,
                    (target_fqn, max_k),
                )
                return [(r[0], r[1], r[2]) for r in cursor.fetchall()]

            # Find definition file to verify external callers import the defining class or module
            target_file = ""
            if is_class_method:
                cursor.execute("SELECT file_path FROM symbols WHERE fqn = ?", (target_fqn,))
                row = cursor.fetchone()
                if not row:
                    cursor.execute("SELECT file_path FROM symbols WHERE fqn = ?", (".".join(parts[:-1]),))
                    row = cursor.fetchone()
                target_file = row[0] if row else ""

            is_common = is_class_method and short_name in self.COMMON_METHOD_NAMES
            query_limit = 200 if is_common else max_k * 4

            cursor.execute(
                """
                SELECT s.fqn, s.file_path, e.line_number, COALESCE(e.snippet, '')
                FROM edges e
                JOIN symbols s ON e.caller_fqn = s.fqn
                WHERE e.callee_name = ? OR e.callee_name = ? OR e.callee_name LIKE ?
                ORDER BY CASE WHEN s.file_path LIKE 'tests/%' THEN 2 ELSE 1 END, s.fqn ASC
                LIMIT ?
                """,
                (target_fqn, short_name, f"%.{short_name}", query_limit),
            )
            raw_rows = cursor.fetchall()

            if not is_common:
                deduped: list[tuple[str, str, int]] = []
                seen: set[tuple[str, str]] = set()
                for r in raw_rows:
                    key = (r[0], r[1])
                    if key not in seen:
                        seen.add(key)
                        deduped.append((r[0], r[1], r[2]))
                        if len(deduped) >= max_k:
                            break
                return deduped

            filtered: list[tuple[str, str, int]] = []
            seen_callers: set[tuple[str, str]] = set()

            for r in raw_rows:
                caller_fqn, caller_file, line_no, snippet = r
                snip_strip = snippet.strip()

                if any(snip_strip.startswith(prefix) for prefix in self.BUILTIN_PREFIXES):
                    continue

                if caller_file != target_file:
                    cursor.execute(
                        """
                        SELECT 1 FROM module_imports 
                        WHERE source_file = ? AND (imported_name = ? OR imported_module LIKE ?)
                        """,
                        (caller_file, parent_class, f"%{parent_class}%"),
                    )
                    if not cursor.fetchone() and (parent_class is None or parent_class not in snippet):
                        continue
                else:
                    if snip_strip.startswith(("metadata.", "values.", "option_audit.")):
                        continue

                key = (caller_fqn, caller_file)
                if key not in seen_callers:
                    seen_callers.add(key)
                    filtered.append((caller_fqn, caller_file, line_no))
                    if len(filtered) >= max_k:
                        break

            return filtered

    def get_callees(self, caller_fqn: str, max_k: int = 12) -> List[str]:
        """Returns direct callees invoked by caller_fqn."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT callee_name FROM edges WHERE caller_fqn = ? LIMIT ?",
                (caller_fqn, max_k),
            )
            return [r[0] for r in cursor.fetchall()]

    def compute_b2_closure(self, target_fqn: str) -> Dict[str, Any]:
        """Computes 2-hop closure B_2(s) and Unknown Cut Set U(s)."""
        visited: Set[str] = {target_fqn}
        nodes: Set[str] = set()
        unknown_cut_set: Dict[str, List[str]] = {}

        # 1-hop upstream and downstream
        hop1_callers = {r[0] for r in self.get_callers(target_fqn, max_k=50)}
        hop1_callees = set(self.get_callees(target_fqn, max_k=50))
        frontier = (hop1_callers | hop1_callees) - visited
        nodes.update(frontier)
        visited.update(frontier)

        # 2-hop traversal
        hop2_nodes: Set[str] = set()
        for node in frontier:
            up = {r[0] for r in self.get_callers(node, max_k=20)}
            dn = set(self.get_callees(node, max_k=20))
            hop2_nodes.update((up | dn) - visited)

        nodes.update(hop2_nodes)

        # Check Unknown Cut Set across all nodes in B2(s) U {target}
        all_nodes = nodes | {target_fqn}
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for n in all_nodes:
                cursor.execute("SELECT dynamic_calls FROM symbols WHERE fqn = ?", (n,))
                row = cursor.fetchone()
                if row and row[0]:
                    dyn_calls = json.loads(row[0])
                    if dyn_calls:
                        unknown_cut_set[n] = dyn_calls

        return {
            "target": target_fqn,
            "b2_nodes": sorted(list(nodes)),
            "b2_size": len(nodes),
            "unknown_cut_set": unknown_cut_set,
        }

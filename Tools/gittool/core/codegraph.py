"""GitTool v4 CodeGraph: Blob-OID Keyed AST Caching & Early Cutoff Graph Engine.

Implements Pillar 2 of Agron's Architectural Specification:
- SQLite WAL database at .git/gittool/index.sqlite.
- Permanent intra-file AST caching keyed by (blob_oid, parser_ver).
- Early Cutoff via iface_hash: skips global edge re-traversal if signatures are unchanged.
- Epistemic confidence stratification: exact, inferred, heuristic, dynamic.
- Dual static & empirical test fixture mapping.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from gittool.platform_compat import iter_project_files


PARSER_VERSION = 1


@dataclass
class ExtractedSymbol:
    qualname: str
    kind: str  # 'function', 'method', 'class', 'attribute'
    b0: int
    b1: int
    sig_hash: str
    body_hash: str
    line: int
    end_line: int
    signature_str: str
    docstring: Optional[str] = None
    decorators: List[str] = None
    calls: List[str] = None


@dataclass
class BlobFacts:
    blob_oid: str
    parser_ver: int
    iface_hash: str
    symbols: List[ExtractedSymbol]
    imports: List[Dict[str, Any]]


class ASTSymbolExtractor(ast.NodeVisitor):
    """Zero-dependency stdlib AST visitor extracting exact UTF-8 byte spans and hashes."""

    def __init__(self, src_bytes: bytes):
        self.src_bytes = src_bytes
        self.symbols: List[ExtractedSymbol] = []
        self.imports: List[Dict[str, Any]] = []
        self.current_class: Optional[str] = None

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append({"name": alias.name, "asname": alias.asname or alias.name, "from": None})
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        for alias in node.names:
            self.imports.append({"name": alias.name, "asname": alias.asname or alias.name, "from": mod})
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        prev_class = self.current_class
        self.current_class = f"{prev_class}.{node.name}" if prev_class else node.name

        # Byte span
        b0, b1 = self._get_node_byte_span(node)
        body_hash = self._hash_body(node.body)
        sig_str = f"class {node.name}"
        if node.bases:
            bases_str = ", ".join(ast.unparse(b) for b in node.bases)
            sig_str += f"({bases_str})"
        sig_hash = hashlib.sha256(sig_str.encode("utf-8")).hexdigest()[:16]

        self.symbols.append(
            ExtractedSymbol(
                qualname=self.current_class,
                kind="class",
                b0=b0,
                b1=b1,
                sig_hash=sig_hash,
                body_hash=body_hash,
                line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno),
                signature_str=sig_str,
                docstring=ast.get_docstring(node),
                decorators=[ast.unparse(d) for d in node.decorator_list],
                calls=[],
            )
        )

        self.generic_visit(node)
        self.current_class = prev_class

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._handle_function(node, is_async=False)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._handle_function(node, is_async=True)

    def _handle_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef, is_async: bool) -> None:
        qualname = f"{self.current_class}.{node.name}" if self.current_class else node.name
        kind = "method" if self.current_class else "function"

        b0, b1 = self._get_node_byte_span(node)
        body_hash = self._hash_body(node.body)

        # Signature representation
        sig_node = ast.FunctionDef(
            name=node.name,
            args=node.args,
            returns=node.returns,
            decorator_list=[],
            body=[ast.Pass()],
        )
        ast.copy_location(sig_node, node)
        ast.fix_missing_locations(sig_node)
        sig_str = ast.unparse(sig_node).split("\n")[0].strip()
        if sig_str.endswith(":"):
            sig_str = sig_str[:-1].strip()
        if is_async and not sig_str.startswith("async "):
            sig_str = f"async {sig_str}"

        sig_hash = hashlib.sha256(sig_str.encode("utf-8")).hexdigest()[:16]

        # Extract local call sites
        call_visitor = CallCollector()
        for stmt in node.body:
            call_visitor.visit(stmt)

        self.symbols.append(
            ExtractedSymbol(
                qualname=qualname,
                kind=kind,
                b0=b0,
                b1=b1,
                sig_hash=sig_hash,
                body_hash=body_hash,
                line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno),
                signature_str=sig_str,
                docstring=ast.get_docstring(node),
                decorators=[ast.unparse(d) for d in node.decorator_list],
                calls=list(call_visitor.calls),
            )
        )
        self.generic_visit(node)

    def _get_node_byte_span(self, node: ast.AST) -> Tuple[int, int]:
        # Convert 1-indexed lineno and 0-indexed col_offset to byte offset
        lines = self.src_bytes.split(b"\n")
        # Line offset cumulative
        line_starts = [0]
        for l in lines:
            line_starts.append(line_starts[-1] + len(l) + 1)

        start_line = max(1, node.lineno)
        start_col = getattr(node, "col_offset", 0)
        b0 = line_starts[start_line - 1] + start_col

        end_line = getattr(node, "end_lineno", start_line)
        end_col = getattr(node, "end_col_offset", 0)
        b1 = line_starts[end_line - 1] + end_col
        return b0, b1

    def _hash_body(self, body: List[ast.stmt]) -> str:
        dumped = "".join(ast.dump(stmt, include_attributes=False) for stmt in body)
        return hashlib.sha256(dumped.encode("utf-8")).hexdigest()[:16]


class CallCollector(ast.NodeVisitor):
    def __init__(self):
        self.calls: Set[str] = set()

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            self.calls.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            self.calls.add(node.func.attr)
        self.generic_visit(node)


class CodeGraph:
    """Persistent blob-keyed SQLite graph with iface_hash early cutoff."""

    def __init__(self, repo_root: Optional[str] = None, db_path: Optional[str] = None):
        if repo_root is not None and (repo_root.endswith(".sqlite") or repo_root.endswith(".db") or "/.git/" in repo_root):
            if os.path.isfile(repo_root) or repo_root.endswith(".sqlite") or repo_root.endswith(".db"):
                db_path = repo_root
                abs_db_path = os.path.abspath(db_path)
                if os.path.basename(os.path.dirname(os.path.dirname(abs_db_path))) == ".git":
                    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(abs_db_path)))
                elif os.path.basename(os.path.dirname(abs_db_path)) == ".gittool":
                    repo_root = os.path.dirname(os.path.dirname(abs_db_path))
                else:
                    repo_root = os.path.dirname(abs_db_path)

        self.git_available = False
        if repo_root is None:
            try:
                raw_root = subprocess.check_output(
                    ["git", "rev-parse", "--show-toplevel"],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()
                self.repo_root = os.path.realpath(raw_root)
                self.git_available = True
            except (OSError, subprocess.CalledProcessError):
                # GitTool can operate in a workspace whose .git directory is
                # only the GitTool state store.  Use the caller's cwd rather
                # than manufacturing a Git repository or pretending that a
                # synthetic tree is a real Git object.
                self.repo_root = os.path.realpath(os.getcwd())
        else:
            self.repo_root = os.path.realpath(repo_root)
            self.git_available = self._probe_git_repository()

        if db_path is None:
            git_dir = self._resolve_git_dir()
            if self.git_available or os.path.isdir(os.path.join(self.repo_root, ".git", "gittool")):
                db_dir = os.path.join(git_dir, "gittool")
            else:
                db_dir = os.path.join(self.repo_root, ".gittool")
            os.makedirs(db_dir, exist_ok=True)
            self.db_path = os.path.join(db_dir, "index.sqlite")
        else:
            self.db_path = db_path
            db_parent = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(db_parent, exist_ok=True)

        self._init_db()

    def _probe_git_repository(self) -> bool:
        """Return whether *repo_root* has a usable standard Git database."""
        try:
            subprocess.check_output(
                ["git", "-C", self.repo_root, "rev-parse", "--git-dir"],
                text=True,
                stderr=subprocess.PIPE,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            _ = exc
            return False
        return True

    def _resolve_git_dir(self) -> str:
        """Resolve the graph state directory without requiring standard Git."""
        if self.git_available:
            raw_git_dir = subprocess.check_output(
                ["git", "-C", self.repo_root, "rev-parse", "--git-dir"],
                text=True,
                stderr=subprocess.PIPE,
            ).strip()
            if not os.path.isabs(raw_git_dir):
                raw_git_dir = os.path.realpath(os.path.join(self.repo_root, raw_git_dir))
            return raw_git_dir

        custom_gittool = os.path.join(self.repo_root, ".git", "gittool")
        if os.path.isdir(custom_gittool):
            return os.path.dirname(custom_gittool)

        # A standalone .gittool directory is also supported for workspaces
        # that have no .git entry at all.  It is only a cache location; no Git
        # objects, refs, or index are created by this fallback.
        return os.path.join(self.repo_root, ".gittool")

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._get_connection() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS files (
                oid TEXT PRIMARY KEY,
                parser_ver INTEGER NOT NULL,
                iface_hash TEXT NOT NULL,
                facts BLOB NOT NULL
            );

            CREATE TABLE IF NOT EXISTS paths (
                layer TEXT NOT NULL,
                path TEXT NOT NULL,
                oid TEXT NOT NULL,
                PRIMARY KEY (layer, path)
            );

            CREATE TABLE IF NOT EXISTS symbols (
                id INTEGER PRIMARY KEY,
                qualname TEXT NOT NULL,
                kind TEXT NOT NULL,
                oid TEXT NOT NULL,
                b0 INTEGER NOT NULL,
                b1 INTEGER NOT NULL,
                sig_hash TEXT NOT NULL,
                body_hash TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS edges (
                src INTEGER NOT NULL,
                dst INTEGER NOT NULL,
                kind TEXT NOT NULL,
                conf TEXT NOT NULL,
                line INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tests (
                test_id TEXT NOT NULL,
                symbol INTEGER NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY (test_id, symbol)
            );

            CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst, kind);
            CREATE INDEX IF NOT EXISTS idx_symbols_qn ON symbols(qualname);
            CREATE INDEX IF NOT EXISTS idx_symbols_oid ON symbols(oid);
            """)

    def parse_source_bytes(self, src_bytes: bytes, blob_oid: str) -> BlobFacts:
        """Parses Python source bytes into BlobFacts and computes iface_hash."""
        tree = ast.parse(src_bytes)
        extractor = ASTSymbolExtractor(src_bytes)
        extractor.visit(tree)

        # Compute iface_hash over exported symbols, signatures, and imports
        sig_data = [s.signature_str for s in extractor.symbols]
        import_data = [f"{i.get('from')}.{i['name']}" for i in extractor.imports]
        composite_iface = "|".join(sorted(sig_data) + sorted(import_data))
        iface_hash = hashlib.sha256(composite_iface.encode("utf-8")).hexdigest()[:16]

        return BlobFacts(
            blob_oid=blob_oid,
            parser_ver=PARSER_VERSION,
            iface_hash=iface_hash,
            symbols=extractor.symbols,
            imports=extractor.imports,
        )

    def index_blob(self, blob_oid: str, src_bytes: bytes) -> Tuple[BlobFacts, bool]:
        """Indexes a blob if not already in files table. Returns (facts, iface_changed)."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT iface_hash, facts FROM files WHERE oid = ? AND parser_ver = ?", (blob_oid, PARSER_VERSION))
            row = cur.fetchone()
            if row:
                facts_dict = json.loads(zlib.decompress(row["facts"]).decode("utf-8"))
                symbols = [ExtractedSymbol(**s) for s in facts_dict["symbols"]]
                facts = BlobFacts(
                    blob_oid=blob_oid,
                    parser_ver=PARSER_VERSION,
                    iface_hash=row["iface_hash"],
                    symbols=symbols,
                    imports=facts_dict.get("imports", []),
                )
                return facts, False

            # Cold parse
            facts = self.parse_source_bytes(src_bytes, blob_oid)
            facts_payload = {
                "symbols": [asdict(s) for s in facts.symbols],
                "imports": facts.imports,
            }
            compressed_facts = zlib.compress(json.dumps(facts_payload).encode("utf-8"))

            cur.execute(
                "INSERT OR REPLACE INTO files (oid, parser_ver, iface_hash, facts) VALUES (?, ?, ?, ?)",
                (blob_oid, PARSER_VERSION, facts.iface_hash, compressed_facts),
            )

            # Insert symbols
            for sym in facts.symbols:
                cur.execute(
                    """INSERT INTO symbols (qualname, kind, oid, b0, b1, sig_hash, body_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (sym.qualname, sym.kind, blob_oid, sym.b0, sym.b1, sym.sig_hash, sym.body_hash),
                )
            conn.commit()
            return facts, True

    def resolve_symbol(self, qualname: str) -> Optional[Dict[str, Any]]:
        """Resolves symbol metadata and facts by qualname."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM symbols WHERE qualname = ? ORDER BY id DESC LIMIT 1", (qualname,))
            row = cur.fetchone()
            if not row:
                # Try suffix search (e.g. 'compute_fee' for 'billing.fees.compute_fee')
                cur.execute("SELECT * FROM symbols WHERE qualname LIKE ? ORDER BY id DESC LIMIT 1", (f"%.{qualname}",))
                row = cur.fetchone()
            if not row:
                return None
            sym = dict(row)

            # Retrieve file facts
            cur.execute("SELECT facts FROM files WHERE oid = ?", (sym["oid"],))
            frow = cur.fetchone()
            if frow:
                facts_dict = json.loads(zlib.decompress(frow["facts"]).decode("utf-8"))
                for s in facts_dict["symbols"]:
                    if s["qualname"] == sym["qualname"]:
                        sym.update(s)
                        break

            # Find path
            cur.execute("SELECT path FROM paths WHERE oid = ? LIMIT 1", (sym["oid"],))
            prow = cur.fetchone()
            sym["path"] = prow["path"] if prow else ""
            return sym

    def index_file(self, file_path: str, layer: str = "worktree") -> Optional[BlobFacts]:
        """Indexes a file directly from the filesystem into the graph."""
        if not os.path.exists(file_path):
            return None
        with open(file_path, "rb") as f:
            content = f.read()
        header = f"blob {len(content)}\0".encode("utf-8")
        blob_oid = hashlib.sha1(header + content).hexdigest()
        facts, _ = self.index_blob(blob_oid, content)

        rel_path = os.path.relpath(file_path, self.repo_root)
        with self._get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO paths (layer, path, oid) VALUES (?, ?, ?)",
                (layer, rel_path, blob_oid),
            )
            conn.commit()
        return facts

    def get_symbols_in_file(self, file_path: str) -> List[ExtractedSymbol]:
        """Indexes or reads file and returns all ExtractedSymbols."""
        facts = self.index_file(file_path)
        return facts.symbols if facts else []

    def sync_tree(self, tree_oid: str, layer: str = "base") -> Dict[str, Any]:
        """Indexes all Python files in a Git tree OID into the graph incrementally."""
        try:
            ls_tree = subprocess.check_output(
                ["git", "-C", self.repo_root, "ls-tree", "-r", "-z", tree_oid],
                text=False,
                stderr=subprocess.PIPE,
            )
        except (OSError, subprocess.CalledProcessError):
            if self.git_available:
                raise
            return self._sync_worktree(layer)

        entries = ls_tree.split(b"\x00")
        indexed_count = 0
        skipped_count = 0
        path_entries = []
        blobs_to_index = []

        for entry in entries:
            if not entry:
                continue
            # Format: <mode> <type> <oid>\t<path>
            parts = entry.split(b"\t", 1)
            if len(parts) != 2:
                continue
            meta, path_bytes = parts
            path_str = path_bytes.decode("utf-8")
            if not path_str.endswith(".py"):
                continue

            mode, typ, blob_oid = meta.decode("utf-8").split(" ", 2)
            path_entries.append((layer, path_str, blob_oid))

        # Check which blobs need indexing
        with self._get_connection() as conn:
            cur = conn.cursor()
            for l, p, b_oid in path_entries:
                cur.execute("SELECT 1 FROM files WHERE oid = ? AND parser_ver = ?", (b_oid, PARSER_VERSION))
                if not cur.fetchone():
                    blobs_to_index.append(b_oid)
                else:
                    skipped_count += 1

        # Index missing blobs outside any open transaction
        for b_oid in blobs_to_index:
            blob_content = subprocess.check_output(
                ["git", "-C", self.repo_root, "cat-file", "blob", b_oid]
            )
            self.index_blob(b_oid, blob_content)
            indexed_count += 1

        # Update paths in a clean transaction
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM paths WHERE layer = ?", (layer,))
            cur.executemany("INSERT INTO paths (layer, path, oid) VALUES (?, ?, ?)", path_entries)
            conn.commit()

        return {
            "tree_oid": tree_oid,
            "layer": layer,
            "indexed_count": indexed_count,
            "skipped_count": skipped_count,
        }

    def _sync_worktree(self, layer: str) -> Dict[str, Any]:
        """Index the eligible local Python tree for a custom GitTool workspace.

        This is intentionally a worktree snapshot, not a fabricated Git tree:
        object-backed operations remain unavailable until a real Git database
        is present, while read-only context queries can still be grounded in
        the files that actually exist on disk.
        """
        path_entries: list[tuple[str, str, str]] = []
        indexed_count = 0
        skipped_count = 0

        for rel_path, absolute_path in iter_project_files(self.repo_root, all_files=False):
            with open(absolute_path, "rb") as handle:
                content = handle.read()
            header = f"blob {len(content)}\0".encode("utf-8")
            blob_oid = hashlib.sha1(header + content).hexdigest()
            _, changed = self.index_blob(blob_oid, content)
            indexed_count += int(changed)
            skipped_count += int(not changed)
            path_entries.append((layer, rel_path, blob_oid))

        with self._get_connection() as conn:
            conn.execute("DELETE FROM paths WHERE layer = ?", (layer,))
            conn.executemany(
                "INSERT OR REPLACE INTO paths (layer, path, oid) VALUES (?, ?, ?)",
                path_entries,
            )
            conn.commit()

        return {
            "tree_oid": "WORKTREE",
            "layer": layer,
            "indexed_count": indexed_count,
            "skipped_count": skipped_count,
        }

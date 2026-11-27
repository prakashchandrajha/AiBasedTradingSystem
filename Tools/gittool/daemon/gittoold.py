"""Out-of-process daemon (gittoold) managing transactions, AST graph, and Ed25519 signing over Unix domain sockets.

Implements Section 2 of Agron's Architectural Specification:
- Sub-50ms query responses over length-prefixed/JSON Unix domain socket (.git/gittool/sock).
- Coordinates TxManager, CodeGraph, Slicer, TraceRunner, and Attestor.
- Privilege-separated out-of-process architecture.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, Optional, Tuple

from gittool.daemon.crypto import Ed25519AttestationEngine, try_mlockall
from gittool.gates.witness_machine import WitnessMachine, WitnessState
from gittool.core.tx import (
    TxManager,
    TxError,
    ConflictError,
    IntegrityError,
    EXIT_OK,
    EXIT_CONFLICT,
    EXIT_INTEGRITY,
)

logger = logging.getLogger("GitToold")


def get_default_socket_path() -> str:
    """Returns canonical socket path: /run/gittool/attest.sock or user fallback ~/.gittool/attest.sock."""
    run_dir = "/run/gittool"
    if os.path.exists(run_dir) and os.access(run_dir, os.W_OK):
        return os.path.join(run_dir, "attest.sock")
    fallback_dir = os.path.expanduser("~/.gittool")
    os.makedirs(fallback_dir, exist_ok=True)
    return os.path.join(fallback_dir, "attest.sock")


def get_repo_socket_path(repo_root: Optional[str] = None) -> str:
    """Returns per-repository socket path at .git/gittool/sock."""
    if not repo_root:
        return get_default_socket_path()
    try:
        git_dir = subprocess.check_output(
            ["git", "-C", repo_root, "rev-parse", "--git-dir"],
            text=True,
            stderr=subprocess.PIPE,
        ).strip()
        if not os.path.isabs(git_dir):
            git_dir = os.path.realpath(os.path.join(repo_root, git_dir))
        return os.path.join(git_dir, "gittool", "sock")
    except Exception:
        return os.path.join(repo_root, ".git", "gittool", "sock")


class GittoolDaemon:
    """Unix Domain Socket server providing resident services for gittool."""

    def __init__(
        self,
        socket_path: Optional[str] = None,
        key_path: Optional[str] = None,
        repo_root: Optional[str] = None,
    ) -> None:
        self.repo_root = os.path.realpath(repo_root) if repo_root else None
        self.socket_path = socket_path or (
            get_repo_socket_path(self.repo_root) if self.repo_root else get_default_socket_path()
        )
        self.key_path = key_path or os.path.expanduser("~/.gittool/attest_ed25519.key")
        self.engine = Ed25519AttestationEngine(private_key_path=self.key_path)
        self.tx_mgr = None
        self.tx_unavailable_reason = "Daemon not configured with repository root"
        if self.repo_root:
            try:
                self.tx_mgr = TxManager(repo_root=self.repo_root)
            except (OSError, subprocess.SubprocessError, TxError) as exc:
                # Attestation and witness queries do not require a standard
                # Git object database.  Keep those services available in a
                # custom GitTool workspace, while transaction commands fail
                # closed with an explicit capability error.
                self.tx_unavailable_reason = (
                    "Transactions require a standard Git repository with an object database"
                )
                logger.info("Git transactions unavailable for %s: %s", self.repo_root, exc)
        self.server: Optional[asyncio.AbstractServer] = None
        self._client_tasks: set[asyncio.Task[Any]] = set()
        self._mlock_active = try_mlockall()

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        current_task = asyncio.current_task()
        if current_task is not None:
            self._client_tasks.add(current_task)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                cmd_data = json.loads(line.decode("utf-8"))
                cmd = cmd_data.get("cmd")
                resp: Dict[str, Any] = {"status": "ok"}

                if cmd == "ping":
                    resp["version"] = "v4"
                    resp["mlock_active"] = self._mlock_active
                    resp["repo_root"] = self.repo_root

                # Transaction operations
                elif cmd == "tx_begin":
                    if not self.tx_mgr:
                        resp = {"status": "error", "error": self.tx_unavailable_reason}
                    else:
                        backend = cmd_data.get("backend", "worktree")
                        sparse = cmd_data.get("sparse")
                        sandbox = cmd_data.get("sandbox", False)
                        info = self.tx_mgr.begin(backend=backend, sparse=sparse, sandbox=sandbox)
                        resp["data"] = {
                            "tx_id": info.tx_id,
                            "base_tree": info.base_tree,
                            "base_commit": info.base_commit,
                            "shadow_worktree": info.shadow_worktree,
                            "status": info.status,
                        }

                elif cmd == "tx_checkpoint":
                    if not self.tx_mgr:
                        resp = {"status": "error", "error": self.tx_unavailable_reason}
                    else:
                        tx_id = cmd_data.get("tx_id")
                        label = cmd_data.get("label")
                        cp = self.tx_mgr.checkpoint(tx_id, label)
                        resp["data"] = {"checkpoint_commit": cp, "label": label}

                elif cmd == "tx_rollback":
                    if not self.tx_mgr:
                        resp = {"status": "error", "error": self.tx_unavailable_reason}
                    else:
                        tx_id = cmd_data.get("tx_id")
                        to_target = cmd_data.get("to_target", "base")
                        target_commit = self.tx_mgr.rollback(tx_id, to_target=to_target)
                        resp["data"] = {"target": to_target, "commit": target_commit}

                elif cmd == "tx_commit":
                    if not self.tx_mgr:
                        resp = {"status": "error", "error": self.tx_unavailable_reason}
                    else:
                        tx_id = cmd_data.get("tx_id")
                        mode = cmd_data.get("mode", "worktree")
                        msg = cmd_data.get("message")
                        try:
                            res = self.tx_mgr.commit(tx_id, mode=mode, message=msg)
                            resp["data"] = res
                        except ConflictError as e:
                            resp = {
                                "status": "conflict",
                                "error": str(e),
                                "conflicting_files": e.conflicting_files,
                                "code": EXIT_CONFLICT,
                            }
                        except IntegrityError as e:
                            resp = {
                                "status": "integrity_error",
                                "error": str(e),
                                "code": EXIT_INTEGRITY,
                            }

                elif cmd == "tx_recover":
                    if not self.tx_mgr:
                        resp = {"status": "error", "error": self.tx_unavailable_reason}
                    else:
                        tx_id = cmd_data.get("tx_id")
                        res = self.tx_mgr.recover(tx_id)
                        resp["data"] = res

                # Cryptographic attestation
                elif cmd == "sign":
                    tree_sha = cmd_data.get("commit_tree_sha", "")
                    parent_sha = cmd_data.get("parent_sha", "")
                    nonce = cmd_data.get("session_nonce", "")
                    merkle_root = cmd_data.get("events_merkle_root", "")
                    sig = self.engine.sign_attestation(
                        commit_tree_sha=tree_sha,
                        parent_sha=parent_sha,
                        session_nonce=nonce,
                        events_merkle_root=merkle_root,
                    )
                    resp["signature"] = sig

                elif cmd == "verify":
                    sig = cmd_data.get("signature", "")
                    tree_sha = cmd_data.get("commit_tree_sha", "")
                    parent_sha = cmd_data.get("parent_sha", "")
                    nonce = cmd_data.get("session_nonce", "")
                    merkle_root = cmd_data.get("events_merkle_root", "")
                    valid = self.engine.verify_attestation(
                        signature_hex=sig,
                        commit_tree_sha=tree_sha,
                        parent_sha=parent_sha,
                        session_nonce=nonce,
                        events_merkle_root=merkle_root,
                    )
                    resp["valid"] = valid

                elif cmd == "witness_machine":
                    symbol_id = cmd_data.get("symbol_lineage_id", "unknown")
                    regressed_count = cmd_data.get("regressed_count", 2)
                    machine = WitnessMachine(symbol_id, regressed_count=regressed_count)
                    resp["current_state"] = machine.current_state.value
                    resp["regressed_count"] = machine.regressed_count

                else:
                    resp = {"status": "error", "error": f"Unknown command: {cmd}"}

                writer.write(json.dumps(resp).encode("utf-8") + b"\n")
                await writer.drain()
        except Exception as exc:
            err_resp = {"status": "error", "error": str(exc)}
            try:
                writer.write(json.dumps(err_resp).encode("utf-8") + b"\n")
                await writer.drain()
            except (OSError, ConnectionResetError) as write_err:
                logger.debug("Failed to write error response: %s", write_err)
        finally:
            if current_task is not None:
                self._client_tasks.discard(current_task)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError) as exc:
                logger.debug("Failed to close daemon client socket: %s", exc)

    async def start(self) -> None:
        socket_dir = os.path.dirname(self.socket_path)
        os.makedirs(socket_dir, exist_ok=True)
        Path(self.socket_path).unlink(missing_ok=True)

        self.server = await asyncio.start_unix_server(
            self.handle_client,
            path=self.socket_path,
        )
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError as exc:
            logger.debug("Failed to chmod socket: %s", exc)

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        current_task = asyncio.current_task()
        client_tasks = [
            task for task in self._client_tasks
            if task is not current_task and not task.done()
        ]
        for task in client_tasks:
            task.cancel()
        if client_tasks:
            await asyncio.gather(*client_tasks, return_exceptions=True)
        self._client_tasks.clear()
        Path(self.socket_path).unlink(missing_ok=True)


class GittoolDaemonClient:
    """Client for interacting with the out-of-process gittool daemon."""

    def __init__(self, socket_path: Optional[str] = None, repo_root: Optional[str] = None) -> None:
        self.repo_root = repo_root
        self.socket_path = socket_path or get_repo_socket_path(repo_root)

    def is_available(self) -> bool:
        if not os.path.exists(self.socket_path):
            return False
        try:
            res = self.ping()
            return res.get("status") == "ok"
        except (OSError, json.JSONDecodeError, RuntimeError) as exc:
            logger.debug("Daemon is_available ping failed: %s", exc)
            return False

    def _send_request_sync(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        import socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(self.socket_path)
            s.sendall(json.dumps(payload).encode("utf-8") + b"\n")
            with s.makefile("r", encoding="utf-8") as f:
                line = f.readline()
                if not line:
                    return {"status": "error", "error": "Daemon closed connection without response"}
                return json.loads(line)

    def ping(self) -> Dict[str, Any]:
        return self._send_request_sync({"cmd": "ping"})

    def tx_begin(self, backend: str = "worktree", sparse: Optional[list] = None, sandbox: bool = False) -> Dict[str, Any]:
        return self._send_request_sync({"cmd": "tx_begin", "backend": backend, "sparse": sparse, "sandbox": sandbox})

    def tx_checkpoint(self, tx_id: str, label: str) -> Dict[str, Any]:
        return self._send_request_sync({"cmd": "tx_checkpoint", "tx_id": tx_id, "label": label})

    def tx_rollback(self, tx_id: str, to_target: str = "base") -> Dict[str, Any]:
        return self._send_request_sync({"cmd": "tx_rollback", "tx_id": tx_id, "to_target": to_target})

    def tx_commit(self, tx_id: str, mode: str = "worktree", message: Optional[str] = None) -> Dict[str, Any]:
        return self._send_request_sync({"cmd": "tx_commit", "tx_id": tx_id, "mode": mode, "message": message})

    def tx_recover(self, tx_id: str) -> Dict[str, Any]:
        return self._send_request_sync({"cmd": "tx_recover", "tx_id": tx_id})

    def sign_attestation(
        self,
        commit_tree_sha: str,
        parent_sha: str,
        session_nonce: str,
        events_merkle_root: str,
    ) -> str:
        req = {
            "cmd": "sign",
            "commit_tree_sha": commit_tree_sha,
            "parent_sha": parent_sha,
            "session_nonce": session_nonce,
            "events_merkle_root": events_merkle_root,
        }
        res = self._send_request_sync(req)
        if res.get("status") != "ok":
            raise RuntimeError(f"Daemon signing failed: {res.get('error')}")
        return res["signature"]

    def verify_attestation(
        self,
        signature: str,
        commit_tree_sha: str,
        parent_sha: str,
        session_nonce: str,
        events_merkle_root: str,
    ) -> bool:
        req = {
            "cmd": "verify",
            "signature": signature,
            "commit_tree_sha": commit_tree_sha,
            "parent_sha": parent_sha,
            "session_nonce": session_nonce,
            "events_merkle_root": events_merkle_root,
        }
        res = self._send_request_sync(req)
        return bool(res.get("valid", False))


def main() -> None:
    parser = argparse.ArgumentParser(description="gittoold — Resident Anti-Regression Daemon")
    parser.add_argument("--project", default=None, help="Path to Git repository root")
    parser.add_argument("--socket", default=None, help="Custom Unix domain socket path")
    args = parser.parse_args()

    daemon = GittoolDaemon(socket_path=args.socket, repo_root=args.project)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(daemon.start())
        print(f"🔒 gittoold listening on {daemon.socket_path}")
        sys.stdout.flush()
        loop.run_forever()
    except KeyboardInterrupt:
        logger.info("gittoold stopped by SIGINT")
    finally:
        loop.run_until_complete(daemon.stop())
        loop.close()


if __name__ == "__main__":
    main()

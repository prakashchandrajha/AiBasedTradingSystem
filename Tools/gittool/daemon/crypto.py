"""Ed25519 signing, verification, and memory locking (mlockall) for out-of-process attestation."""

from __future__ import annotations

import ctypes
import logging
import os
from typing import Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

logger = logging.getLogger("GitToolCrypto")

# Constants for mlockall
MCL_CURRENT = 1
MCL_FUTURE = 2


def try_mlockall() -> bool:
    """Attempts to lock process memory using mlockall(MCL_CURRENT | MCL_FUTURE) to prevent paging to swap."""
    try:
        libc = ctypes.CDLL(None)
        res = libc.mlockall(MCL_CURRENT | MCL_FUTURE)
        return res == 0
    except (OSError, AttributeError) as exc:
        logger.debug("mlockall failed or unavailable: %s", exc)
        return False


class Ed25519AttestationEngine:
    """Manages Ed25519 signing and verification of institutional Git commit attestations."""

    def __init__(self, private_key_path: Optional[str] = None) -> None:
        self.private_key_path = private_key_path
        self._private_key: Optional[ed25519.Ed25519PrivateKey] = None
        self._public_key: Optional[ed25519.Ed25519PublicKey] = None
        self._load_or_generate_key()

    def _load_or_generate_key(self) -> None:
        if self.private_key_path and os.path.exists(self.private_key_path):
            with open(self.private_key_path, "rb") as f:
                self._private_key = serialization.load_pem_private_key(f.read(), password=None)  # type: ignore
        else:
            self._private_key = ed25519.Ed25519PrivateKey.generate()
            if self.private_key_path:
                os.makedirs(os.path.dirname(self.private_key_path), exist_ok=True)
                pem = self._private_key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
                with open(self.private_key_path, "wb") as f:
                    f.write(pem)
                try:
                    os.chmod(self.private_key_path, 0o400)
                except OSError as exc:
                    logger.debug("chmod 0400 failed on private key: %s", exc)

        self._public_key = self._private_key.public_key()

    def format_attestation_payload(
        self,
        commit_tree_sha: str,
        parent_sha: str,
        session_nonce: str,
        events_merkle_root: str,
    ) -> bytes:
        """Constructs canonical attestation payload bytes."""
        msg = f"{commit_tree_sha}:{parent_sha}:{session_nonce}:{events_merkle_root}"
        return msg.encode("utf-8")

    def sign_attestation(
        self,
        commit_tree_sha: str,
        parent_sha: str,
        session_nonce: str,
        events_merkle_root: str,
    ) -> str:
        """Generates an Ed25519 signature over the canonical attestation tuple."""
        assert self._private_key is not None
        payload = self.format_attestation_payload(
            commit_tree_sha, parent_sha, session_nonce, events_merkle_root
        )
        sig_bytes = self._private_key.sign(payload)
        return sig_bytes.hex()

    def verify_attestation(
        self,
        signature_hex: str,
        commit_tree_sha: str,
        parent_sha: str,
        session_nonce: str,
        events_merkle_root: str,
    ) -> bool:
        """Verifies an Ed25519 attestation signature."""
        assert self._public_key is not None
        payload = self.format_attestation_payload(
            commit_tree_sha, parent_sha, session_nonce, events_merkle_root
        )
        try:
            sig_bytes = bytes.fromhex(signature_hex)
            self._public_key.verify(sig_bytes, payload)
            return True
        except (InvalidSignature, ValueError) as exc:
            logger.debug("Signature validation failed: %s", exc)
            return False

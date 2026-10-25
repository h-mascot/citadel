"""Credential-safe interfaces for Codex profile enrollment and storage.

Citadel never owns OAuth credentials.  This module intentionally contains only
opaque enrollment metadata and a storage abstraction whose backend receives
ciphertext, leaving key management and the actual app-server OAuth flow to the
platform that implements it.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import base64
import hashlib
import hmac
import secrets
import threading
from urllib.parse import urlsplit, urlunsplit
from typing import Any


class EnrollmentDisabled(RuntimeError):
    """Interactive enrollment is not enabled for this Citadel instance."""


class EnrollmentError(RuntimeError):
    """A bounded enrollment-state or callback validation failure."""


class SecretStoreError(RuntimeError):
    """A sanitized storage failure with no backend/cipher detail."""


class SecretStore(ABC):
    """Backend contract; implementations must store encrypted material only."""

    @abstractmethod
    def put(self, key: str, value: str | bytes) -> None:
        raise NotImplementedError

    @abstractmethod
    def get(self, key: str) -> str | bytes | None:
        raise NotImplementedError

    @abstractmethod
    def delete(self, key: str) -> None:
        raise NotImplementedError

    def revoke(self, key: str) -> None:
        self.delete(key)


class EncryptedSecretStore(SecretStore):
    """Ciphertext-only adapter around a keyring/secret backend.

    ``cipher`` is injected by the host and must provide ``encrypt`` and
    ``decrypt``.  This class never serializes values, logs them, or includes
    them in ``repr``; no plaintext persistence is provided as a fallback.
    """

    def __init__(self, backend: Any, *, cipher: Any) -> None:
        if backend is None or (
            not callable(getattr(backend, "__setitem__", None))
            and not callable(getattr(backend, "put", None))
            and not callable(getattr(backend, "set", None))
        ):
            raise TypeError("secret backend must support put or item assignment")
        if not callable(getattr(cipher, "encrypt", None)) or not callable(
            getattr(cipher, "decrypt", None)
        ):
            raise TypeError("cipher must provide encrypt and decrypt")
        self._backend = backend
        self._cipher = cipher
        self._lock = threading.RLock()

    def _write(self, key: str, value: Any) -> None:
        writer = getattr(self._backend, "put", None)
        if not callable(writer):
            writer = getattr(self._backend, "set", None)
        if callable(writer):
            writer(key, value)
        else:
            self._backend[key] = value

    def _read(self, key: str) -> Any:
        reader = getattr(self._backend, "get", None)
        if callable(reader):
            return reader(key)
        return self._backend.get(key)

    def _remove(self, key: str) -> None:
        remover = getattr(self._backend, "delete", None)
        if callable(remover):
            remover(key)
            return
        popper = getattr(self._backend, "pop", None)
        if callable(popper):
            popper(key, None)

    def put(self, key: str, value: str | bytes) -> None:
        if not isinstance(key, str) or not key or not isinstance(value, (str, bytes)):
            raise TypeError("secret key and value must be non-empty key and text/bytes")
        with self._lock:
            try:
                encrypted = self._cipher.encrypt(value)
            except Exception as error:
                raise SecretStoreError("encryption failed") from None
            if isinstance(encrypted, (str, bytes)):
                plaintext = value.encode("utf-8") if isinstance(value, str) else value
                encrypted_bytes = encrypted.encode("utf-8") if isinstance(encrypted, str) else encrypted
                if plaintext and plaintext in encrypted_bytes:
                    raise SecretStoreError("cipher returned plaintext")
                self._write(key, encrypted)
            else:
                raise TypeError("cipher.encrypt must return text or bytes")

    def get(self, key: str) -> str | bytes | None:
        if not isinstance(key, str) or not key:
            return None
        with self._lock:
            encrypted = self._read(key)
            if encrypted is None:
                return None
            try:
                return self._cipher.decrypt(encrypted)
            except Exception:
                raise SecretStoreError("decryption failed") from None

    def delete(self, key: str) -> None:
        if not isinstance(key, str) or not key:
            return
        with self._lock:
            self._remove(key)

    revoke = delete

    def __repr__(self) -> str:
        return "EncryptedSecretStore(<ciphertext-backend>)"


@dataclass(frozen=True, slots=True)
class AuthorizationRequest:
    state: str
    nonce: str
    code_challenge: str
    code_challenge_method: str = "S256"
    redirect_uri: str = ""


class EnrollmentState(str):
    DISABLED = "disabled"
    READY = "ready"
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"


class OAuthEnrollment:
    """Non-interactive PKCE/state/nonce interface.

    ``enabled`` defaults to false.  Even when explicitly enabled, this object
    only validates an authorization callback; it never opens a browser,
    performs a network request, or receives/stores an OAuth token.
    """

    def __init__(self, *, enabled: bool = False, random_bytes: Any = None) -> None:
        self.enabled = bool(enabled)
        self.state = EnrollmentState.READY if self.enabled else EnrollmentState.DISABLED
        self._random_bytes = random_bytes or secrets.token_bytes
        self._lock = threading.RLock()
        self._pending: dict[str, tuple[str, str, str]] = {}

    @staticmethod
    def _normalize_redirect_uri(redirect_uri: str) -> str:
        if not isinstance(redirect_uri, str):
            raise ValueError("redirect_uri must be an HTTPS URI")
        redirect_uri = redirect_uri.strip()
        parsed = urlsplit(redirect_uri)
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError("redirect_uri must be an HTTPS URI without userinfo/fragment")
        hostname = parsed.hostname.lower()
        port = parsed.port
        authority = hostname if port is None else f"{hostname}:{port}"
        path = parsed.path or "/"
        return urlunsplit(("https", authority, path, parsed.query, ""))

    def _token(self, size: int = 32) -> str:
        raw = self._random_bytes(size)
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            raise EnrollmentError("enrollment randomness unavailable")
        return base64.urlsafe_b64encode(bytes(raw)).decode("ascii").rstrip("=")

    def begin(self, redirect_uri: str, *, authorization_endpoint: str | None = None, client_id: str | None = None) -> AuthorizationRequest:
        if not self.enabled:
            raise EnrollmentDisabled("interactive enrollment is disabled")
        redirect_uri = self._normalize_redirect_uri(redirect_uri)
        with self._lock:
            state = self._token()
            nonce = self._token()
            verifier = self._token(48)
            challenge = base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode("ascii")).digest()
            ).decode("ascii").rstrip("=")
            self._pending[state] = (nonce, verifier, redirect_uri)
            self.state = EnrollmentState.STARTED
            return AuthorizationRequest(state, nonce, challenge, redirect_uri=redirect_uri)

    def complete(
        self,
        state: str,
        nonce: str,
        redirect_uri: str,
        code: str,
    ) -> bool:
        if not self.enabled:
            raise EnrollmentDisabled("interactive enrollment is disabled")
        if not all(isinstance(value, str) and value for value in (state, nonce, redirect_uri, code)):
            raise ValueError("callback state, nonce, redirect_uri, and code are required")
        normalized_redirect = self._normalize_redirect_uri(redirect_uri)
        with self._lock:
            pending = self._pending.get(state)
            if pending is None:
                self.state = EnrollmentState.FAILED
                raise ValueError("invalid or expired enrollment state")
            expected_nonce, _verifier, expected_redirect = pending
            if not hmac.compare_digest(nonce, expected_nonce) or not hmac.compare_digest(
                normalized_redirect, expected_redirect
            ):
                raise ValueError("enrollment callback binding mismatch")
            # Consume only after every callback binding has matched.  The
            # official app-server receives the opaque code handoff; Citadel
            # deliberately never exchanges or stores it.
            self._pending.pop(state, None)
            self.state = EnrollmentState.COMPLETED
            # Deliberately discard code/verifier.  Token exchange belongs to
            # the official Codex app-server, not Citadel.
            return True


def sanitize_operator_metadata(metadata: Any) -> dict[str, str]:
    """Keep only bounded non-secret operator labels."""

    if not isinstance(metadata, dict):
        return {}
    blocked = ("token", "secret", "cookie", "password", "oauth", "credential", "auth")
    result: dict[str, str] = {}
    for key, value in metadata.items():
        if not isinstance(key, str) or any(part in key.lower() for part in blocked):
            continue
        if isinstance(value, (str, int, float, bool)):
            result[key[:64]] = str(value)[:128]
    return result


def safe_error(error: Any) -> str:
    """Return a bounded error code without raw process output or secrets."""

    name = type(error).__name__ if error is not None else "UnknownError"
    return "".join(char if char.isalnum() or char in "_-" else "_" for char in name)[:64]

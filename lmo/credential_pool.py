"""Provider-agnostic credential pools for HTTP upstream endpoints.

A credential pool lets one configured endpoint (for example an OAuth-gated
subscription proxy or a set of API keys) be backed by several independent
accounts. The proxy leases one account per upstream attempt, sends the
request with that account's bearer credential, and rotates to the next
account when the upstream classifies the failure as account-scoped
(rate limit, quota/balance exhaustion, invalid credential) *before* any
bytes reached the client.

This is deliberately separate from the Codex app-server account pool in
``codex_accounts.py``: that pool drives a stdio protocol and never handles
credentials. This module only resolves bearer tokens for plain HTTP
endpoints and is reusable by every endpoint kind that authenticates with an
``Authorization``-style header.

Credential sources
------------------
``env``                    read a token from an environment variable.
``command``                run an operator-approved command that prints the
                           token (raw, or JSON like the OpenClaw secret
                           provider ``{"values": {"KEY": "..."}}``).
``oauth2_refresh_token``   a Citadel-owned JSON token store (access token,
                           refresh token, expiry). Access tokens are refreshed
                           through the configured token endpoint; rotated
                           refresh tokens are written back atomically with
                           mode 0600. Stores are populated with
                           ``python -m lmo pool login`` (RFC 8628 device code)
                           or ``pool import``.

Configuration
-------------
.. code-block:: json

    "credential_pools": {
      "grok-subscriptions": {
        "selection": "priority",
        "accounts": {
          "him": {"priority": 100, "source": {"kind": "oauth2_refresh_token",
                   "store": "~/.citadel/secrets/pools/grok-subscriptions/him.json",
                   "token_endpoint": "https://auth.x.ai/oauth2/token",
                   "device_authorization_endpoint": "https://auth.x.ai/oauth2/device/code",
                   "client_id": "...", "scope": "openid offline_access ..."}},
          "spare": {"priority": 200, "source": {"kind": "env", "env": "GROK_SPARE_TOKEN"}}
        }
      }
    }

An endpoint opts in with ``"credential_pool": "grok-subscriptions"`` and must
use header auth (``auth_header: true``); ``api_key_env``/``api_key_command``
are mutually exclusive with a pool.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlencode
import urllib.error
import urllib.request


logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_SOURCE_KINDS = frozenset({"env", "command", "oauth2_refresh_token"})
_SELECTION_MODES = frozenset({"priority", "round_robin"})
DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ValueError(f"{name} must match [a-z0-9][a-z0-9._-]{{0,63}}")
    return value


def _reject_unknown(raw: Mapping[str, Any], allowed: Iterable[str], name: str) -> None:
    unknown = set(raw) - set(allowed)
    if unknown:
        raise ValueError(f"{name} contains unknown key(s): {', '.join(sorted(unknown))}")


def _https_url(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.startswith(("https://", "http://")):
        raise ValueError(f"{name} must be an absolute http(s) URL")
    return value


@dataclass(frozen=True)
class CredentialSourceConfig:
    kind: str
    env: str | None = None
    command: str | None = None
    json_key: str | None = None
    store_path: Path | None = None
    token_endpoint: str | None = None
    device_authorization_endpoint: str | None = None
    client_id: str | None = None
    scope: str | None = None
    refresh_skew_seconds: float = 120.0

    @classmethod
    def parse(cls, raw: Any, name: str) -> "CredentialSourceConfig":
        if not isinstance(raw, Mapping):
            raise ValueError(f"{name}.source must be an object")
        kind = raw.get("kind")
        if kind not in _SOURCE_KINDS:
            raise ValueError(f"{name}.source.kind must be one of {sorted(_SOURCE_KINDS)}")
        if kind == "env":
            _reject_unknown(raw, {"kind", "env"}, f"{name}.source")
            env = raw.get("env")
            if not isinstance(env, str) or not env:
                raise ValueError(f"{name}.source.env must be a non-empty string")
            return cls(kind=kind, env=env)
        if kind == "command":
            _reject_unknown(raw, {"kind", "command", "json_key"}, f"{name}.source")
            command = raw.get("command")
            if not isinstance(command, str) or not command.strip():
                raise ValueError(f"{name}.source.command must be a non-empty string")
            json_key = raw.get("json_key")
            if json_key is not None and (not isinstance(json_key, str) or not json_key):
                raise ValueError(f"{name}.source.json_key must be a non-empty string")
            return cls(kind=kind, command=command, json_key=json_key)
        _reject_unknown(
            raw,
            {"kind", "store", "token_endpoint", "device_authorization_endpoint", "client_id", "scope", "refresh_skew_seconds"},
            f"{name}.source",
        )
        store = raw.get("store")
        if not isinstance(store, str) or not store:
            raise ValueError(f"{name}.source.store must be a file path")
        token_endpoint = _https_url(raw.get("token_endpoint"), f"{name}.source.token_endpoint")
        device_endpoint = raw.get("device_authorization_endpoint")
        if device_endpoint is not None:
            device_endpoint = _https_url(device_endpoint, f"{name}.source.device_authorization_endpoint")
        client_id = raw.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            raise ValueError(f"{name}.source.client_id must be a non-empty string")
        scope = raw.get("scope")
        if scope is not None and not isinstance(scope, str):
            raise ValueError(f"{name}.source.scope must be a string")
        skew = raw.get("refresh_skew_seconds", 120.0)
        if isinstance(skew, bool) or not isinstance(skew, (int, float)) or skew < 0:
            raise ValueError(f"{name}.source.refresh_skew_seconds must be a non-negative number")
        return cls(
            kind=kind,
            store_path=Path(store).expanduser(),
            token_endpoint=token_endpoint,
            device_authorization_endpoint=device_endpoint,
            client_id=client_id,
            scope=scope,
            refresh_skew_seconds=float(skew),
        )


@dataclass(frozen=True)
class PoolAccountConfig:
    account_id: str
    source: CredentialSourceConfig
    priority: int = 100
    enabled: bool = True

    @classmethod
    def parse(cls, account_id: Any, raw: Any, pool_id: str) -> "PoolAccountConfig":
        account_id = _identifier(account_id, f"credential_pools.{pool_id}.accounts key")
        name = f"credential_pools.{pool_id}.accounts.{account_id}"
        if not isinstance(raw, Mapping):
            raise ValueError(f"{name} must be an object")
        _reject_unknown(raw, {"source", "priority", "enabled"}, name)
        priority = raw.get("priority", 100)
        if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 1000:
            raise ValueError(f"{name}.priority must be an integer between 0 and 1000")
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"{name}.enabled must be a boolean")
        return cls(
            account_id=account_id,
            source=CredentialSourceConfig.parse(raw.get("source"), name),
            priority=priority,
            enabled=enabled,
        )


@dataclass(frozen=True)
class CredentialPoolConfig:
    pool_id: str
    accounts: tuple[PoolAccountConfig, ...]
    enabled: bool = True
    selection: str = "priority"
    rate_limit_cooldown_seconds: float = 300.0
    quota_cooldown_seconds: float = 3600.0
    auth_error_cooldown_seconds: float = 900.0
    max_attempts: int | None = None

    @property
    def attempt_limit(self) -> int:
        enabled = sum(1 for account in self.accounts if account.enabled)
        if self.max_attempts is None:
            return max(1, enabled)
        return max(1, min(self.max_attempts, enabled))

    @classmethod
    def parse(cls, pool_id: Any, raw: Any) -> "CredentialPoolConfig":
        pool_id = _identifier(pool_id, "credential_pools key")
        name = f"credential_pools.{pool_id}"
        if not isinstance(raw, Mapping):
            raise ValueError(f"{name} must be an object")
        _reject_unknown(
            raw,
            {
                "accounts", "enabled", "selection", "rate_limit_cooldown_seconds",
                "quota_cooldown_seconds", "auth_error_cooldown_seconds", "max_attempts",
            },
            name,
        )
        raw_accounts = raw.get("accounts")
        if not isinstance(raw_accounts, Mapping) or not raw_accounts:
            raise ValueError(f"{name}.accounts must be a non-empty object")
        accounts = tuple(PoolAccountConfig.parse(key, value, pool_id) for key, value in raw_accounts.items())
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"{name}.enabled must be a boolean")
        selection = raw.get("selection", "priority")
        if selection not in _SELECTION_MODES:
            raise ValueError(f"{name}.selection must be one of {sorted(_SELECTION_MODES)}")

        def _seconds(key: str, default: float) -> float:
            value = raw.get(key, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"{name}.{key} must be a non-negative number")
            return float(value)

        max_attempts = raw.get("max_attempts")
        if max_attempts is not None and (isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1):
            raise ValueError(f"{name}.max_attempts must be a positive integer")
        return cls(
            pool_id=pool_id,
            accounts=accounts,
            enabled=enabled,
            selection=selection,
            rate_limit_cooldown_seconds=_seconds("rate_limit_cooldown_seconds", 300.0),
            quota_cooldown_seconds=_seconds("quota_cooldown_seconds", 3600.0),
            auth_error_cooldown_seconds=_seconds("auth_error_cooldown_seconds", 900.0),
            max_attempts=max_attempts,
        )


def parse_credential_pools(raw: Any) -> dict[str, CredentialPoolConfig]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("credential_pools must be an object")
    return {str(pool_id): CredentialPoolConfig.parse(pool_id, value) for pool_id, value in raw.items()}


# ---------------------------------------------------------------------------
# Credential resolvers
# ---------------------------------------------------------------------------


class CredentialError(RuntimeError):
    """A credential could not be resolved for an account."""


def _json_lookup(payload: Any, key: str) -> str | None:
    if isinstance(payload, dict):
        if key in payload and payload[key] is not None:
            return str(payload[key])
        values = payload.get("values")
        if isinstance(values, dict) and values.get(key) is not None:
            return str(values[key])
        for value in payload.values():
            found = _json_lookup(value, key)
            if found:
                return found
    return None


class CredentialResolver:
    """Resolve a bearer credential for one account; never logs the value."""

    def __init__(self, source: CredentialSourceConfig) -> None:
        self.source = source

    def token(self) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def invalidate(self) -> None:
        """Drop cached state after the upstream rejected the credential."""

    def describe(self) -> dict[str, Any]:
        return {"kind": self.source.kind}


class EnvResolver(CredentialResolver):
    def token(self) -> str:
        value = os.environ.get(self.source.env or "")
        if not value:
            raise CredentialError(f"environment variable {self.source.env} is unset")
        return value


class CommandResolver(CredentialResolver):
    def __init__(self, source: CredentialSourceConfig, *, ttl_seconds: float = 300.0) -> None:
        super().__init__(source)
        self._ttl = ttl_seconds
        self._cached: tuple[float, str] | None = None
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            now = time.time()
            if self._cached and self._cached[0] > now:
                return self._cached[1]
            try:
                proc = subprocess.run(
                    self.source.command or "", shell=True, text=True, capture_output=True, timeout=15, check=False
                )
            except subprocess.TimeoutExpired as exc:
                raise CredentialError("command_timeout") from exc
            except Exception as exc:  # pragma: no cover - environment dependent
                raise CredentialError(f"command_error:{type(exc).__name__}") from exc
            if proc.returncode != 0:
                raise CredentialError(f"command_failed:{proc.returncode}")
            raw = proc.stdout.strip()
            if not raw:
                raise CredentialError("command_empty")
            value: str | None
            if self.source.json_key:
                try:
                    value = _json_lookup(json.loads(raw), self.source.json_key)
                except json.JSONDecodeError as exc:
                    raise CredentialError("command_invalid_json") from exc
            else:
                value = raw
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and len(parsed) == 1:
                        value = str(next(iter(parsed.values())))
                except json.JSONDecodeError:
                    pass
            if not value:
                raise CredentialError("command_missing_key")
            self._cached = (now + self._ttl, value)
            return value

    def invalidate(self) -> None:
        with self._lock:
            self._cached = None


def _atomic_write_secret(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _post_form(url: str, form: Mapping[str, str], *, timeout: float = 20.0) -> tuple[int, dict[str, Any]]:
    data = urlencode(dict(form)).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read()
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        body = exc.read()
        status = int(exc.code)
    try:
        payload = json.loads(body.decode("utf-8", "ignore") or "{}")
    except json.JSONDecodeError:
        payload = {"error": "invalid_json", "error_description": body[:200].decode("utf-8", "ignore")}
    if not isinstance(payload, dict):
        payload = {"error": "invalid_payload"}
    return status, payload


class OAuth2RefreshResolver(CredentialResolver):
    """Citadel-owned OAuth token store with refresh-token renewal.

    The store is a JSON object ``{"access_token", "refresh_token",
    "expires_at", "token_type"}``. It is only ever read/written by Citadel;
    when the provider rotates refresh tokens the new token replaces the old
    one atomically, so this store must not be shared with another client.
    """

    def __init__(self, source: CredentialSourceConfig, *, post_form: Callable[..., tuple[int, dict[str, Any]]] = _post_form) -> None:
        super().__init__(source)
        self._post_form = post_form
        self._lock = threading.Lock()
        self._cached: dict[str, Any] | None = None

    @property
    def store_path(self) -> Path:
        assert self.source.store_path is not None
        return self.source.store_path

    def _load(self) -> dict[str, Any]:
        if self._cached is not None:
            return self._cached
        try:
            payload = json.loads(self.store_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise CredentialError(f"token store missing: run `python -m lmo pool login` ({self.store_path.name})") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise CredentialError(f"token store unreadable: {type(exc).__name__}") from exc
        if not isinstance(payload, dict):
            raise CredentialError("token store malformed")
        self._cached = payload
        return payload

    def write(self, payload: Mapping[str, Any]) -> None:
        record = {
            "access_token": str(payload.get("access_token") or ""),
            "refresh_token": str(payload.get("refresh_token") or ""),
            "expires_at": float(payload.get("expires_at") or 0.0),
            "token_type": str(payload.get("token_type") or "Bearer"),
            "updated_at": time.time(),
        }
        if not record["access_token"]:
            raise CredentialError("token payload missing access_token")
        with self._lock:
            _atomic_write_secret(self.store_path, record)
            self._cached = record

    def _expired(self, payload: Mapping[str, Any], now: float) -> bool:
        expires_at = payload.get("expires_at")
        if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
            return True
        return float(expires_at) - self.source.refresh_skew_seconds <= now

    def refresh(self) -> str:
        payload = self._load()
        refresh_token = payload.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise CredentialError("token store has no refresh_token; re-run `pool login`")
        status, response = self._post_form(
            self.source.token_endpoint or "",
            {
                "grant_type": "refresh_token",
                "client_id": self.source.client_id or "",
                "refresh_token": refresh_token,
            },
        )
        if status != 200 or not response.get("access_token"):
            error = str(response.get("error") or f"http_{status}")
            raise CredentialError(f"token refresh failed: {error}")
        expires_in = response.get("expires_in", 3600)
        try:
            expires_in = float(expires_in)
        except (TypeError, ValueError):
            expires_in = 3600.0
        self.write(
            {
                "access_token": response["access_token"],
                "refresh_token": response.get("refresh_token") or refresh_token,
                "expires_at": time.time() + expires_in,
                "token_type": response.get("token_type") or payload.get("token_type") or "Bearer",
            }
        )
        return str(response["access_token"])

    def token(self) -> str:
        with self._lock:
            payload = self._load()
            now = time.time()
            if payload.get("access_token") and not self._expired(payload, now):
                return str(payload["access_token"])
        return self.refresh()

    def invalidate(self) -> None:
        """Force the next ``token()`` to refresh (the upstream rejected it)."""
        with self._lock:
            payload = self._cached
            if payload is not None:
                self._cached = {**payload, "expires_at": 0.0}

    def describe(self) -> dict[str, Any]:
        info: dict[str, Any] = {"kind": self.source.kind, "store": str(self.store_path)}
        try:
            payload = self._load()
            expires_at = payload.get("expires_at")
            info["logged_in"] = bool(payload.get("access_token")) and bool(payload.get("refresh_token"))
            info["expires_at"] = float(expires_at) if isinstance(expires_at, (int, float)) else None
        except CredentialError as exc:
            info["logged_in"] = False
            info["error"] = str(exc)
        return info

    # -- interactive enrolment ------------------------------------------------

    def device_login(self, *, prompt: Callable[[str, str, float], None], sleep: Callable[[float], None] = time.sleep, deadline_seconds: float | None = None) -> None:
        """RFC 8628 device-code login. ``prompt`` receives the verification
        URL, the user code, and the poll interval, and is expected to show them
        to the operator."""
        device_endpoint = self.source.device_authorization_endpoint
        if not device_endpoint:
            raise CredentialError("source has no device_authorization_endpoint; use `pool import` instead")
        form = {"client_id": self.source.client_id or ""}
        if self.source.scope:
            form["scope"] = self.source.scope
        status, payload = self._post_form(device_endpoint, form)
        device_code = payload.get("device_code")
        user_code = payload.get("user_code")
        verify_url = payload.get("verification_uri_complete") or payload.get("verification_uri")
        if status != 200 or not device_code or not user_code or not verify_url:
            raise CredentialError(f"device authorization failed: {payload.get('error') or f'http_{status}'}")
        interval = float(payload.get("interval") or 5.0)
        expires_in = float(payload.get("expires_in") or 600.0)
        if deadline_seconds is not None:
            expires_in = min(expires_in, deadline_seconds)
        prompt(str(verify_url), str(user_code), interval)
        deadline = time.time() + expires_in
        while time.time() < deadline:
            sleep(interval)
            status, response = self._post_form(
                self.source.token_endpoint or "",
                {"grant_type": DEVICE_CODE_GRANT, "client_id": self.source.client_id or "", "device_code": str(device_code)},
            )
            if status == 200 and response.get("access_token"):
                expires = response.get("expires_in", 3600)
                try:
                    expires = float(expires)
                except (TypeError, ValueError):
                    expires = 3600.0
                self.write(
                    {
                        "access_token": response["access_token"],
                        "refresh_token": response.get("refresh_token") or "",
                        "expires_at": time.time() + expires,
                        "token_type": response.get("token_type") or "Bearer",
                    }
                )
                return
            error = str(response.get("error") or "")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5.0
                continue
            raise CredentialError(f"device authorization failed: {error or f'http_{status}'}")
        raise CredentialError("device authorization timed out")


def build_resolver(source: CredentialSourceConfig) -> CredentialResolver:
    if source.kind == "env":
        return EnvResolver(source)
    if source.kind == "command":
        return CommandResolver(source)
    return OAuth2RefreshResolver(source)


# ---------------------------------------------------------------------------
# Runtime pool
# ---------------------------------------------------------------------------


class AccountStatus(str, Enum):
    HEALTHY = "healthy"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    AUTH_ERROR = "auth_error"
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"


class CredentialOutcome(str, Enum):
    SUCCESS = "success"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    AUTH_ERROR = "auth_error"
    UNAVAILABLE = "unavailable"
    OTHER = "other"

    @property
    def rotates(self) -> bool:
        """Whether the failure is account-scoped and worth another account."""
        return self in {
            CredentialOutcome.RATE_LIMITED,
            CredentialOutcome.QUOTA_EXHAUSTED,
            CredentialOutcome.AUTH_ERROR,
            CredentialOutcome.UNAVAILABLE,
        }


_QUOTA_MARKERS = ("quota", "balance", "exhausted", "insufficient", "usage limit", "usage_limit", "billing")


def classify_http_failure(status: int, body: bytes | str | None = None) -> CredentialOutcome:
    """Map an upstream HTTP failure to a credential outcome.

    402 and 429-with-quota-wording are quota exhaustion; plain 429 is a rate
    limit; 401/403 are credential problems. Anything else (5xx, 4xx request
    errors) is provider- or request-scoped and must not burn other accounts.
    """
    text = ""
    if body:
        text = (body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)).lower()
    if status == 402:
        return CredentialOutcome.QUOTA_EXHAUSTED
    if status == 429:
        if any(marker in text for marker in _QUOTA_MARKERS):
            return CredentialOutcome.QUOTA_EXHAUSTED
        return CredentialOutcome.RATE_LIMITED
    if status in {401, 403}:
        return CredentialOutcome.AUTH_ERROR
    return CredentialOutcome.OTHER


@dataclass
class PoolAccount:
    config: PoolAccountConfig
    resolver: CredentialResolver
    status: AccountStatus = AccountStatus.HEALTHY
    cooldown_until: float = 0.0
    active: int = 0
    successes: int = 0
    failures: int = 0
    last_outcome: str | None = None
    last_error: str | None = None
    last_used_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def account_id(self) -> str:
        return self.config.account_id

    def eligible(self, now: float) -> bool:
        if not self.config.enabled:
            return False
        if self.status is AccountStatus.HEALTHY:
            return True
        return self.cooldown_until <= now


class CredentialPool:
    """Concurrency-safe account rotation for one configured pool."""

    def __init__(
        self,
        config: CredentialPoolConfig,
        *,
        resolver_factory: Callable[[CredentialSourceConfig], CredentialResolver] = build_resolver,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.pool_id = config.pool_id
        self._clock = clock
        self._lock = threading.RLock()
        self._rr_index = 0
        self._accounts: dict[str, PoolAccount] = {}
        for account in config.accounts:
            self._accounts[account.account_id] = PoolAccount(
                config=account,
                resolver=resolver_factory(account.source),
                status=AccountStatus.HEALTHY if account.enabled else AccountStatus.DISABLED,
            )

    @property
    def attempt_limit(self) -> int:
        return self.config.attempt_limit

    def get(self, account_id: str) -> PoolAccount | None:
        return self._accounts.get(account_id)

    @property
    def accounts(self) -> tuple[PoolAccount, ...]:
        return tuple(self._accounts.values())

    def _ordered(self, now: float) -> list[PoolAccount]:
        eligible = [account for account in self._accounts.values() if account.eligible(now)]
        if self.config.selection == "round_robin":
            if not eligible:
                return []
            start = self._rr_index % len(eligible)
            self._rr_index += 1
            return eligible[start:] + eligible[:start]
        return sorted(eligible, key=lambda item: (item.config.priority, item.active, item.account_id))

    def select(self, *, exclude: Iterable[str] = ()) -> PoolAccount | None:
        """Pick the next account and mark it active. Callers must ``report``."""
        excluded = set(exclude)
        with self._lock:
            now = self._clock()
            for account in self._ordered(now):
                if account.account_id in excluded:
                    continue
                if account.status is not AccountStatus.HEALTHY and account.cooldown_until <= now:
                    account.status = AccountStatus.HEALTHY
                account.active += 1
                account.last_used_at = now
                return account
        return None

    def credential(self, account: PoolAccount) -> str:
        return account.resolver.token()

    def report(self, account: PoolAccount, outcome: CredentialOutcome | str, *, retry_after_seconds: float | None = None, error: str | None = None) -> None:
        outcome = CredentialOutcome(outcome)
        with self._lock:
            now = self._clock()
            account.active = max(0, account.active - 1)
            account.last_outcome = outcome.value
            if outcome is CredentialOutcome.SUCCESS:
                account.successes += 1
                account.status = AccountStatus.HEALTHY
                account.cooldown_until = 0.0
                account.last_error = None
                return
            if not outcome.rotates:
                # Provider/request-scoped failure (or a credential peek):
                # release the slot and keep the account healthy.
                return
            account.failures += 1
            account.last_error = (error or outcome.value)[:200]
            if outcome is CredentialOutcome.RATE_LIMITED:
                cooldown = self.config.rate_limit_cooldown_seconds
                account.status = AccountStatus.RATE_LIMITED
            elif outcome is CredentialOutcome.QUOTA_EXHAUSTED:
                cooldown = self.config.quota_cooldown_seconds
                account.status = AccountStatus.QUOTA_EXHAUSTED
            elif outcome is CredentialOutcome.AUTH_ERROR:
                cooldown = self.config.auth_error_cooldown_seconds
                account.status = AccountStatus.AUTH_ERROR
                account.resolver.invalidate()
            else:
                cooldown = min(60.0, self.config.rate_limit_cooldown_seconds)
                account.status = AccountStatus.UNAVAILABLE
            if retry_after_seconds is not None and retry_after_seconds > 0:
                cooldown = max(cooldown if outcome is CredentialOutcome.QUOTA_EXHAUSTED else 0.0, float(retry_after_seconds))
            account.cooldown_until = now + cooldown

    def all_exhausted(self) -> bool:
        with self._lock:
            now = self._clock()
            return not any(account.eligible(now) for account in self._accounts.values())

    def earliest_recovery(self) -> float | None:
        with self._lock:
            candidates = [
                account.cooldown_until
                for account in self._accounts.values()
                if account.config.enabled and account.status is not AccountStatus.HEALTHY
            ]
            return min(candidates) if candidates else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            return {
                "pool_id": self.pool_id,
                "enabled": self.config.enabled,
                "selection": self.config.selection,
                "attempt_limit": self.attempt_limit,
                "accounts": [
                    {
                        "account_id": account.account_id,
                        "priority": account.config.priority,
                        "enabled": account.config.enabled,
                        "status": account.status.value,
                        "eligible": account.eligible(now),
                        "cooldown_remaining_seconds": max(0.0, account.cooldown_until - now) if account.status is not AccountStatus.HEALTHY else 0.0,
                        "active": account.active,
                        "successes": account.successes,
                        "failures": account.failures,
                        "last_outcome": account.last_outcome,
                        "last_error": account.last_error,
                        "source": account.resolver.describe(),
                    }
                    for account in self._accounts.values()
                ],
            }


class CredentialPoolRegistry:
    """Process-local registry of configured pools, keyed by pool id."""

    def __init__(
        self,
        configs: Mapping[str, CredentialPoolConfig] | None = None,
        *,
        resolver_factory: Callable[[CredentialSourceConfig], CredentialResolver] = build_resolver,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._pools: dict[str, CredentialPool] = {}
        for pool_id, config in (configs or {}).items():
            if config.enabled:
                self._pools[pool_id] = CredentialPool(config, resolver_factory=resolver_factory, clock=clock)

    def get(self, pool_id: str | None) -> CredentialPool | None:
        if not pool_id:
            return None
        return self._pools.get(pool_id)

    def for_endpoint(self, endpoint: Any) -> CredentialPool | None:
        return self.get(getattr(endpoint, "credential_pool", None))

    def __contains__(self, pool_id: object) -> bool:
        return isinstance(pool_id, str) and pool_id in self._pools

    def __len__(self) -> int:
        return len(self._pools)

    def snapshot(self) -> dict[str, Any]:
        return {pool_id: pool.snapshot() for pool_id, pool in self._pools.items()}

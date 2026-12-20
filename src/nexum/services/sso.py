"""Single sign-on with OpenID Connect (authorization code flow with PKCE).

Discovery, the code exchange and key fetching all go through one httpx client so tests can
swap the transport. ID tokens are verified against the provider's published keys; users are
matched by e-mail address and pinned to the provider's subject the first time they sign in.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from nexum.config import Settings
from nexum.errors import AuthenticationError
from nexum.models import Employee, Role, User
from nexum.models.types import utcnow
from nexum.services import audit, people

SESSION_KEY = "sso"
CACHE_TTL_SECONDS = 3600.0
HTTP_TIMEOUT_SECONDS = 10.0
CLOCK_LEEWAY_SECONDS = 60
# Asymmetric algorithms only: a provider key must never be usable as an HMAC secret.
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"]
UNREACHABLE = "The identity provider could not be reached. Try again in a moment."


class SsoError(AuthenticationError):
    """Sign-in through the identity provider failed; the message is safe to show."""


_transport: httpx.BaseTransport | None = None
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """Route provider traffic through another transport (tests) and forget cached documents."""
    global _transport
    _transport = transport
    _cache.clear()


def _client() -> httpx.Client:
    return httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, transport=_transport)


def _fetch_json(url: str) -> dict[str, Any]:
    with _client() as client:
        response = client.get(url, headers={"Accept": "application/json"})
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise SsoError("The identity provider returned an unexpected document")
    return data


def _cached_json(url: str, *, refresh: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    hit = _cache.get(url)
    if hit is not None and not refresh and hit[0] > now:
        return hit[1]
    try:
        data = _fetch_json(url)
    except (httpx.HTTPError, ValueError) as exc:
        raise SsoError(UNREACHABLE) from exc
    _cache[url] = (now + CACHE_TTL_SECONDS, data)
    return data


@dataclass(frozen=True)
class Provider:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str | None


def discover(settings: Settings) -> Provider:
    """Read the provider's discovery document and check it describes the configured issuer."""
    issuer = settings.oidc_issuer.rstrip("/")
    doc = _cached_json(issuer + "/.well-known/openid-configuration")
    try:
        provider = Provider(
            issuer=str(doc["issuer"]).rstrip("/"),
            authorization_endpoint=str(doc["authorization_endpoint"]),
            token_endpoint=str(doc["token_endpoint"]),
            jwks_uri=str(doc["jwks_uri"]),
            userinfo_endpoint=str(doc["userinfo_endpoint"])
            if doc.get("userinfo_endpoint")
            else None,
        )
    except KeyError as exc:
        raise SsoError("The identity provider's discovery document is incomplete") from exc
    if provider.issuer != issuer:
        raise SsoError("The identity provider reports a different issuer than configured")
    return provider


def redirect_uri(settings: Settings, request_base_url: str) -> str:
    return settings.oidc_redirect_uri or request_base_url.rstrip("/") + "/auth/sso/callback"


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def begin(
    settings: Settings,
    session_store: MutableMapping[str, Any],
    *,
    redirect_uri: str,
    next_url: str | None,
) -> str:
    """Remember state, nonce and PKCE verifier in the session; return the provider URL."""
    provider = discover(settings)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    session_store[SESSION_KEY] = {
        "state": state,
        "nonce": nonce,
        "verifier": verifier,
        "next": next_url or "",
    }
    params = {
        "response_type": "code",
        "client_id": settings.oidc_client_id,
        "redirect_uri": redirect_uri,
        "scope": settings.oidc_scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": _pkce_challenge(verifier),
        "code_challenge_method": "S256",
    }
    separator = "&" if "?" in provider.authorization_endpoint else "?"
    return provider.authorization_endpoint + separator + urlencode(params)


def complete(
    db: Session,
    settings: Settings,
    session_store: MutableMapping[str, Any],
    params: Mapping[str, str],
    *,
    redirect_uri: str,
) -> tuple[User, str]:
    """Finish the sign-in from the callback query; returns the user and the stored next URL."""
    pending = session_store.pop(SESSION_KEY, None)
    if params.get("error"):
        detail = params.get("error_description") or params["error"]
        raise SsoError(f"The identity provider refused the sign-in: {detail}")
    state = params.get("state", "")
    if (
        not isinstance(pending, dict)
        or not state
        or not secrets.compare_digest(str(pending.get("state", "")), state)
    ):
        raise SsoError("The sign-in attempt has expired or was tampered with. Try again.")
    code = params.get("code")
    if not code:
        raise SsoError("The identity provider did not return a sign-in code")
    provider = discover(settings)
    tokens = _exchange_code(
        settings, provider, code, verifier=str(pending["verifier"]), redirect_uri=redirect_uri
    )
    claims = _verify_id_token(
        settings, provider, tokens.get("id_token"), nonce=str(pending.get("nonce", ""))
    )
    email = _email_for(provider, claims, tokens.get("access_token"))
    user = _resolve_user(
        db, settings, email=email, subject=str(claims["sub"]), name=claims.get("name")
    )
    user.last_login_at = utcnow()
    audit.record(db, "user.login", "user", user.id, actor=user, method="sso")
    return user, str(pending.get("next") or "")


def _exchange_code(
    settings: Settings, provider: Provider, code: str, *, verifier: str, redirect_uri: str
) -> dict[str, Any]:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": settings.oidc_client_id,
        "code_verifier": verifier,
    }
    if settings.oidc_client_secret:
        data["client_secret"] = settings.oidc_client_secret
    try:
        with _client() as client:
            response = client.post(
                provider.token_endpoint, data=data, headers={"Accept": "application/json"}
            )
    except httpx.HTTPError as exc:
        raise SsoError(UNREACHABLE) from exc
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code != 200 or not isinstance(payload, dict):
        detail = payload.get("error") if isinstance(payload, dict) else response.status_code
        raise SsoError(f"The identity provider rejected the sign-in code ({detail})")
    return payload


def _signing_key(provider: Provider, kid: str | None) -> Any:
    """The provider key named by the token header; refreshes the key set once on a miss."""
    for refresh in (False, True):
        jwks = _cached_json(provider.jwks_uri, refresh=refresh)
        keys = jwks.get("keys")
        if isinstance(keys, list):
            for entry in keys:
                if not isinstance(entry, dict) or entry.get("use", "sig") != "sig":
                    continue
                if kid is None or entry.get("kid") == kid:
                    try:
                        return jwt.PyJWK(entry).key
                    except jwt.PyJWTError:
                        continue
    raise SsoError("The ID token was signed with a key the identity provider does not publish")


def _verify_id_token(
    settings: Settings, provider: Provider, id_token: Any, *, nonce: str
) -> dict[str, Any]:
    if not isinstance(id_token, str) or not id_token:
        raise SsoError("The identity provider did not return an ID token")
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise SsoError("The ID token is malformed") from exc
    kid = header.get("kid")
    key = _signing_key(provider, str(kid) if kid is not None else None)
    try:
        claims: dict[str, Any] = jwt.decode(
            id_token,
            key=key,
            algorithms=ALGORITHMS,
            audience=settings.oidc_client_id,
            issuer=provider.issuer,
            leeway=CLOCK_LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "iss", "sub", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise SsoError(f"The ID token could not be verified ({exc})") from exc
    if not nonce or not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise SsoError("The ID token does not belong to this sign-in attempt")
    audience = claims.get("aud")
    several = isinstance(audience, list) and len(audience) > 1
    if several and claims.get("azp") != settings.oidc_client_id:
        raise SsoError("The ID token was issued for another application")
    return claims


def _userinfo(provider: Provider, access_token: str) -> dict[str, Any]:
    if provider.userinfo_endpoint is None:
        return {}
    try:
        with _client() as client:
            response = client.get(
                provider.userinfo_endpoint,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SsoError(UNREACHABLE) from exc
    return data if isinstance(data, dict) else {}


def _email_for(provider: Provider, claims: Mapping[str, Any], access_token: Any) -> str:
    email = claims.get("email")
    verified = claims.get("email_verified")
    if not email and isinstance(access_token, str) and access_token:
        info = _userinfo(provider, access_token)
        if info:
            if info.get("sub") != claims.get("sub"):
                raise SsoError("The identity provider's account details do not match the ID token")
            email = info.get("email")
            verified = info.get("email_verified", verified)
    if not email:
        preferred = str(claims.get("preferred_username", ""))
        email = preferred if "@" in preferred else None
    if not email or not isinstance(email, str):
        raise SsoError("The identity provider did not share an e-mail address for this account")
    if verified is False:
        raise SsoError("The e-mail address at the identity provider is not verified")
    return email.lower().strip()


def _resolve_user(db: Session, settings: Settings, *, email: str, subject: str, name: Any) -> User:
    domains = settings.oidc_domain_list
    if domains and email.rsplit("@", 1)[-1] not in domains:
        raise SsoError("Accounts from that e-mail domain cannot sign in here")
    user = people.get_user_by_email(db, email)
    if user is None and settings.oidc_auto_provision:
        user = _provision(db, email=email, name=name)
    if user is None:
        raise SsoError("No Nexum login matches that account. Ask an administrator to create one.")
    if not user.is_active:
        raise SsoError("This login has been deactivated")
    if user.sso_subject is None:
        user.sso_subject = subject
        audit.record(db, "user.sso_linked", "user", user.id, actor=user)
    elif not secrets.compare_digest(user.sso_subject, subject):
        raise SsoError("This login is linked to a different identity at the provider")
    return user


def _provision(db: Session, *, email: str, name: Any) -> User | None:
    """Create an employee login for an active employee record with this e-mail address."""
    employee = db.scalar(select(Employee).where(Employee.email == email))
    if employee is None or not employee.is_active or employee.user_id is not None:
        return None
    user = people.create_user(
        db,
        email=email,
        full_name=employee.full_name or (str(name) if name else email),
        password=secrets.token_urlsafe(32),  # unknown to everyone: this login only works via SSO
        role=Role.EMPLOYEE,
    )
    employee.user = user
    audit.record(db, "user.provisioned", "user", user.id, actor=user, employee_id=employee.id)
    return user

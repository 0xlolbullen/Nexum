"""Single sign-on (OpenID Connect) against a fake provider served through httpx.MockTransport."""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from nexum.config import get_settings, reset_settings_cache
from nexum.models import Role
from nexum.models.audit import AuditLog
from nexum.services import people, sso
from tests.conftest import Company, post
from tests.test_web import page, web_login

ISSUER = "https://idp.test"
CLIENT_ID = "nexum-web"
CLIENT_SECRET = "s3cret-value"


class FakeIdp:
    """Enough of an OpenID provider for the authorization-code flow with PKCE."""

    def __init__(self) -> None:
        self.kid = "key-1"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.published_kid: str | None = None  # None: publish the signing key under its own kid
        self.discovery_issuer = ISSUER
        self.subject = "sub-eva"
        self.email: str | None = "eva@nexum.test"
        self.email_verified: bool | None = True
        self.userinfo_email: str | None = None
        self.claims: dict[str, Any] = {}
        self.token_status = 200
        self.unreachable = False
        self.codes: dict[str, dict[str, str]] = {}
        self.token_requests: list[dict[str, str]] = []
        self.jwks_calls = 0
        self.userinfo_calls = 0

    def rotate(self) -> None:
        self.kid = "key-2"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def authorize(self, query: dict[str, str]) -> str:
        """The browser at the provider: consent, then back to Nexum with a code."""
        code = secrets.token_urlsafe(8)
        self.codes[code] = {
            "nonce": query["nonce"],
            "challenge": query["code_challenge"],
            "redirect_uri": query["redirect_uri"],
        }
        return code

    def id_token(self, nonce: str) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "sub": self.subject,
            "aud": CLIENT_ID,
            "exp": now + 300,
            "iat": now,
            "nonce": nonce,
            "name": "Eva Lund",
        }
        if self.email is not None:
            claims["email"] = self.email
        if self.email_verified is not None:
            claims["email_verified"] = self.email_verified
        claims.update(self.claims)
        pem = self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": self.kid})

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("provider down", request=request)
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": self.discovery_issuer,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/keys",
                    "userinfo_endpoint": f"{ISSUER}/userinfo",
                },
            )
        if path == "/keys":
            self.jwks_calls += 1
            jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
            jwk.update({"kid": self.published_kid or self.kid, "use": "sig", "alg": "RS256"})
            return httpx.Response(200, json={"keys": [jwk]})
        if path == "/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            pending = self.codes.pop(form.get("code", ""), None)
            digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            ok = (
                pending is not None
                and pending["challenge"] == challenge
                and pending["redirect_uri"] == form.get("redirect_uri")
                and form.get("client_secret") == CLIENT_SECRET
                and form.get("client_id") == CLIENT_ID
                and form.get("grant_type") == "authorization_code"
            )
            if not ok or pending is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(
                200,
                json={
                    "id_token": self.id_token(pending["nonce"]),
                    "access_token": "at-123",
                    "token_type": "Bearer",
                },
            )
        if path == "/userinfo":
            self.userinfo_calls += 1
            if request.headers.get("authorization") != "Bearer at-123":
                return httpx.Response(401, json={"error": "invalid_token"})
            return httpx.Response(
                200,
                json={"sub": self.subject, "email": self.userinfo_email, "email_verified": True},
            )
        return httpx.Response(404)


@pytest.fixture
def idp(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeIdp]:
    monkeypatch.setenv("NEXUM_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("NEXUM_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("NEXUM_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("NEXUM_OIDC_PROVIDER_NAME", "Acme ID")
    reset_settings_cache()
    provider = FakeIdp()
    sso.set_transport(httpx.MockTransport(provider.handle))
    yield provider
    sso.set_transport(None)
    reset_settings_cache()


def start(client: TestClient, next_url: str = "") -> dict[str, str]:
    r = client.get("/auth/sso/start" + (f"?next={next_url}" if next_url else ""))
    assert r.status_code == 303, r.text
    location = r.headers["location"]
    assert location.startswith(f"{ISSUER}/authorize?"), location
    return {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}


def sign_in(client: TestClient, idp: FakeIdp, next_url: str = "") -> httpx.Response:
    query = start(client, next_url)
    code = idp.authorize(query)
    return client.get(f"/auth/sso/callback?code={code}&state={query['state']}")


def failure_message(client: TestClient, response: httpx.Response) -> str:
    """A failed attempt lands on the sign-in page with the reason flashed."""
    assert response.status_code == 303 and response.headers["location"] == "/login", response.text
    return page(client, "/login")


def test_without_a_provider_nothing_is_offered(client: TestClient, company: Company) -> None:
    assert "Sign in with" not in page(client, "/login")
    assert client.get("/auth/sso/start").status_code == 404
    assert client.get("/auth/sso/callback?code=x&state=y").status_code == 404


def test_login_page_offers_the_provider(idp: FakeIdp, client: TestClient, company: Company) -> None:
    html = page(client, "/login?next=/me/pay")
    assert "Sign in with Acme ID" in html and 'href="/auth/sso/start?next=/me/pay"' in html
    assert "or use a password" in html


def test_sign_in_links_the_subject_and_audits(
    idp: FakeIdp, client: TestClient, company: Company, session: Session
) -> None:
    query = start(client, "/me/pay")
    assert query["client_id"] == CLIENT_ID and query["scope"] == "openid email profile"
    assert query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == "http://testserver/auth/sso/callback"
    assert len(query["state"]) >= 32 and len(query["nonce"]) >= 32
    code = idp.authorize(query)
    r = client.get(f"/auth/sso/callback?code={code}&state={query['state']}")
    assert r.status_code == 303 and r.headers["location"] == "/me/pay", r.text
    assert client.get("/me").status_code == 200
    token_request = idp.token_requests[0]
    assert token_request["code_verifier"] and token_request["client_secret"] == CLIENT_SECRET
    user = people.get_user_by_email(session, "eva@nexum.test")
    assert user is not None
    session.refresh(user)
    assert user.sso_subject == "sub-eva" and user.last_login_at is not None
    actions = list(
        session.scalars(select(AuditLog.action).where(AuditLog.actor_user_id == user.id))
    )
    assert "user.sso_linked" in actions and "user.login" in actions
    # a second visit with the same subject signs straight in
    post(client, "/logout")
    assert sign_in(client, idp).headers["location"] == "/me"


def test_tampered_state_replay_and_provider_refusal(
    idp: FakeIdp, client: TestClient, company: Company
) -> None:
    query = start(client)
    code = idp.authorize(query)
    html = failure_message(client, client.get(f"/auth/sso/callback?code={code}&state=forged"))
    assert "expired or was tampered" in html
    # the pending attempt was consumed by the first callback
    html = failure_message(
        client, client.get(f"/auth/sso/callback?code={code}&state={query['state']}")
    )
    assert "expired or was tampered" in html
    html = failure_message(
        client,
        client.get("/auth/sso/callback?error=access_denied&error_description=User+cancelled"),
    )
    assert "refused the sign-in" in html and "User cancelled" in html


def test_bad_id_tokens_are_rejected(idp: FakeIdp, client: TestClient, company: Company) -> None:
    idp.claims = {"aud": "another-app"}
    assert "could not be verified" in failure_message(client, sign_in(client, idp))
    idp.claims = {"nonce": "stale"}
    assert "does not belong to this sign-in" in failure_message(client, sign_in(client, idp))
    idp.claims = {"exp": int(time.time()) - 600}
    assert "could not be verified" in failure_message(client, sign_in(client, idp))
    idp.claims = {"iss": "https://evil.test"}
    assert "could not be verified" in failure_message(client, sign_in(client, idp))
    idp.claims = {}
    idp.rotate()  # a new signing key that the provider does not publish under the token's kid
    idp.published_kid = "someone-else"
    calls_before = idp.jwks_calls
    assert "does not publish" in failure_message(client, sign_in(client, idp))
    assert idp.jwks_calls == calls_before + 1  # the key set was refreshed once before giving up
    idp.published_kid = None
    idp.token_status = 400
    assert "rejected the sign-in code" in failure_message(client, sign_in(client, idp))


def test_key_rotation_refreshes_the_key_set(
    idp: FakeIdp, client: TestClient, company: Company
) -> None:
    assert sign_in(client, idp).headers["location"] == "/me"
    post(client, "/logout")
    idp.rotate()
    assert sign_in(client, idp).headers["location"] == "/me"
    assert idp.jwks_calls == 2


def test_account_rules(
    idp: FakeIdp,
    client: TestClient,
    company: Company,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idp.email = "nobody@nexum.test"
    assert "No Nexum login matches" in failure_message(client, sign_in(client, idp))
    idp.email = "eva@nexum.test"
    idp.email_verified = False
    assert "not verified" in failure_message(client, sign_in(client, idp))
    idp.email_verified = True
    eva = people.get_user_by_email(session, "eva@nexum.test")
    assert eva is not None
    eva.sso_subject = "someone-else"
    session.commit()
    assert "linked to a different identity" in failure_message(client, sign_in(client, idp))
    eva.sso_subject = None
    eva.is_active = False
    session.commit()
    assert "deactivated" in failure_message(client, sign_in(client, idp))
    eva.is_active = True
    session.commit()
    monkeypatch.setenv("NEXUM_OIDC_ALLOWED_DOMAINS", "example.com, other.org")
    reset_settings_cache()
    assert get_settings().oidc_domain_list == ["example.com", "other.org"]
    assert "domain cannot sign in" in failure_message(client, sign_in(client, idp))
    monkeypatch.setenv("NEXUM_OIDC_ALLOWED_DOMAINS", "@nexum.test")
    reset_settings_cache()
    assert sign_in(client, idp).headers["location"] == "/me"


def test_email_from_userinfo_or_preferred_username(
    idp: FakeIdp, client: TestClient, company: Company
) -> None:
    idp.email = None
    idp.email_verified = None
    idp.userinfo_email = "eva@nexum.test"
    assert sign_in(client, idp).headers["location"] == "/me"
    assert idp.userinfo_calls == 1
    post(client, "/logout")
    idp.userinfo_email = None
    idp.claims = {"preferred_username": "EVA@nexum.test"}  # UPN-style claim, any case
    assert sign_in(client, idp).headers["location"] == "/me"
    post(client, "/logout")
    idp.claims = {"preferred_username": "eva"}
    assert "did not share an e-mail address" in failure_message(client, sign_in(client, idp))


def test_auto_provisioning_creates_employee_logins(
    idp: FakeIdp,
    client: TestClient,
    company: Company,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idp.subject = "sub-ida"
    idp.email = "ida@nexum.test"  # an employee without a login
    assert "No Nexum login matches" in failure_message(client, sign_in(client, idp))
    monkeypatch.setenv("NEXUM_OIDC_AUTO_PROVISION", "true")
    reset_settings_cache()
    assert sign_in(client, idp).headers["location"] == "/me"
    user = people.get_user_by_email(session, "ida@nexum.test")
    assert user is not None
    assert user.role == Role.EMPLOYEE and user.sso_subject == "sub-ida"
    assert user.full_name == "Ida Aro"
    session.refresh(company.ida)
    assert company.ida.user_id == user.id
    assert client.get("/me").status_code == 200
    post(client, "/logout")
    idp.subject = "sub-stranger"
    idp.email = "stranger@nexum.test"  # no employee record: still refused
    assert "No Nexum login matches" in failure_message(client, sign_in(client, idp))


def test_provider_problems_are_reported(idp: FakeIdp, client: TestClient, company: Company) -> None:
    idp.unreachable = True
    assert "could not be reached" in failure_message(client, client.get("/auth/sso/start"))
    idp.unreachable = False
    idp.discovery_issuer = "https://evil.test"
    assert "different issuer" in failure_message(client, client.get("/auth/sso/start"))


def test_signed_in_users_skip_the_provider(
    idp: FakeIdp, client: TestClient, company: Company
) -> None:
    web_login(client, "admin@nexum.test")
    r = client.get("/auth/sso/start")
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"


def test_helpers() -> None:
    settings = get_settings()
    assert not settings.oidc_enabled and settings.oidc_domain_list == []
    assert sso.redirect_uri(settings, "http://testserver/") == "http://testserver/auth/sso/callback"
    expected = base64.urlsafe_b64encode(hashlib.sha256(b"abc").digest()).rstrip(b"=").decode()
    assert sso._pkce_challenge("abc") == expected

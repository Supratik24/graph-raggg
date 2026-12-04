"""Cognito token verification, using a locally generated RSA keypair + fake JWKS.

These need the real PyJWT/cryptography. On machines where Application Control
blocks cryptography's Rust extension, tests/conftest.py installs a stub `jwt`
and these tests are skipped (they run normally in CI / on a normal machine).
"""

from __future__ import annotations

import json
import sys
import time
import types
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException

if getattr(jwt, "__stub__", False):
    pytest.skip("real PyJWT/cryptography unavailable", allow_module_level=True)

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

from app.services import auth  # noqa: E402
from app.services.auth import AuthUser  # noqa: E402

POOL = "ap-southeast-2_TestPool1"
REGION = "ap-southeast-2"
CLIENT = "client-abc123"
ISS = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"


def _keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return pem, key.public_key()


PRIV, PUB = _keypair()
OTHER_PRIV, _ = _keypair()


class FakeJWKS:
    """Mimics PyJWKClient: picks the key by the token header's kid."""

    def __init__(self, keys):
        self.keys = keys

    def get_signing_key_from_jwt(self, token):
        kid = jwt.get_unverified_header(token).get("kid")
        if not kid or kid not in self.keys:
            raise jwt.PyJWKClientError("Unable to find a signing key that matches")
        return SimpleNamespace(key=self.keys[kid])


@pytest.fixture(autouse=True)
def _configure(monkeypatch):
    monkeypatch.setattr(auth.settings, "cognito_user_pool_id", POOL)
    monkeypatch.setattr(auth.settings, "cognito_app_client_id", CLIENT)
    monkeypatch.setattr(auth.settings, "cognito_region", REGION)
    monkeypatch.setattr(auth.settings, "cognito_jwks_url", "")
    monkeypatch.setattr(auth.settings, "cognito_allowed_token_use", "id,access")
    monkeypatch.setattr(auth.settings, "cognito_jwt_leeway_seconds", 0)
    monkeypatch.setattr(auth, "_get_jwks_client", lambda: FakeJWKS({"k1": PUB}))


def _claims(**over):
    now = int(time.time())
    base = {
        "sub": "11111111-2222-3333-4444-555555555555",
        "iss": ISS,
        "aud": CLIENT,
        "token_use": "id",
        "iat": now - 5,
        "exp": now + 600,
        "email": "a@example.com",
    }
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


def _token(claims, *, key=PRIV, kid="k1", alg="RS256"):
    headers = {"kid": kid} if kid else {}
    return jwt.encode(claims, key, algorithm=alg, headers=headers)


def _rejects(token, status=401):
    with pytest.raises(HTTPException) as e:
        auth.verify_cognito_token(token)
    assert e.value.status_code == status
    return e.value


def test_valid_id_token():
    user = auth.verify_cognito_token(_token(_claims()))
    assert user.user_id == "11111111-2222-3333-4444-555555555555"
    assert user.claims["email"] == "a@example.com"


def test_valid_access_token_uses_client_id_not_aud():
    c = _claims(token_use="access", aud=None, client_id=CLIENT)
    assert auth.verify_cognito_token(_token(c)).user_id


def test_expired_token_rejected():
    _rejects(_token(_claims(exp=int(time.time()) - 10)))


def test_wrong_issuer_rejected():
    _rejects(_token(_claims(iss="https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Other")))


def test_wrong_audience_rejected_for_id_token():
    _rejects(_token(_claims(aud="some-other-client")))


def test_wrong_client_id_rejected_for_access_token():
    _rejects(_token(_claims(token_use="access", aud=None, client_id="other-client")))


def test_access_token_without_client_id_rejected():
    _rejects(_token(_claims(token_use="access", aud=None)))


@pytest.mark.parametrize("use", ["refresh", "", None, "bogus"])
def test_wrong_token_use_rejected(use):
    _rejects(_token(_claims(token_use=use)))


def test_token_use_can_be_restricted(monkeypatch):
    monkeypatch.setattr(auth.settings, "cognito_allowed_token_use", "id")
    _rejects(_token(_claims(token_use="access", aud=None, client_id=CLIENT)))
    assert auth.verify_cognito_token(_token(_claims())).user_id


def test_missing_kid_rejected():
    _rejects(_token(_claims(), kid=None))


def test_unknown_kid_rejected():
    _rejects(_token(_claims(), kid="not-in-jwks"))


def test_signature_from_another_key_rejected():
    _rejects(_token(_claims(), key=OTHER_PRIV))


def test_hs256_downgrade_rejected():
    forged = jwt.encode(_claims(), "x" * 64, algorithm="HS256", headers={"kid": "k1"})
    _rejects(forged)


def test_alg_none_rejected():
    forged = jwt.encode(_claims(), None, algorithm="none", headers={"kid": "k1"})
    _rejects(forged)


def test_missing_sub_rejected():
    _rejects(_token(_claims(sub=None)))


def test_garbage_token_rejected():
    _rejects("not.a.jwt")


def test_not_configured_is_503(monkeypatch):
    monkeypatch.setattr(auth.settings, "cognito_user_pool_id", "")
    _rejects(_token(_claims()), status=503)


def test_error_detail_does_not_leak_internals():
    err = _rejects(_token(_claims(), key=OTHER_PRIV))
    assert err.detail == "Invalid or expired sign-in session"


def test_require_user_reads_bearer_header():
    t = _token(_claims())
    assert auth.require_user(f"Bearer {t}").user_id
    with pytest.raises(HTTPException) as e:
        auth.require_user(None)
    assert e.value.status_code == 401
    with pytest.raises(HTTPException) as e:
        auth.require_user("Basic abc")
    assert e.value.status_code == 401


def test_jwks_url_defaults_to_pool_and_can_be_overridden(monkeypatch):
    assert auth._jwks_url() == ISS + "/.well-known/jwks.json"
    monkeypatch.setattr(auth.settings, "cognito_jwks_url", "http://localhost/jwks")
    assert auth._jwks_url() == "http://localhost/jwks"


def test_session_ownership():
    user = AuthUser(user_id="u1", claims={})
    auth.verify_session_user(SimpleNamespace(clerk_user_id="u1"), user)
    for owner in ("u2", None):
        with pytest.raises(HTTPException) as e:
            auth.verify_session_user(SimpleNamespace(clerk_user_id=owner), user)
        assert e.value.status_code == 403


# ---- AWS Secrets Manager loader (fake boto3; no network) -----------------------


def _fake_boto3(monkeypatch, secret_string=None, error=None):
    calls = {}

    class Client:
        def get_secret_value(self, SecretId):
            calls["secret_id"] = SecretId
            if error:
                raise error
            return {"SecretString": secret_string}

    mod = types.ModuleType("boto3")

    def client(service, region_name=None):
        calls["service"], calls["region"] = service, region_name
        return Client()

    mod.client = client
    monkeypatch.setitem(sys.modules, "boto3", mod)
    return calls


def test_secrets_loader_disabled_without_name(monkeypatch):
    from app import secrets_loader

    monkeypatch.delenv("AWS_SECRET_NAME", raising=False)
    assert secrets_loader.load_secrets_into_env() == 0


def test_secrets_loader_injects_but_env_wins(monkeypatch):
    from app import secrets_loader

    calls = _fake_boto3(
        monkeypatch,
        json.dumps({"openai_api_key": "sk-from-secret", "TAVILY_API_KEY": "tv", "NESTED": {"a": 1}}),
    )
    monkeypatch.setenv("AWS_SECRET_NAME", "graphrag/prod")
    monkeypatch.setenv("AWS_REGION", "ap-southeast-2")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("TAVILY_API_KEY", "explicit-wins")
    monkeypatch.delenv("NESTED", raising=False)
    try:
        assert secrets_loader.load_secrets_into_env() == 1
        import os

        assert os.environ["OPENAI_API_KEY"] == "sk-from-secret"
        assert os.environ["TAVILY_API_KEY"] == "explicit-wins"
        assert "NESTED" not in os.environ
        assert calls == {
            "service": "secretsmanager",
            "region": "ap-southeast-2",
            "secret_id": "graphrag/prod",
        }
    finally:
        import os

        os.environ.pop("OPENAI_API_KEY", None)


def test_secrets_loader_fails_closed_without_leaking(monkeypatch):
    from app import secrets_loader

    _fake_boto3(monkeypatch, error=RuntimeError("AccessDenied sk-super-secret"))
    monkeypatch.setenv("AWS_SECRET_NAME", "graphrag/prod")
    with pytest.raises(RuntimeError) as e:
        secrets_loader.load_secrets_into_env()
    assert "sk-super-secret" not in str(e.value)
    assert "graphrag/prod" in str(e.value)


def test_secrets_loader_rejects_non_object_secret(monkeypatch):
    from app import secrets_loader

    _fake_boto3(monkeypatch, secret_string='["not", "an", "object"]')
    monkeypatch.setenv("AWS_SECRET_NAME", "graphrag/prod")
    with pytest.raises(RuntimeError):
        secrets_loader.load_secrets_into_env()

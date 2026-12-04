"""Amazon Cognito authentication.

Clients sign in against a Cognito user pool and send the resulting **ID token**
as ``Authorization: Bearer <token>``. The backend also accepts a Cognito
*access* token (``COGNITO_ALLOWED_TOKEN_USE``), so either works; the bundled
frontend sends the ID token.

Verification (all must pass, otherwise 401):
  * RS256 signature against the pool's JWKS (key looked up by ``kid``)
  * ``iss`` == https://cognito-idp.<region>.amazonaws.com/<pool_id>
  * ``exp``/``iat``/``sub`` present and ``exp`` not passed (small leeway)
  * ``token_use`` is one of the allowed kinds
  * ID token: ``aud`` == app client id.  Access token: ``client_id`` == app client id.

NOTE: the database columns that store the owner id are still named
``clerk_user_id`` for historical reasons. They now hold the Cognito ``sub``.
Renaming them would need a migration, so the name is kept on purpose.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import Header, HTTPException
from jwt import PyJWKClient

from app.config import settings
from app.models.chat import ChatSession

logger = logging.getLogger(__name__)

_DEFAULT_REGION = "ap-southeast-2"


@dataclass(frozen=True)
class AuthUser:
    """The signed-in user: the Cognito ``sub`` claim plus the verified claims."""

    user_id: str
    claims: dict[str, Any]


_jwks_client: PyJWKClient | None = None
_jwks_client_key: str | None = None


def _bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing authorization token")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Invalid authorization header")
    return token.strip()


def _region() -> str:
    return (
        settings.cognito_region
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or _DEFAULT_REGION
    )


def _require_configured() -> None:
    if not settings.cognito_user_pool_id or not settings.cognito_app_client_id:
        raise HTTPException(status_code=503, detail="Authentication is not configured")


def _issuer() -> str:
    return f"https://cognito-idp.{_region()}.amazonaws.com/{settings.cognito_user_pool_id}"


def _jwks_url() -> str:
    return settings.cognito_jwks_url or _issuer() + "/.well-known/jwks.json"


def _get_jwks_client() -> PyJWKClient:
    global _jwks_client, _jwks_client_key
    url = _jwks_url()
    if _jwks_client is None or _jwks_client_key != url:
        _jwks_client = PyJWKClient(url, cache_keys=True, lifespan=3600, timeout=10)
        _jwks_client_key = url
    return _jwks_client


def _allowed_token_use() -> set[str]:
    return {p.strip().lower() for p in settings.cognito_allowed_token_use.split(",") if p.strip()}


def _check_claims(claims: dict[str, Any]) -> str:
    """Cognito-specific claim checks that PyJWT does not know about. Returns ``sub``."""
    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise HTTPException(status_code=401, detail="Token is missing subject")
    use = str(claims.get("token_use") or "").lower()
    if use not in _allowed_token_use():
        raise HTTPException(status_code=401, detail="Invalid or expired sign-in session")
    client_id = settings.cognito_app_client_id
    if use == "id":
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if client_id not in auds:
            raise HTTPException(status_code=401, detail="Invalid or expired sign-in session")
    elif claims.get("client_id") != client_id:
        # Access tokens carry the app client in `client_id`, not `aud`.
        raise HTTPException(status_code=401, detail="Invalid or expired sign-in session")
    return sub


def verify_cognito_token(token: str) -> AuthUser:
    _require_configured()
    try:
        signing_key = _get_jwks_client().get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key=signing_key.key,
            algorithms=["RS256"],
            issuer=_issuer(),
            leeway=max(0, settings.cognito_jwt_leeway_seconds),
            options={"require": ["exp", "iat", "sub", "iss"], "verify_aud": False},
        )
        return AuthUser(user_id=_check_claims(claims), claims=claims)
    except HTTPException:
        raise
    except Exception as exc:
        logger.info("Cognito token verification failed: %s", exc.__class__.__name__)
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired sign-in session",
        ) from exc


def require_user(
    authorization: str | None = Header(default=None),
) -> AuthUser:
    """FastAPI dependency: the authenticated Cognito user, or 401."""
    return verify_cognito_token(_bearer_token(authorization))


def verify_session_user(session: ChatSession, user: AuthUser) -> None:
    owner = session.clerk_user_id  # column name is historical; holds the Cognito sub
    if not owner:
        raise HTTPException(status_code=403, detail="Session is not linked to a user")
    if owner != user.user_id:
        raise HTTPException(status_code=403, detail="Session does not belong to this user")

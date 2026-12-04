"""Test bootstrap.

On locked-down Windows machines the `cryptography` Rust extension (needed by
PyJWT's RS256 support) can be blocked by Application Control. Auth code is not
exercised by these unit tests, so fall back to a tiny stub ONLY when the real
module cannot be imported; on a normal machine/CI the real PyJWT is used.
"""

from __future__ import annotations

import sys
import types

try:  # pragma: no cover - depends on the host
    import jwt  # noqa: F401
except Exception:  # pragma: no cover
    stub = types.ModuleType("jwt")

    class PyJWKClient:  # minimal surface used by app.services.auth
        def __init__(self, *a, **k) -> None: ...

        def get_signing_key_from_jwt(self, *_a, **_k):
            raise RuntimeError("jwt stub: real PyJWT unavailable")

    def decode(*_a, **_k):
        raise RuntimeError("jwt stub: real PyJWT unavailable")

    stub.PyJWKClient = PyJWKClient
    stub.decode = decode
    sys.modules["jwt"] = stub
    sys.modules["jwt"].__dict__["__stub__"] = True

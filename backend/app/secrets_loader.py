"""Load server secrets from AWS Secrets Manager into the process environment.

Called once, before ``Settings()`` is built (see ``app/config.py``), so every
setting (OPENAI_API_KEY, DATABASE_URL, TAVILY_API_KEY, ...) can come from one
JSON secret instead of files or plain environment variables on the server.

* Enabled only when ``AWS_SECRET_NAME`` is set. Local dev keeps using ``.env``.
* The secret must be a JSON object whose keys are environment variable names.
* Variables already set (non-empty) in the real environment win, so a single
  value can still be overridden at deploy time.
* Credentials come from boto3's normal chain (on EC2: the instance IAM role).
* Fails closed: if a secret was requested but cannot be read, startup aborts
  rather than silently running without keys.
* Values are never logged — only the number of keys loaded.
"""

from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)

_DEFAULT_REGION = "ap-southeast-2"


def load_secrets_into_env() -> int:
    """Inject the configured secret into ``os.environ``. Returns keys applied."""
    name = os.environ.get("AWS_SECRET_NAME", "").strip()
    if not name:
        return 0
    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or _DEFAULT_REGION
    )
    try:
        import boto3  # lazy: local dev without AWS never needs it

        client = boto3.client("secretsmanager", region_name=region)
        raw = client.get_secret_value(SecretId=name).get("SecretString")
        data = json.loads(raw or "")
        if not isinstance(data, dict):
            raise ValueError("secret is not a JSON object")
    except Exception as exc:
        # Do not include the exception text: it can echo request details.
        raise RuntimeError(
            f"Could not load secret '{name}' from AWS Secrets Manager "
            f"({exc.__class__.__name__}). Check AWS_SECRET_NAME, the region and the "
            "instance role's secretsmanager:GetSecretValue permission."
        ) from None

    applied = 0
    for key, value in data.items():
        env_key = str(key).strip().upper()
        if not env_key or value is None or isinstance(value, (dict, list)):
            continue
        if os.environ.get(env_key):
            continue  # an explicit environment variable wins
        os.environ[env_key] = str(value)
        applied += 1
    logger.info("Loaded %d setting(s) from AWS Secrets Manager secret", applied)
    return applied

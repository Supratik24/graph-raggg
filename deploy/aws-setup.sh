#!/usr/bin/env bash
# One-time (idempotent) AWS setup for sign-in and secrets:
#   1. Amazon Cognito user pool + app client (email sign-in, e-mail verification code)
#   2. AWS Secrets Manager secret holding the server API keys
#   3. IAM managed policy letting the instance read ONLY that secret
#   4. (optional) EC2 metadata hop limit so containers can use the instance role
#
# Usage:   bash deploy/aws-setup.sh path/to/secrets.json
#   secrets.json: a JSON object of env-var names -> values (see deploy/secrets.example.json).
#   Keep that file OUT of git (deploy/secrets.json is gitignored). Delete it after the run.
#
# Re-running is safe: existing pool / client / secret / policy are detected and kept
# (the secret value is updated in place with a new version).
#
# Optional environment overrides:
#   AWS_REGION            default ap-southeast-2
#   POOL_NAME             default vaidya-users
#   CLIENT_NAME           default vaidya-web
#   SECRET_NAME           default vaidya/prod
#   APP_URL               default https://vaidya.supratik24.tech
#   COGNITO_DOMAIN_PREFIX set to also create a Cognito hosted-UI domain + OAuth (not
#                         needed for the bundled login screen, which talks to Cognito directly)
#   ROLE_NAME             EC2 instance role to attach the read-secret policy to
#   INSTANCE_ID           EC2 instance to set the metadata hop limit to 2 on
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
POOL_NAME="${POOL_NAME:-vaidya-users}"
CLIENT_NAME="${CLIENT_NAME:-vaidya-web}"
SECRET_NAME="${SECRET_NAME:-vaidya/prod}"
APP_URL="${APP_URL:-https://vaidya.supratik24.tech}"
LOCAL_URL="http://localhost:3000"
POLICY_NAME="vaidya-read-secret"
SECRETS_FILE="${1:-}"

aws_() { MSYS_NO_PATHCONV=1 aws --region "$REGION" "$@"; }
say() { printf '\n==> %s\n' "$*"; }

command -v aws >/dev/null || { echo "aws CLI not found" >&2; exit 1; }
ACCOUNT_ID="$(aws_ sts get-caller-identity --query Account --output text)"
echo "AWS account ${ACCOUNT_ID}, region ${REGION}"

# ------------------------------------------------------------------ 1. Cognito
say "Cognito user pool '${POOL_NAME}'"
POOL_ID="$(aws_ cognito-idp list-user-pools --max-results 60 \
  --query "UserPools[?Name=='${POOL_NAME}'].Id | [0]" --output text)"
if [[ "$POOL_ID" == "None" || -z "$POOL_ID" ]]; then
  POOL_ID="$(aws_ cognito-idp create-user-pool \
    --pool-name "$POOL_NAME" \
    --username-attributes email \
    --username-configuration CaseSensitive=false \
    --auto-verified-attributes email \
    --mfa-configuration OFF \
    --policies 'PasswordPolicy={MinimumLength=10,RequireUppercase=true,RequireLowercase=true,RequireNumbers=true,RequireSymbols=false,TemporaryPasswordValidityDays=7}' \
    --account-recovery-setting 'RecoveryMechanisms=[{Priority=1,Name=verified_email}]' \
    --verification-message-template '{"DefaultEmailOption":"CONFIRM_WITH_CODE","EmailSubject":"Your Vaidya verification code","EmailMessage":"Your Vaidya verification code is {####}"}' \
    --admin-create-user-config AllowAdminCreateUserOnly=false \
    --email-configuration EmailSendingAccount=COGNITO_DEFAULT \
    --schema 'Name=email,AttributeDataType=String,Required=true,Mutable=true' \
    --deletion-protection ACTIVE \
    --query UserPool.Id --output text)"
  echo "created pool ${POOL_ID}"
else
  echo "pool exists: ${POOL_ID} (left unchanged)"
fi

say "Cognito app client '${CLIENT_NAME}'"
CLIENT_ID="$(aws_ cognito-idp list-user-pool-clients --user-pool-id "$POOL_ID" --max-results 60 \
  --query "UserPoolClients[?ClientName=='${CLIENT_NAME}'].ClientId | [0]" --output text)"
if [[ "$CLIENT_ID" == "None" || -z "$CLIENT_ID" ]]; then
  CLIENT_ARGS=(
    --user-pool-id "$POOL_ID"
    --client-name "$CLIENT_NAME"
    --no-generate-secret                      # browser app: a client secret cannot be kept secret
    --explicit-auth-flows ALLOW_USER_SRP_AUTH ALLOW_REFRESH_TOKEN_AUTH
    --prevent-user-existence-errors ENABLED   # no "user not found" account enumeration
    --enable-token-revocation
    --id-token-validity 60 --access-token-validity 60 --refresh-token-validity 30
    --token-validity-units 'AccessToken=minutes,IdToken=minutes,RefreshToken=days'
    --read-attributes email email_verified
    --write-attributes email
  )
  if [[ -n "${COGNITO_DOMAIN_PREFIX:-}" ]]; then
    # Only needed for the Cognito hosted UI / social login (OAuth code flow).
    CLIENT_ARGS+=(
      --callback-urls "$APP_URL" "$LOCAL_URL"
      --logout-urls "$APP_URL" "$LOCAL_URL"
      --allowed-o-auth-flows code
      --allowed-o-auth-scopes openid email profile
      --allowed-o-auth-flows-user-pool-client
      --supported-identity-providers COGNITO
    )
  fi
  CLIENT_ID="$(aws_ cognito-idp create-user-pool-client "${CLIENT_ARGS[@]}" \
    --query UserPoolClient.ClientId --output text)"
  echo "created app client ${CLIENT_ID}"
else
  echo "app client exists: ${CLIENT_ID} (left unchanged)"
fi

if [[ -n "${COGNITO_DOMAIN_PREFIX:-}" ]]; then
  say "Cognito hosted-UI domain '${COGNITO_DOMAIN_PREFIX}'"
  EXISTING="$(aws_ cognito-idp describe-user-pool-domain --domain "$COGNITO_DOMAIN_PREFIX" \
    --query DomainDescription.UserPoolId --output text 2>/dev/null || true)"
  if [[ "$EXISTING" == "$POOL_ID" ]]; then
    echo "domain exists"
  else
    aws_ cognito-idp create-user-pool-domain --domain "$COGNITO_DOMAIN_PREFIX" --user-pool-id "$POOL_ID" >/dev/null
    echo "created https://${COGNITO_DOMAIN_PREFIX}.auth.${REGION}.amazoncognito.com"
  fi
fi

# ------------------------------------------------------- 2. Secrets Manager
SECRET_ARN=""
if [[ -n "$SECRETS_FILE" ]]; then
  say "Secrets Manager secret '${SECRET_NAME}'"
  [[ -f "$SECRETS_FILE" ]] || { echo "secrets file not found: $SECRETS_FILE" >&2; exit 1; }
  # Validate it is a JSON object containing OPENAI_API_KEY, without printing any value.
  PY=""
  for cand in python3 python py; do
    if command -v "$cand" >/dev/null 2>&1 && "$cand" -c "import json" >/dev/null 2>&1; then PY="$cand"; break; fi
  done
  [[ -n "$PY" ]] || { echo "python is needed to validate the secrets file" >&2; exit 1; }
  "$PY" - "$SECRETS_FILE" <<'PYEOF'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert isinstance(d, dict), "secrets file must be a JSON object"
missing = [k for k in ("OPENAI_API_KEY",) if not str(d.get(k, "")).strip() or "REPLACE" in str(d.get(k))]
assert not missing, f"fill in real values for: {', '.join(missing)}"
print("secrets file OK; keys:", ", ".join(sorted(d)))
PYEOF
  if aws_ secretsmanager describe-secret --secret-id "$SECRET_NAME" >/dev/null 2>&1; then
    SECRET_ARN="$(aws_ secretsmanager put-secret-value --secret-id "$SECRET_NAME" \
      --secret-string "file://${SECRETS_FILE}" --query ARN --output text)"
    echo "updated secret (new version)"
  else
    SECRET_ARN="$(aws_ secretsmanager create-secret --name "$SECRET_NAME" \
      --description "Vaidya server API keys (read at start-up by the backend)" \
      --secret-string "file://${SECRETS_FILE}" --query ARN --output text)"
    echo "created secret"
  fi
  echo "Now delete the local secrets file:  shred -u '${SECRETS_FILE}'  (or rm)"
else
  SECRET_ARN="$(aws_ secretsmanager describe-secret --secret-id "$SECRET_NAME" \
    --query ARN --output text 2>/dev/null || true)"
  [[ -n "$SECRET_ARN" ]] || echo "No secrets file given and secret '${SECRET_NAME}' does not exist yet (skipping)."
fi

# --------------------------------------------------------------- 3. IAM policy
if [[ -n "$SECRET_ARN" && "$SECRET_ARN" != "None" ]]; then
  say "IAM policy '${POLICY_NAME}' (read this one secret only)"
  POLICY_ARN="arn:aws:iam::${ACCOUNT_ID}:policy/${POLICY_NAME}"
  if aws_ iam get-policy --policy-arn "$POLICY_ARN" >/dev/null 2>&1; then
    echo "policy exists: ${POLICY_ARN}"
  else
    DOC="$(printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["secretsmanager:GetSecretValue"],"Resource":"%s"}]}' "$SECRET_ARN")"
    aws_ iam create-policy --policy-name "$POLICY_NAME" --policy-document "$DOC" >/dev/null
    echo "created ${POLICY_ARN}"
  fi
  if [[ -n "${ROLE_NAME:-}" ]]; then
    aws_ iam attach-role-policy --role-name "$ROLE_NAME" --policy-arn "$POLICY_ARN"
    echo "attached to role ${ROLE_NAME}"
  else
    echo "Attach it to the EC2 instance role:"
    echo "  aws iam attach-role-policy --role-name <INSTANCE_ROLE> --policy-arn ${POLICY_ARN}"
  fi
fi

# ---------------------------------------------- 4. Metadata hop limit (containers)
if [[ -n "${INSTANCE_ID:-}" ]]; then
  say "EC2 metadata hop limit -> 2 on ${INSTANCE_ID}"
  aws_ ec2 modify-instance-metadata-options --instance-id "$INSTANCE_ID" \
    --http-tokens required --http-put-response-hop-limit 2 --http-endpoint enabled >/dev/null
  echo "done (IMDSv2 stays required; hop limit 2 lets Docker containers reach the instance role)"
else
  echo
  echo "NOTE: containers on EC2 can only use the instance role if the metadata hop limit is 2:"
  echo "  aws ec2 modify-instance-metadata-options --instance-id <ID> --http-tokens required --http-put-response-hop-limit 2"
fi

# ---------------------------------------------------------------- summary
say "Put these in the server's .env (they are identifiers, not secrets)"
cat <<EOF
AWS_REGION=${REGION}
AWS_SECRET_NAME=${SECRET_NAME}
COGNITO_REGION=${REGION}
COGNITO_USER_POOL_ID=${POOL_ID}
COGNITO_APP_CLIENT_ID=${CLIENT_ID}
EOF
echo
echo "For local development, fronteend-1/.env.local needs:"
cat <<EOF
NEXT_PUBLIC_COGNITO_REGION=${REGION}
NEXT_PUBLIC_COGNITO_USER_POOL_ID=${POOL_ID}
NEXT_PUBLIC_COGNITO_CLIENT_ID=${CLIENT_ID}
EOF
echo
echo "Reminder: Cognito's built-in e-mail sender is limited (about 50 e-mails/day). For real"
echo "traffic, switch the pool to Amazon SES in the Cognito console."

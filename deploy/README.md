# Deploying to AWS (single EC2 box, Docker Compose)

Sized for about 10 concurrent users. No Kubernetes, no microservices: one
instance runs Caddy (HTTPS), the Next.js frontend, the FastAPI backend, Postgres
and a small Redis cache. The knowledge graph is an in-process file
(`graph.json`) and Chroma is embedded, so there is no graph or vector database
service to operate.

```
Internet -> Caddy :443 --+-> frontend  (vaidya.supratik24.tech)
                         +-> backend   (vaidya-api.supratik24.tech) -> Postgres, Redis (private network)
                                                                    -> OpenAI API (outbound)
Sign-in: Amazon Cognito.  API keys: AWS Secrets Manager (read by the backend at start-up).
```

> I (Claude) could not deploy this. I have no AWS access, and Docker was not
> running on the dev machine, so the Dockerfiles and Caddyfile are **not
> build-tested**. `docker compose config` passes for both compose files. Do the
> first build on the server and expect to fix small things.

## What you must do yourself

1. **Rotate the OpenAI key.** The key pasted into chat is exposed. Create a new
   one at platform.openai.com, delete the old one, and set a monthly budget cap.
2. **AWS account**: create the instance, security group, Elastic IP, S3 bucket
   and IAM role below.
3. **DNS** (managed outside AWS, at your DNS provider): two `A` records pointing at
   the Elastic IP: `vaidya.supratik24.tech` (app) and `vaidya-api.supratik24.tech`
   (API). Caddy cannot get certificates until both resolve.
4. **Cognito + secrets**: run `deploy/aws-setup.sh` (section 1b) once. It creates the
   user pool and app client, stores the API keys in Secrets Manager, and prints the
   IDs to copy into `.env`.
5. Fill in `.env` on the server (see `deploy/.env.prod.example`).

## 1. AWS resources

**Instance**: Ubuntu 24.04 LTS, `t3.medium` (2 vCPU, 4 GB), 30 GB gp3 root
volume, an Elastic IP attached. The memory limits in `docker-compose.prod.yml`
total about 2.8 GB, leaving headroom for the OS. `t3.small` (2 GB) is too tight
for the Next.js build.

**Security group** (inbound only):

| Port | Source | Why |
|------|--------|-----|
| 80, 443 (TCP), 443 (UDP) | 0.0.0.0/0 | Caddy (80 is needed for certificate issuance and redirect) |
| 22 | **your IP /32** | SSH |

Nothing else. Postgres, Redis and the API port are never published to the host.
(Docker bypasses `ufw`, so the security group is the real firewall.)

**S3 bucket** for backups: private, block all public access, default encryption
on, plus a lifecycle rule that expires objects under `vaidya/` after 14 to
30 days.

**IAM role** for the instance (instance profile, so no keys on disk), least
privilege, replace `YOUR-BUCKET`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject"],
      "Resource": "arn:aws:s3:::YOUR-BUCKET/vaidya/*"
    }
  ]
}
```

(`PutObject` only: a compromised server cannot read or delete old backups.
Restore from your own admin credentials.)

## 1b. Sign-in (Cognito) and secrets (Secrets Manager)

Run from your own machine, where the AWS CLI is logged in. It is idempotent.

```bash
cp deploy/secrets.example.json deploy/secrets.json   # gitignored; fill in real values
# edit deploy/secrets.json: a NEW OpenAI key (+ Tavily / Unsplash keys if used)
ROLE_NAME=<ec2-instance-role> INSTANCE_ID=<i-...> bash deploy/aws-setup.sh deploy/secrets.json
rm deploy/secrets.json
```

What it creates (region `ap-southeast-2` unless `AWS_REGION` is set):

- **Cognito user pool** `vaidya-users`: e-mail sign-in, e-mail verification code,
  password of 10+ characters with upper, lower and a digit, account recovery by
  e-mail, deletion protection on.
- **App client** `vaidya-web`: no client secret (browser app), SRP password
  sign-in and refresh tokens only, 60-minute ID/access tokens, 30-day refresh.
  The bundled login screen talks to Cognito directly, so no hosted-UI domain or
  OAuth is needed. Set `COGNITO_DOMAIN_PREFIX` only if you want the hosted UI;
  the callback/logout URLs are then `https://vaidya.supratik24.tech` and
  `http://localhost:3000`.
- **Secret** `vaidya/prod` (JSON of env-var names to values). The backend reads it
  at start-up when `AWS_SECRET_NAME` is set, so `OPENAI_API_KEY`, `TAVILY_API_KEY`,
  `UNSPLASH_ACCESS_KEY` and `INGEST_TOKEN` never sit in a file on the server.
  A value already set in the real environment wins over the secret.
- **IAM policy** `vaidya-read-secret`: `secretsmanager:GetSecretValue` on that one
  secret. Attach it to the instance role (the script does so if `ROLE_NAME` is set).
- **Metadata hop limit 2** on the instance (`INSTANCE_ID`): Docker containers sit one
  network hop behind the host, so with the default limit of 1 they cannot reach the
  instance role and the backend fails at start-up with "Could not load secret".

The script prints `COGNITO_USER_POOL_ID` and `COGNITO_APP_CLIENT_ID` for `.env`.
Cognito's built-in e-mail sender is capped (about 50 messages a day); move the
pool to Amazon SES before real traffic.

To rotate a key later: edit the secret in Secrets Manager (or re-run the script
with an updated file), then `docker compose -f docker-compose.prod.yml restart backend`.

## 2. Prepare the host (once)

```bash
ssh ubuntu@<elastic-ip>
curl -fsSL https://raw.githubusercontent.com/<you>/<repo>/main/deploy/ec2-bootstrap.sh -o bootstrap.sh
bash bootstrap.sh        # Docker, AWS CLI, 2 GB swap, auto security updates, backup cron
exit && ssh ubuntu@<elastic-ip>   # re-login to pick up the docker group
```

## 3. Get the code and configure

```bash
cd /opt/vaidya
git clone https://github.com/<you>/<repo>.git .
cp deploy/.env.prod.example .env
chmod 600 .env
nano .env                # domains, AWS_SECRET_NAME, Cognito IDs, POSTGRES_PASSWORD
openssl rand -hex 24     # use for POSTGRES_PASSWORD
```

`.env` is read by `docker compose` for variable substitution. It is gitignored,
so keep it only on the server. Compose refuses to start if a required value is
missing.

## 4. First-time setup order

```bash
cd /opt/vaidya
docker compose -f docker-compose.prod.yml build              # backend + frontend images

# Build the knowledge graph + vector index (uses the OpenAI key from Secrets Manager, costs a small
# amount; see "Costs"). Run BEFORE the backend is started.
docker compose -f docker-compose.prod.yml --profile ingest run --rm ingest

docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml ps                 # wait for "healthy"
curl -fsS https://vaidya-api.supratik24.tech/health
```

Then open `https://vaidya.supratik24.tech`, create an account (Cognito e-mails a
verification code), sign in and send a chat message.

**Re-ingesting later** (new data in `data/`): Chroma must not be written by two
processes, so stop the backend first:

```bash
docker compose -f docker-compose.prod.yml stop backend
docker compose -f docker-compose.prod.yml --profile ingest run --rm ingest
docker compose -f docker-compose.prod.yml start backend
```

`POST /ingest` is blocked at Caddy and disabled in the backend unless
`INGEST_TOKEN` is set; use the CLI.

## 5. Operations

```bash
docker compose -f docker-compose.prod.yml logs -f backend
# update to a new version:
git pull
docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml up -d
```

- **One uvicorn worker, on purpose.** Chroma's embedded client and the in-process
  upload job pool are single-process designs; sync endpoints already run in a
  thread pool, which handles ~10 users. Do not raise `--workers` without moving
  the vector store and upload queue out of process.
- **Backups**: `deploy/backup.sh` runs nightly at 03:00 UTC from cron
  (`/etc/cron.d/vaidya-backup`). It uploads a Postgres dump, `vector_store`
  (Chroma + `graph.json`) and `uploads` (medical documents, so S3 SSE is on).
  Test it once by hand: `bash deploy/backup.sh` and check the bucket.
  The vector store is also fully rebuildable by the ingest job.
- **Restore Postgres**: `gunzip -c postgres.sql.gz | docker compose -f docker-compose.prod.yml exec -T postgres psql -U rag -d ragchat`.
- **Restore volumes**: `docker run --rm -v vaidya_vector_store:/dst -v $PWD:/in alpine tar xzf /in/vector_store.tar.gz -C /dst` (backend stopped).
- **Logs** rotate (10 MB x 3 per container). Watch disk with `df -h`.
- Add a free uptime check on `https://vaidya-api.supratik24.tech/health`, and an AWS
  billing alarm.

## Costs (rough, verify on the AWS pricing page)

- `t3.medium` on-demand about $30 to $40 per month depending on region, plus
  about $3 for the 30 GB volume, about $3.6 for the Elastic IP, and small S3 and
  data-transfer charges: roughly **$40 to $55 per month**. A 1-year commitment
  lowers the instance cost.
- OpenAI: the one-time ingest is small (embeddings plus extraction on a
  ~2 MB book, typically cents to well under a few dollars on the mini models).
  Ongoing cost scales with chat volume; set a hard monthly limit in the OpenAI
  dashboard.
- Secrets Manager: about $0.40 per secret per month plus a few cents per 10,000 API
  calls (one read per backend start). Cognito: the first 10,000 monthly active
  users are free (check current pricing).

## Security notes

- API keys live in AWS Secrets Manager, read by the backend through the instance
  role; the server `.env` (mode 600) only holds identifiers and the Postgres
  password. Nothing secret is in git.
- The OpenAI key reaches the backend only, never the frontend container.
- The Cognito app client has no secret, so the frontend bundle contains no credentials.
- Caddy returns 404 for `/ingest`, `/docs`, `/redoc` and `/openapi.json` on the
  API domain, and caps request bodies at 25 MB (20 MB per file plus overhead).
  Several large files in one request may need `max_size` raised in
  `deploy/Caddyfile`.

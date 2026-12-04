#!/usr/bin/env bash
# Nightly backup: Postgres dump + vector_store (Chroma + graph.json) + uploads -> S3.
# Run from cron on the EC2 host (see deploy/ec2-bootstrap.sh). Needs the `aws` CLI
# and an instance role / credentials allowed to put objects in $S3_BACKUP_BUCKET.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
set -a; . ./.env; set +a
: "${S3_BACKUP_BUCKET:?S3_BACKUP_BUCKET is not set in .env}"

COMPOSE=(docker compose -f docker-compose.prod.yml)
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$ROOT/backups/$STAMP"
mkdir -p "$OUT"
umask 077

# 1) Postgres (logical dump, consistent while the app is running)
"${COMPOSE[@]}" exec -T postgres pg_dump -U rag -d ragchat --no-owner | gzip > "$OUT/postgres.sql.gz"

# 2) vector_store and uploads. Taken at a quiet hour; the vector store is also
#    fully rebuildable with the ingest job (only per-session upload vectors
#    are not), and upload vectors are rebuilt on re-upload.
for vol in vector_store uploads; do
  docker run --rm -v "vaidya_${vol}:/src:ro" -v "$OUT:/out" alpine:3.20 \
    tar czf "/out/${vol}.tar.gz" -C /src .
done

# 3) Ship to S3 (server-side encrypted; uploads contain medical documents)
aws s3 cp "$OUT" "s3://${S3_BACKUP_BUCKET}/vaidya/${STAMP}/" --recursive --sse AES256 \
  ${AWS_REGION:+--region "$AWS_REGION"}

# 4) Keep 3 days locally. Remote retention: S3 lifecycle rule (see deploy/README.md).
find "$ROOT/backups" -mindepth 1 -maxdepth 1 -type d -mtime +3 -exec rm -rf {} +
echo "backup $STAMP ok"

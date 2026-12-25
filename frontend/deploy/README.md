# Local two-replica staging

Run from the directory containing this deploy folder. Use staging data and configure
public client variables before building. Never include service keys in client builds.
Both replicas use the same image so chunk IDs match. Set STAGE_PORT to avoid port conflicts.

```sh
npm ci
npm run build
mkdir -p public
docker build -t asklytics-stage -f deploy/Dockerfile .
docker compose -f deploy/compose.yaml up -d
curl -f http://127.0.0.1:${STAGE_PORT:-8180}/
docker compose -f deploy/compose.yaml stop web1
# Allow two health intervals before probing again.
sleep 22
curl -f http://127.0.0.1:${STAGE_PORT:-8180}/
docker compose -f deploy/compose.yaml down
```

Only the frontend is replicated. The edge does not retry writes. Keep API state
and durable jobs outside these containers. Add TLS before any external exposure.

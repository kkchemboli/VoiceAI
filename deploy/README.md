# Two-VM deployment

This folder splits the original single-host `docker-compose.yml` into the target layout:

- **VM1** (`deploy/vm1`): API control plane, frontend, Celery dispatcher (`celery-worker`, default queue), optional voice-agent workers, observability (otel-collector, Prometheus, Loki, Alertmanager, Grafana, ops-login).
- **VM2** (`deploy/vm2`): outbound voice-agent workers + Celery dialer workers (`-Q dial`).
- **Shared (external)**: managed Redis, Supabase, LiveKit, SIP/telephony provider.

The root `docker-compose.yml` remains the all-in-one/local stack.

## Prereqs

- Managed Redis reachable from both VMs (TLS recommended, e.g. `rediss://:PASSWORD@host:6380/0`).
- VM2 can reach VM1's OTLP port `4317` over a private network (VPC/VPN/private IP). Do **not** expose 4317 publicly.
- Supabase/LiveKit/SIP credentials ready.

## VM1

```bash
cp deploy/vm1/.env.example deploy/vm1/.env
# edit deploy/vm1/.env (REDIS_URL, Supabase/LiveKit, APP_*, GRAFANA_ADMIN_PASSWORD, OTEL_BIND_IP=<VM1-private-ip>, VOICE_AGENT_NAME, etc.)

docker compose --env-file deploy/vm1/.env -f deploy/vm1/docker-compose.yml up -d --build
```

Optional VM1 voice capacity (disabled by default, profile `voice-agent`):

```bash
docker compose --env-file deploy/vm1/.env -f deploy/vm1/docker-compose.yml --profile voice-agent up -d --build --scale voice-agent=1
```

Checks:
- `curl -s http://localhost:8080/health` (frontend nginx)
- `docker compose -f deploy/vm1/docker-compose.yml exec api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health/ready').read())"`
- Grafana: SSH tunnel then `http://localhost:3000` (see root README).

## VM2

```bash
cp deploy/vm2/.env.example deploy/vm2/.env
# edit deploy/vm2/.env (same REDIS_URL/Supabase/LiveKit/MAX_CONCURRENT_CALLS/VOICE_AGENT_NAME as VM1; OTEL_EXPORTER_OTLP_ENDPOINT=http://<VM1-private-ip>:4317)

docker compose --env-file deploy/vm2/.env -f deploy/vm2/docker-compose.yml up -d --build --scale voice-agent=2 --scale celery-dialer=1
```

Scale workers as needed (`--scale voice-agent=N --scale celery-dialer=M`). To route outbound jobs only to specific workers, give them the same `VOICE_AGENT_NAME` and make the dispatcher target it (use a unique name only for isolated testing).

## Notes

- `MAX_CONCURRENT_CALLS` must be identical everywhere (dispatcher enforces the SIP channel cap via Redis/Supabase).
- `VOICE_AGENT_NAME` must be the same on workers that should share outbound-call routing (and match the dispatcher target). Use a unique name only for isolated testing.
- API `/health/ready` now fails (503) if Redis is unreachable; this surfaces bad managed-Redis config early.
- Voice-agent capacity is controlled by `VOICE_NUM_IDLE_PROCESSES` / `VOICE_LOAD_THRESHOLD` (not a hard max-concurrency setting).
- Keep Grafana/Alertmanager bound to localhost and access via SSH tunnel. Put the dashboard behind HTTPS.
- Alertmanager on VM1 posts to the VM1 API (`/internal/alerts`) — keep API+alertmanager on VM1.

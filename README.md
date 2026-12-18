# AI Voice Agent

An AI-powered outbound calling and inbound telephony platform that lets a human-like voice agent
converse with prospects over the phone for the institute. The agent answers or
dials calls in Hinglish, uses RAG-backed knowledge, books appointments via Cal.com, and delivers
call summaries to WhatsApp and Telegram.

The project is split into independently deployable services: a FastAPI control plane, a LiveKit
voice-agent worker, Celery for asynchronous call work, a React admin panel, and a full
OpenTelemetry observability stack.

## Highlights

- **Inbound & outbound calling** over LiveKit rooms, integrated with SIP trunks (Vobiz / Twilio / Telnyx).
- **Durable outbound dialing** — calls are persisted in Supabase, claimed atomically by the
  `claim_outbound_calls` database RPC (`FOR UPDATE SKIP LOCKED`), and dispatched only inside the
  configured calling window (`CALLING_WINDOW_START_HOUR`–`CALLING_WINDOW_END_HOUR` in `TZ`;
  defaults 08:00–20:00 Asia/Kolkata).
- **Campaign dialing from Google Sheets** — one-click sequential dialing of every lead in a sheet.
- **Human-like conversation** — Sarvam AI (STT/TTS), OpenAI LLM, Silero VAD, prompt-driven per-turn language mirroring (Hinglish/English), audio stability patches.
- **RAG knowledge engine** — answers grounded in the Supabase knowledge base, retrieved per turn.
- **Automatic call summaries** — delivered to Telegram, WhatsApp (admin + customer), and stored as call logs.
- **Admin panel** — dashboard, call logs, knowledge base editor, calendar, agent prompt configuration, and outbound campaign controls.
- **Observable by design** — OpenTelemetry metrics/logs go to Prometheus/Loki; complete voice-agent traces, including LLM and tool context, go to Langfuse.

## Architecture

| Service | Process | Responsibility |
| --- | --- | --- |
| `api` | Uvicorn/FastAPI | HTTP control plane: call queueing, configuration, knowledge base, call logs, calendar, health endpoints |
| `voice-agent` | LiveKit worker (`agent.py`) | LiveKit voice sessions, conversation orchestration, STT/TTS, booking & transfer tools, RAG |
| `celery-worker` | Celery worker (vm1) | Asynchronous work: campaign lead import and the event-driven dispatch. **The only dispatcher.** |
| `celery-dialer` | Celery worker on the `dial` queue (vm2) | Outbound call execution (via LiveKit SIP); waits only until the call is answered. Never dispatches. |
| `redis` | Redis 7 | Celery broker, short-lived coordination state, distributed bulk-import lock |
| `frontend` | Nginx + static build | React/Vite admin panel; proxies `/api` to the `api` service |
| `otel-collector` | OpenTelemetry collector | Receives OTLP, fans out to Prometheus, Loki, and Langfuse traces |
| `prometheus` / `loki` / `langfuse` | Metrics, logs, LLM trace stores | Observability backends |
| `grafana` | Dashboards | Visualizes metrics and logs |

Runtime boundaries, contracts, and configuration ownership are documented in
[`docs/container-service-boundaries.md`](docs/container-service-boundaries.md) and
[`SERVICE_CONTRACTS.yaml`](SERVICE_CONTRACTS.yaml).

**Single-dispatcher design:** only the `celery-worker` VM runs `dispatch_pending_calls` and
holds the Redis `dispatch:lock`; the `celery-dialer` VM only consumes the `dial` queue. One
dispatcher is enough (and is the intended design) for this deployment: with a single
dispatcher, a Redis lock expiring mid-run cannot cause two runs to over-dispatch past
`MAX_CONCURRENT_CALLS`, because there is no second dispatcher to take over. Another dispatcher
is not required. Only if you ever run dispatch from more than one VM does the lock stop being
sufficient, and the count-and-claim decision should move into one atomic database transaction.

## Tech Stack

- **Backend:** Python 3.12, FastAPI, Uvicorn, Pydantic, Celery, Redis
- **Voice:** LiveKit Agents + LiveKit API, Sarvam AI (STT/TTS), OpenAI (LLM + embeddings), Silero VAD, Groq
- **Data:** Supabase (durable records: calls, config, knowledge), Google Sheets (leads)
- **Calendar:** Cal.com (booking availability + appointments)
- **Search:** faiss-cpu + a custom RAG engine
- **Frontend:** React 18, TypeScript, Vite, lucide-react, pdfjs-dist
- **Observability:** OpenTelemetry SDK/OTLP, Prometheus, Loki, Langfuse, Grafana
- **Deployment:** Docker Compose, multi-stage Dockerfiles, git

## Repository Layout

```
.
├── backend/
│   ├── main.py                 # FastAPI control-plane application
│   ├── agent.py                # LiveKit voice-agent worker (entrypoint)
│   ├── core/                   # Config, observability, agent, router, autocut, patches
│   ├── prompts/                # System prompts & greetings (the prompt owns conversation behaviour)
│   ├── rag/                    # RAG engine
│   ├── services/               # Celery worker, bulk dialer, Vobiz outbound, calendar, Supabase, WhatsApp, runtime config
│   ├── tools/                  # Calendar tools, transfer & end-call functions
│   ├── utils/                  # Phone normalizer, distributed lock, safe paths
│   └── README.md               # Standalone voice-agent docs
├── frontend/                   # React + Vite admin panel
├── docs/                       # Design notes (not part of implementation)
├── grafana/                    # Dashboards + provisioning
├── Dockerfile.backend          # Split multi-target backend image (api / voice-agent / celery-worker)
├── Dockerfile.frontend         # Independent frontend image
├── docker-compose.yml          # Full service stack
├── docker-compose.redis.yml    # Redis-only stack
├── SERVICE_CONTRACTS.yaml      # Service-level contracts
└── otel-collector-config.yaml  # OTLP -> Prometheus / Loki / Langfuse
```

## Prerequisites

- Python 3.12 (backend), Node 20 (frontend)
- A [LiveKit Cloud](https://livekit.io) account (rooms, SIP, agent dispatch)
- [Supabase](https://supabase.com) project (call logs, config, knowledge base)
- API keys: OpenAI, Sarvam AI, and optionally Groq
- Cal.com account (booking) and a Google Sheet (campaign leads)
- Docker + Docker Compose for containerized deployment

## Environment Configuration

Copy `backend/.env.example` to `backend/.env` and fill in the values:

| Variable | Purpose |
| --- | --- |
| `LIVEKIT_URL` / `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` | LiveKit Cloud connection + SIP |
| `LIVEKIT_SIP_OUTBOUND_TRUNK_ID` / `LIVEKIT_SIP_ROOM` | Outbound SIP trunk and room prefix |
| `OPENAI_API_KEY` / `OPENAI_LLM_MODEL` | Conversation LLM + RAG embeddings (default `gpt-4.1-mini`) |
| `SARVAM_API_KEY` | Sarvam AI STT/TTS |
| `SARVAM_STT_MODEL` / `SARVAM_TTS_MODEL` / `SARVAM_TTS_SPEAKER` / `SARVAM_TTS_PACE` | Voice models and voice (defaults `saaras:v3` / `bulbul:v3` / `roopa` / `1.05`) |
| `LLM_TEMPERATURE` / `TTS_TEMPERATURE` | Conversation LLM / TTS temperatures (defaults `0.1` / `0.6`) |
| `CALLING_WINDOW_START_HOUR` / `CALLING_WINDOW_END_HOUR` | Outbound dialling window in `TZ` (defaults 8–20) |
| `ALLOW_FAKE_CALENDAR` | `true` only for local dev: without `CAL_API_KEY` the agent/API refuse to start instead of silently booking against a fake calendar |
| `GROQ_API_KEY` / `GROQ_LLM_MODEL` | Groq STT/LLM (optional) |
| `SUPABASE_URL` / `SUPABASE_KEY` | Durable storage and agent configuration |
| `CAL_API_KEY` / `CAL_EVENT_ID` | Cal.com booking (required unless `ALLOW_FAKE_CALENDAR=true`) |
| `CAL_ATTENDEE_EMAIL_DOMAIN` | Domain for synthesized Cal.com attendee emails (default `example.com`) |
| `GOOGLE_SHEET_URL` | Campaign lead sheet (runtime-configurable from the admin panel) |
| `DEFAULT_TRANSFER_NUMBER` | Number used for warm transfers / admin WhatsApp summary / monitoring alerts |
| `ZIPER_ACCESS_TOKEN` / `ZIPER_INSTANCE_ID` | Ziper.io WhatsApp: admin call summaries and monitoring alerts |
| `SUPABASE_URL` / `SUPABASE_KEY` | Used by ops-login to load per-user identities/roles from `public.ops_users` (required for sign-in) |
| `CLOUDFLARE_TUNNEL_TOKEN` | Only for a named/stable Cloudflare Tunnel. Not needed for the default free Quick Tunnel (`trycloudflare.com`). |
| `COOKIE_SECURE` | `true` (default) sets `__Host-ops_session` with `Secure`; set `false` only for local plain-HTTP development |
| `TRUST_PROXY_HEADERS` | `true` (default) trusts `CF-Connecting-IP` / `X-Forwarded-For` for login rate limiting behind Cloudflare/nginx |
| `LOGIN_MAX_FAILURES` / `LOGIN_FAILURE_WINDOW_SECONDS` | Failed-login rate limit (defaults: 5 failures per 900 seconds per client IP) |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Call summary reports |
| `REDIS_URL` | Celery broker, RAG index cache and build lock, runtime config store (default `redis://localhost:6379/0`) |
| `CORS_ALLOWED_ORIGINS` | Comma-separated browser origins allowed to call the API. Default is the localhost allowlist (`http://localhost:8080`); for a Quick Tunnel set the exact `https://<...>` origin instead of `*`. The deployed SPA is same-origin through nginx, so CORS is not needed in production. |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_BASE_URL` | Langfuse project credentials and region/self-hosted URL for voice-agent traces |

Secrets are injected at runtime only; they are never baked into images or committed.
`.dockerignore` enforces the second half: without it a `COPY . .` in the image
build would put `backend/.env` into a layer, where deleting the file afterwards
would not remove the credential.

## Local Development

### Backend

```bash
cd backend
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt

# API control plane
uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Voice agent (connects to your LiveKit Cloud room)
python agent.py dev

# Celery workers (for outbound campaign queue)
celery -A services.celery_worker.app worker --loglevel=info
celery -A services.celery_worker.app worker -Q dial --loglevel=info
```

### Frontend

```bash
cd frontend
npm install
npm run dev          # http://localhost:5173, proxies /api to localhost:8000
```

## Docker Deployment

Run the full stack (API, voice agent, Celery, Redis, frontend, and the observability stack):

```bash
cp backend/.env.example .env   # then fill in real values
docker compose up -d --build
```

If you only need Redis (Celery broker) locally:

```bash
docker compose -f docker-compose.redis.yml up -d
```

### Service targets

The backend image (`Dockerfile.backend`) exposes multiple runtime targets:

```bash
docker build -f Dockerfile.backend --target api -t ai-voice-agent-api .
docker build -f Dockerfile.backend --target voice-agent -t ai-voice-agent .
docker build -f Dockerfile.backend --target celery-worker -t ai-voice-agent-celery .
```

## Outbound Campaign Flow

1. In the admin panel, save a public **Google Sheets** URL (or set `GOOGLE_SHEET_URL`).
2. Click **Start Massive Sequential Dialing** → the API enqueues `import_campaign_leads`.
3. A distributed Redis lock prevents concurrent imports; each valid row whose number is not
   already in the queue is inserted into Supabase as a `pending` call.
4. The dispatcher (`dispatch_pending_calls`) runs on events, not on a clock: when leads are
   added, when a dial ends without an answer, when a voice-agent job ends, and when a voice
   agent starts. **Only inside the configured calling window** (`CALLING_WINDOW_START_HOUR`–
   `CALLING_WINDOW_END_HOUR` in `TZ`; defaults 08:00–20:00 Asia/Kolkata; outside it, it books one
   run for the next window opening), it
   counts free lines and asks the `claim_outbound_calls(p_limit)` database RPC for the next
   eligible calls. The RPC selects `pending`/`expired` rows ordered by `created_at` with
   `FOR UPDATE SKIP LOCKED`, marks them `queued` in one atomic statement, and returns only what
   this dispatcher may send, so two dispatchers cannot claim and start the same call. It sends
   one dial task per claimed row, never more calls queued, ringing or live than
   `MAX_CONCURRENT_CALLS` (your SIP plan's channel limit, default 3). A Redis lock still lets one
   run count and claim lines at a time. It is the only producer of dial tasks. Two one-shot
   follow-ups cover what no event reports: a task not started within 2 minutes is dropped, and
   about 3 minutes after queueing a dispatch returns its row to `pending` and dials it again; about
   11 minutes after an answer a dispatch frees the line if the agent died mid-call.
5. `process_outbound_call` claims the record (queued → calling), waits for a voice agent to join
   the room (if none is free within 15 s the row goes back to `pending` and the number never
   rings), dials via LiveKit SIP + Vobiz
   and waits until the call is answered (`answered`) or fails (`busy`, `no_answer`, `declined`,
   `invalid_number`, `failed`). It is retried only if the dial request was never sent.
6. The `voice-agent` runs the conversation, marks the record `success` when it ends, then wakes
   the dispatcher so the freed line takes the next lead.

Calls can also be added manually (`/api/outbound/call`) or in batches (`/api/outbound/batch`); the API wakes the dispatcher, which dials them as soon as a line is free.

**Database prerequisites:** apply `supabase/migrations/20261128000200_claim_outbound_calls.sql`
to the Supabase project **before** deploying the `celery-worker` image. The worker falls back to the
older per-row conditional claim when the RPC is missing, but the atomic batch claim is only active
once the migration is applied. The function grants `EXECUTE` only to `service_role`, so the worker's
`SUPABASE_KEY` must be a service-role key, not the public/publishable key. Keep
`MAX_CONCURRENT_CALLS` at or below the RPC's 100-row per-call ceiling.

## Telephony Integration

The agent relies purely on LiveKit audio rooms, so it works with any SIP carrier (Vobiz, Twilio,
Telnyx). Configure an inbound trunk + dispatch rule on LiveKit Cloud to route incoming PSTN calls
into the agent's room; outbound calls are dialed through `LIVEKIT_SIP_OUTBOUND_TRUNK_ID`. See
`backend/README.md` for a step-by-step Vobiz setup guide.

## Observability

All services emit OTLP to the `otel-collector`, which sends logs to **Loki** and metrics to
**Prometheus**. The voice agent also emits LiveKit session, LLM, tool, and call spans; the collector
stores each completed voice-call trace in **Langfuse**. Grafana visualizes the Prometheus and Loki
signals.

- FastAPI: metrics (`/metrics`) and request ID headers
- Voice agent: call-correlated LLM traces in Langfuse, plus metrics; caught tool failures are marked as errors
- Celery: task metrics (started count, sample counters)

Each process exports as its own `service.instance.id` (host + PID), so forked workers do not
overwrite each other's series; `celery-dialer` reports as its own service. Loki keeps logs for
7 days. Every Prometheus alert goes through Alertmanager to the API's internal relay
(`POST /internal/alerts`, not reachable through the frontend), which sends it to
`DEFAULT_TRANSFER_NUMBER` over Ziper; a failed send returns 502 so Alertmanager retries.

### Sign-in and access

The whole app is behind one sign-in page (`backend/ops_login.py`, the `ops-login` service).
Users are defined in Supabase (`public.ops_users`) with roles:
- `admin`: dashboard + admin/ops surfaces (Grafana, Alertmanager)
- `viewer`: dashboard only

Usernames are case-sensitive (exact match in Supabase: `admin` is not `Admin`).

The frontend's nginx checks every request with ops-login, so the dashboard and every `/api/` call
need a session; only `/health`, `/login` and `/logout` are open. A session lasts 12 hours, is
signed with a key generated at start (a restart signs everyone out), and **Log out** in the
sidebar ends it. Browsers share cookies across ports on the same host, so the same sign-in can
cover admin-gated local ops endpoints when accessed through their gated endpoints.

### Public access (Cloudflare Tunnel + HTTPS)

The dashboard is exposed **only** through a Cloudflare Tunnel (`cloudflared` service). Do not
publish `frontend:8080` to the host/internet. Cloudflare terminates TLS; the tunnel carries traffic
to `http://frontend:8080` over the private Docker network. All non-dashboard surfaces (Grafana,
Alertmanager, Prometheus, Loki, API, Redis, OTEL collector) remain private/internal; admin UIs are
exposed only via localhost binds behind admin-role auth.

#### Option A: free random domain (no Cloudflare account) — default
The default `cloudflared` command runs a **Quick Tunnel** and prints a random
`https://<random>.trycloudflare.com` URL (no token/account needed). The URL changes whenever the
`cloudflared` container restarts.

```bash
docker compose up -d --build cloudflared frontend
docker compose logs -f cloudflared   # look for the https://....trycloudflare.com URL
```

Use that HTTPS URL for the dashboard. Keep `COOKIE_SECURE=true` (default). The SPA is same-origin
through nginx, so it does not need CORS; if the API is ever called cross-origin (e.g. from the
Quick Tunnel URL), set `CORS_ALLOWED_ORIGINS` to the exact printed
`https://<random>.trycloudflare.com` origin instead of `*` (update after restarts).

#### Option B: stable hostname (recommended for real use)
Create a named Cloudflare Tunnel in Zero Trust, route `https://<dashboard-domain>` to
`http://frontend:8080`, enable **Always Use HTTPS** and **HSTS** at the edge, then switch the
`cloudflared` service to token mode (commented in `docker-compose.yml`) and set:

```env
CLOUDFLARE_TUNNEL_TOKEN=<token>
CORS_ALLOWED_ORIGINS=https://<dashboard-domain>
```

Session cookies are `__Host-ops_session` with `Secure; HttpOnly; SameSite=Strict; Path=/` by
default, so credentials and session cookies are only sent over HTTPS. For local plain-HTTP
development only, set `COOKIE_SECURE=false` and temporarily bind `127.0.0.1:8080:8080` for the
frontend.

App-level login rate limiting is enabled for `POST /login` (defaults: 5 failures / 15 minutes per
client IP, process-local; resets on restart). Cloudflare WAF/rate-limit rules for `POST /login` are
recommended as edge defense-in-depth (available with a Cloudflare-managed zone/tunnel setup).

### Admin-only ops access (SSH tunnel)

Alertmanager (`127.0.0.1:9093`) and Grafana (`127.0.0.1:3000`) remain bound to localhost on the VM
and are gated by ops-login **admin** role (`viewer` users get 403). Reach them from your laptop
with an SSH tunnel (leave it running in a terminal):

```bash
ssh -N -L 9093:127.0.0.1:9093 -L 3000:127.0.0.1:3000 your-user@your-vm-ip
```

then open `http://localhost:9093` or `http://localhost:3000`. (A plain `ssh -L ...` drops you into a
remote shell and does not forward ports by itself — use `-N`.)

Prefer reaching these admin UIs over HTTPS where possible. The `__Host-` Secure session cookie can
be rejected by some browsers (notably Safari) over a plain `http://localhost` SSH tunnel; use an
HTTPS tunnel instead. Set `COOKIE_SECURE=false` only for local plain-HTTP testing.

## API Overview

| Method | Path | Purpose |
| --- | --- | --- |
| `GET`  | `/health/live`, `/health/ready` | Liveness / readiness probes |
| `POST` | `/api/outbound/call` | Queue a single outbound call |
| `POST` | `/api/outbound/batch` | Queue multiple outbound calls |
| `POST` | `/api/outbound/bulk-dial` | Start a Google Sheets campaign import |
| `GET`  | `/api/outbound/queue` | Outbound call queue status |
| `GET/POST` | `/api/config` | Read/update agent prompts and greetings |
| `POST` | `/api/config/sheet-url` | Save the campaign Google Sheet URL at runtime |
| `GET/POST` | `/api/knowledge`, `/api/knowledge/{lang}` | Read/update knowledge base (Supabase only) |
| `GET`  | `/api/knowledge/status` | Knowledge sources in Supabase |
| `GET`  | `/api/logs` | Paginated call logs |
| `GET`  | `/api/appointments` | Confirmed appointments from Cal.com |

## Related Documentation

- [`backend/README.md`](backend/README.md) — voice agent setup, LiveKit playground, Vobiz SIP walkthrough
- [`docs/container-service-boundaries.md`](docs/container-service-boundaries.md) — service boundaries and runtime contracts
- [`SERVICE_CONTRACTS.yaml`](SERVICE_CONTRACTS.yaml) — machine-readable API/Celery contracts

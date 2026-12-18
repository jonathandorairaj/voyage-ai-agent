# Voyage — AI Trip Planner

**Live demo:** [https://voyage.jonathandorairaj.cloud/]

![Main 1](pics/Main_Dark.png) 

![Main 2](pics/Main_light.png) 

A multi-agent AI system that plans complete travel itineraries on demand. Submit a natural-language query and Voyage coordinates a pipeline of specialised AI agents to research the destination, find hotels and restaurants, build a day-by-day itinerary, and review the full plan — streaming each section to the UI as it finishes.

---

## How it works

Voyage runs five agents in sequence. Each agent has a defined role, a structured output schema, and access to specific tools. Results from earlier agents are passed as context into later ones.

```
User query
    │
    ▼
1. Destination Research Agent   → attractions, coordinates, descriptions
    │
    ▼
2. Hotel Planner                → hotel recommendations with amenities and pricing
    │
    ▼
3. Food Explorer                → restaurants, cuisines, neighbourhoods
    │
    ▼
4. Itinerary Planner            → day-by-day schedule with travel times between stops
    │
    ▼
5. Travel Plan Critic           → reviews and finalises the complete plan
    │
    ▼
  Structured output streamed to UI section by section
```

Each agent uses the [OpenAI Agents SDK](https://github.com/openai/openai-agents-python) with a `gpt-4.1-mini` model and Pydantic output types enforced via the SDK's `output_type` parameter.

---

## Features

- **Progressive streaming** — sections appear in the UI as each agent finishes, not all at once
- **LangSmith tracing** — every trip traced end to end, including each agent's LLM and tool calls
- **Interactive map** — Leaflet.js map with colour-coded markers for attractions, hotels, and restaurants
- **Travel times** — Google Distance Matrix API estimates time between itinerary stops
- **PDF export** — download the full itinerary as a formatted PDF (ReportLab)
- **Trip history** — previous plans saved to localStorage and reloadable from the sidebar
- **Dark / light theme** — toggle persisted across sessions

---

## Tech stack

| Layer | Technology |
|---|---|
| Agent framework | OpenAI Agents SDK |
| Backend | FastAPI (Python 3.11) |
| Streaming | Server-Sent Events via `StreamingResponse` |
| Frontend | Vanilla HTML / CSS / JS |
| Map | Leaflet.js + OpenStreetMap |
| PDF | ReportLab |
| Infrastructure | Docker, Nginx, docker-compose |

---

## Project structure

```
├── app/
│   ├── main.py          # FastAPI app, routes, CORS
│   ├── agents.py        # Agent definitions and sequential pipeline
│   ├── schemas.py       # Pydantic output types for each agent
│   ├── tools.py         # search_places, travel_time, get_weather
│   ├── guardrails.py    # Input validation / banned topic filter
│   └── telemetry.py     # OpenTelemetry + LangSmith setup, per-request trace flush
│
├── frontend/
│   ├── pdf_export.py    # ReportLab PDF generator
│   ├── functions.py     # Streamlit rendering helpers (legacy)
│   └── styles.py        # Streamlit CSS (legacy)
│
├── html-frontend/
│   └── index.html       # Active frontend — standalone HTML/CSS/JS
│
├── streamlit_app.py     # Legacy Streamlit frontend (not deployed)
├── Dockerfile           # API container
├── docker-compose.yml   # API + Nginx services
└── requirements.txt
```

The active frontend is `html-frontend/index.html` — a single self-contained file served by Nginx. The Streamlit app (`streamlit_app.py`) is kept as a reference but is not part of the deployed stack.

---

## API endpoints

All routes are prefixed with `/api`.

### `POST /api/plan-trip-stream` — **production**

Streams the trip plan as newline-delimited JSON events using Server-Sent Events. Each event carries a `status` field and the data produced by that agent.

```
{"status": "researching"}
{"status": "research_done", "destination": "Tokyo", "attractions": [...]}
{"status": "finding_hotels"}
{"status": "hotels_done", "hotels": [...]}
{"status": "finding_food"}
{"status": "restaurants_done", "restaurants": [...]}
{"status": "building_itinerary"}
{"status": "itinerary_done", "itinerary": [...]}
{"status": "finalizing"}
{"status": "done", "result": { ...full FinalTravelPlan... }}
```

**Request body:**
```json
{ "query": "5 days in Tokyo in April" }
```

---

### `POST /api/generate-pdf` — **production**

Accepts the `result` object from the `done` event and returns a formatted PDF as an attachment.

**Request body:**
```json
{ "result": { ...FinalTravelPlan... } }
```

**Response:** `application/pdf` — `{destination}_trip_plan.pdf`

---

### `POST /api/plan-trip` — legacy

Non-streaming version. Runs the full pipeline and returns the complete result in a single response. Kept for API clients that do not support streaming.

**Request body:**
```json
{ "query": "5 days in Tokyo in April" }
```

**Response:**
```json
{ "result": { ...FinalTravelPlan... } }
```

---

## Running with Docker

The `docker-compose.yml` is configured for **production deployment** on a VPS. The API container does not publish port 8000 to the host — it is only accessible internally. An external reverse proxy (e.g. Nginx on the VPS) is expected to route `/api` traffic to the API container and `/` to the frontend container.

```bash
docker-compose up --build
```

| Service | Container | Exposed port |
|---|---|---|
| FastAPI backend | `trip-planner-api` | internal only |
| Nginx frontend | `trip-planner-web` | `3001 → 80` |

For local development, see the section below.

---

## Deploying to Vercel

Vercel runs the app with its native FastAPI support (Framework Preset: FastAPI), so no Dockerfile or nginx is needed: one function serves both the API (`/api/...`) and the HTML frontend (`/`). Import the repo at [vercel.com/new](https://vercel.com/new) and set the environment variables listed in `.env.example` (`OPENAI_API_KEY`, `GOOGLE_MAPS_KEY`, `OPENWEATHER_KEY`) under **Settings → Environment Variables**. Telemetry export stays off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set.

---

## Running locally (without Docker)

```bash
# Install dependencies
pip install -r requirements.txt

# Add your API keys
cp .env.example .env

# Start the API and frontend
uvicorn app.main:app --reload --port 8000
```

Then open [http://localhost:8000](http://localhost:8000). The API serves `html-frontend/` at `/`, so the frontend's `/api/...` calls work as they are.

---

## Tracing with LangSmith

Trip plans are traced to [LangSmith](https://smith.langchain.com) when these are set (in `.env` locally, or in Vercel's environment variables):

```bash
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=lsv2_...
LANGSMITH_PROJECT=voyage
# LANGSMITH_ENDPOINT=https://eu.api.smith.langchain.com   # EU workspaces only
```

Each trip is one trace named `voyage-trip-plan`:

- Tagged `sequential`; the five agent runs sit directly under it.
- **Inside each agent:** `OpenAIAgentsTracingProcessor` (registered in `app/telemetry.py`) adds the agent's LLM calls, tool calls (`search_places`, `travel_time`, `get_weather`) and token usage.

Every run carries metadata you can filter on: `pipeline`, `environment` (`local`, `preview` or `production`, from `VERCEL_ENV`), and on Vercel `git_commit`, `git_branch`, `deployment_url` and `region`.

**On Vercel**, traces are uploaded in the background and a serverless function can be paused as soon as its response ends, so each request flushes its traces before the response closes (`flush_traces()` in `app/telemetry.py`). This adds a short delay after the final `done` event, not before it. Add the variables for each environment you want traced (Production, Preview, or both) and redeploy, since environment variables only apply to new deployments.


import json
import logging
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request, APIRouter
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

from app.telemetry import setup_telemetry, setup_langsmith, flush_traces, trips_counter, pdf_downloads_counter
from app.guardrails import validate_query
from app.agents import run_trip_planner, run_trip_planner_stream
from app.agents_langgraph import run_trip_planner_graph, run_trip_planner_graph_stream
from frontend.pdf_export import generate_trip_pdf

# Initialise OTel before the app is created so the instrumentor
# can attach to the tracer/meter providers we just configured.
setup_telemetry()
setup_langsmith()

app = FastAPI(
    title="AI Trip Planner Agent",
    description="Multi-agent AI system for planning travel itineraries",
    version="1.0",
)

router = APIRouter(prefix="/api")
# Auto-instruments every request: traces, latency histogram, status codes.
FastAPIInstrumentor.instrument_app(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class TripRequest(BaseModel):
    query: str
    # "sequential" = original pipeline (app/agents.py)
    # "langgraph"  = LangGraph with research, hotels and food in parallel (app/agents_langgraph.py)
    pipeline: Literal["sequential", "langgraph"] = "sequential"


PLANNERS = {
    "sequential": run_trip_planner,
    "langgraph": run_trip_planner_graph,
}

STREAM_PLANNERS = {
    "sequential": run_trip_planner_stream,
    "langgraph": run_trip_planner_graph_stream,
}


logger = logging.getLogger(__name__)


async def _flush_after(stream):
    """Pass the stream through, then flush traces before the response closes.

    If the pipeline fails part-way (e.g. an agent hits its turn limit), log it
    and send an "error" event instead of cutting the stream off.
    """
    try:
        async for chunk in stream:
            yield chunk
    except Exception as e:
        logger.exception("Trip planning failed")
        yield json.dumps({"status": "error", "message": f"Trip planning failed: {e}"}) + "\n"
    finally:
        await flush_traces()


class TripResponse(BaseModel):
    result: dict


@router.get("/")
def root():
    return {"message": "AI Trip Planner API running"}


@router.post("/plan-trip")
async def plan_trip(request: TripRequest):


    if not validate_query(request.query):
        return {"error": "Query contains banned topics. Please revise your query."}

    try:
        result = await PLANNERS[request.pipeline](request.query)
        return {"result": result}
    except Exception as e:
        return {"error": str(e)}
    finally:
        await flush_traces()
    

@router.post("/generate-pdf")
async def generate_pdf(request: Request):
    body = await request.json()
    result = body.get("result", {})
    pdf_buffer = generate_trip_pdf(result)
    destination = result.get("destination", "trip")
    pdf_downloads_counter.add(1, {"destination": destination})
    return Response(
        content=pdf_buffer.read(),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{destination}_trip_plan.pdf"'}
    )


@router.post("/plan-trip-stream")
async def plan_trip_stream(request: TripRequest):

    if not validate_query(request.query):
        return {"error": "Query contains banned topics. Please revise your query."}

    try:
        return StreamingResponse(
            _flush_after(STREAM_PLANNERS[request.pipeline](request.query)),
            media_type="text/event-stream"
        )
    except Exception as e:
        return {"error": str(e)}


app.include_router(router)

# Serve the HTML frontend from the same app when it's present (Vercel, local
# runs). With docker-compose, nginx serves it and this directory isn't copied.
HTML_FRONTEND = Path(__file__).resolve().parent.parent / "html-frontend"
if HTML_FRONTEND.is_dir():
    app.mount("/", StaticFiles(directory=HTML_FRONTEND, html=True), name="frontend")

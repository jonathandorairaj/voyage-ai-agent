"""
LangGraph version of the Voyage pipeline: a wider fan-out and a slim critic.

The original sequential pipeline in app/agents.py is left as the baseline. This
module reuses its agents and tools but changes the orchestration:

            ┌─► research ─┐
    START ──┼─► hotels   ─┼─► itinerary ─► critic (slim) ─► merge ─► END
            └─► food     ─┘

1. research, hotels and food all start at once. Hotels and food only need the
   city, which is already in the user's query, so they no longer wait for the
   research agent. itinerary waits for all three (fan-in).
2. The critic returns a small CriticReview (notes, an optional corrected
   itinerary, and names of items to drop) instead of re-generating the whole
   FinalTravelPlan. The final plan is assembled in code (`_merge_review`).

Measured on real traces before these changes (2-day Turin trip, ~41-44s): the
critic spent ~13-14s re-writing data the UI already showed, and hotels/food
waited ~13-18s for research. See README → "Pipelines".

Stream events use the same JSON-lines format as `run_trip_planner_stream`, so
the frontend works for both pipelines; here research_done, hotels_done and
restaurants_done can arrive in any order.
"""

import json
import time
from typing import Any, AsyncIterator, Optional, TypedDict

from agents import Agent, Runner
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from opentelemetry import trace

from app.agents import (
    DEFAULT_MODEL,
    food_agent,
    hotel_agent,
    itinerary_agent,
    research_agent,
)
from app.schemas import (
    CriticReview,
    DestinationResearch,
    FinalTravelPlan,
    Hotel,
    Itinerary,
    Restaurant,
)
from app.telemetry import (
    DEPLOYMENT_METADATA,
    agent_duration_histogram,
    agent_errors_counter,
    trips_counter,
)

tracer = trace.get_tracer("voyage.agents.langgraph")

# Matches TripRequest.pipeline, OTel attrs and LangSmith tag/metadata.
PIPELINE = "langgraph"


# ── Agents specific to this pipeline ──────────────────────────────────────────
# Same agents as the sequential pipeline, with instructions that no longer
# refer to destination research (they now run without it).

parallel_hotel_agent = hotel_agent.clone(instructions="""
    Find and recommend suitable hotels or hostels for the trip in the user's request.
    Use the search_places tool with the destination city from the request as the location.
    Match the traveller's budget and style if the request mentions them.
    """)

parallel_food_agent = food_agent.clone(instructions="""
    Research and recommend restaurants, popular dishes, and local specialties to try
    at the destination in the user's request.
    Use the search_places tool with the destination city from the request as the location.
    """)

slim_critic_agent = Agent(
    name="Travel Plan Critic",
    instructions="""
    Review a travel plan produced by other agents. The traveller already sees the
    plan, so do NOT repeat it. Return only:

    - notes: 2-5 short sentences for the traveller: an overall assessment, practical
      tips, and anything to watch out for (opening days, booking ahead, transport).
    - itinerary: a corrected full itinerary ONLY if something is unrealistic: too many
      activities in a day, long travel between consecutive stops, an illogical order,
      or a number of days that doesn't match the request. Otherwise null.
    - remove_attractions / remove_hotels / remove_restaurants: names, exactly as given,
      of items that are clearly wrong for this trip (wrong city, irrelevant to the
      request, far outside the budget). Otherwise null.

    Prefer null over small cosmetic changes.
    """,
    output_type=CriticReview,
    model=DEFAULT_MODEL,
)


# ── State ─────────────────────────────────────────────────────────────────────
# Every node writes to its own key, so parallel branches never conflict and no
# reducers are needed.

class TripState(TypedDict, total=False):
    query: str
    research: DestinationResearch
    hotels: list[Hotel]
    restaurants: list[Restaurant]
    itinerary: Itinerary
    review: CriticReview
    final_plan: FinalTravelPlan


# ── Helpers ───────────────────────────────────────────────────────────────────

def _emit(event: dict) -> None:
    """Send a status event to the stream (no-op when not streaming 'custom')."""
    get_stream_writer()(event)


async def _run_agent(name: str, agent: Agent, prompt: str) -> Any:
    """Run one agent with the same OTel span/metrics as the sequential version."""
    attrs = {"agent": name, "pipeline": PIPELINE}
    with tracer.start_as_current_span(f"agent.{name}") as span:
        t0 = time.perf_counter()
        try:
            result = await Runner.run(agent, prompt)
            return result.final_output
        except Exception as e:
            agent_errors_counter.add(1, attrs)
            span.record_exception(e)
            raise
        finally:
            agent_duration_histogram.record(time.perf_counter() - t0, attrs)


def _without(items: list, names: Optional[list[str]]) -> list:
    """Drop items the critic named; never let a removal empty a whole section."""
    if not names:
        return items
    drop = {n.strip().lower() for n in names}
    kept = [i for i in items if i.name.strip().lower() not in drop]
    return kept or items


def _merge_review(state: TripState, review: CriticReview) -> FinalTravelPlan:
    """Build the final plan from the agents' outputs plus the critic's changes."""
    research = state["research"]
    return FinalTravelPlan(
        destination=research.destination,
        attractions=_without(research.attractions, review.remove_attractions),
        itinerary=review.itinerary or state["itinerary"].days,
        hotels=_without(state["hotels"], review.remove_hotels),
        restaurants=_without(state["restaurants"], review.remove_restaurants),
        notes=review.notes,
    )


# ── Nodes ─────────────────────────────────────────────────────────────────────

async def research_node(state: TripState) -> TripState:
    _emit({"status": "researching"})
    research: DestinationResearch = await _run_agent(
        "research", research_agent, state["query"]
    )
    trips_counter.add(1, {"destination": research.destination, "pipeline": PIPELINE})
    _emit({
        "status": "research_done",
        "destination": research.destination,
        "attractions": [a.model_dump() for a in research.attractions],
    })
    return {"research": research}


async def hotels_node(state: TripState) -> TripState:
    _emit({"status": "finding_hotels"})
    out = await _run_agent("hotels", parallel_hotel_agent, state["query"])
    hotels = out.hotels
    _emit({"status": "hotels_done", "hotels": [h.model_dump() for h in hotels]})
    return {"hotels": hotels}


async def food_node(state: TripState) -> TripState:
    _emit({"status": "finding_food"})
    out = await _run_agent("food", parallel_food_agent, state["query"])
    restaurants = out.restaurants
    _emit({
        "status": "restaurants_done",
        "restaurants": [r.model_dump() for r in restaurants],
    })
    return {"restaurants": restaurants}


async def itinerary_node(state: TripState) -> TripState:
    _emit({"status": "building_itinerary"})
    research = state["research"]
    itinerary: Itinerary = await _run_agent("itinerary", itinerary_agent, f"""
User request:
{state["query"]}

Destination research:
{research.destination}

Top attractions:
{research.attractions}

Hotel recommendations:
{state["hotels"]}

Food recommendations:
{state["restaurants"]}
""")
    _emit({
        "status": "itinerary_done",
        "itinerary": [day.model_dump() for day in itinerary.days],
    })
    return {"itinerary": itinerary}


async def critic_node(state: TripState) -> TripState:
    _emit({"status": "finalizing"})
    review: CriticReview = await _run_agent("critic", slim_critic_agent, f"""
User request:
{state["query"]}

Destination research:
{state["research"]}

Hotels:
{state["hotels"]}

Restaurants:
{state["restaurants"]}

Itinerary:
{state["itinerary"]}
""")
    final_plan = _merge_review(state, review)
    _emit({
        "status": "done",
        "result": final_plan.model_dump(),
        # What the critic changed, so the UI (and traces) can show it.
        "review": {
            "itinerary_revised": review.itinerary is not None,
            "removed": {
                "attractions": review.remove_attractions or [],
                "hotels": review.remove_hotels or [],
                "restaurants": review.remove_restaurants or [],
            },
        },
    })
    return {"review": review, "final_plan": final_plan}


# ── Graph ─────────────────────────────────────────────────────────────────────

def build_graph():
    g = StateGraph(TripState)

    g.add_node("research", research_node)
    g.add_node("hotels", hotels_node)
    g.add_node("food", food_node)
    g.add_node("itinerary", itinerary_node)
    g.add_node("critic", critic_node)

    # Fan out: all three start in the first step.
    g.add_edge(START, "research")
    g.add_edge(START, "hotels")
    g.add_edge(START, "food")
    # Fan in: a list of sources means "wait for all of them".
    g.add_edge(["research", "hotels", "food"], "itinerary")
    g.add_edge("itinerary", "critic")
    g.add_edge("critic", END)

    return g.compile()


trip_graph = build_graph()


def _run_config(user_query: str) -> dict:
    """Run name, tags and metadata shown in LangSmith when tracing is enabled."""
    return {
        "run_name": "voyage-trip-plan",
        "tags": [PIPELINE],
        "metadata": {"pipeline": PIPELINE, "query": user_query, **DEPLOYMENT_METADATA},
    }


# ── Public entry points (mirror app/agents.py) ────────────────────────────────

async def run_trip_planner_graph(user_query: str) -> Optional[FinalTravelPlan]:
    """Non-streaming: run the whole graph and return the final plan."""
    with tracer.start_as_current_span("trip.plan") as root_span:
        root_span.set_attribute("query", user_query)
        root_span.set_attribute("pipeline", PIPELINE)
        state = await trip_graph.ainvoke(
            {"query": user_query}, config=_run_config(user_query)
        )
    return state.get("final_plan")


async def run_trip_planner_graph_stream(user_query: str) -> AsyncIterator[str]:
    """Streaming: yield the same JSON-lines events as run_trip_planner_stream."""
    with tracer.start_as_current_span("trip.plan") as root_span:
        root_span.set_attribute("query", user_query)
        root_span.set_attribute("pipeline", PIPELINE)
        async for event in trip_graph.astream(
            {"query": user_query},
            config=_run_config(user_query),
            stream_mode="custom",
        ):
            yield json.dumps(event) + "\n"


if __name__ == "__main__":
    # Quick manual run:  python -m app.agents_langgraph "3 days in Lisbon"
    import asyncio
    import sys

    from dotenv import load_dotenv

    load_dotenv()
    query = " ".join(sys.argv[1:]) or "3 days in Lisbon in May"

    async def _main():
        t0 = time.perf_counter()
        async for line in run_trip_planner_graph_stream(query):
            status = json.loads(line)["status"]
            print(f"{time.perf_counter() - t0:6.1f}s  {status}")

    asyncio.run(_main())

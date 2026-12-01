"""API routes: AlertManager webhook ingest, incident/report retrieval, health probes."""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse

from tsagent.config import AppConfig
from tsagent.models import Alarm, AMWebhook, IncidentStatus

logger = logging.getLogger(__name__)
router = APIRouter()


def _app_config(request: Request) -> AppConfig:
    """The loaded tunables, or defaults when the app was assembled without a lifespan (tests)."""
    return getattr(request.app.state, "app_config", None) or AppConfig()


@router.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> dict:
    ready = getattr(request.app.state, "repo", None) is not None
    if not ready:
        raise HTTPException(status_code=503, detail="not ready")
    return {"status": "ready"}


@router.post("/alerts", status_code=202)
async def receive_alerts(payload: AMWebhook, request: Request) -> dict:
    """AlertManager webhook receiver.

    Returns as soon as the alarms are persisted and buffered. Correlation happens on a timer and
    investigation takes minutes, so making AlertManager wait for either would only cause it to
    time out and redeliver.
    """
    repo = request.app.state.repo
    inventory = request.app.state.inventory
    correlator = getattr(request.app.state, "correlator", None)

    stored: list[str] = []
    for am_alert in payload.alerts:
        alarm = Alarm.from_am_alert(am_alert)
        cluster = inventory.resolve_cluster(alarm.labels)
        if cluster and not alarm.site:
            alarm.site = cluster
        await repo.save_alarm(alarm)
        stored.append(alarm.id)
        if correlator:
            await correlator.add_alarm(alarm)
        logger.info(
            "alarm received: name=%s status=%s node=%s cluster=%s fp=%s",
            alarm.name, alarm.status, alarm.node, cluster, alarm.fingerprint,
        )
    return {"accepted": len(stored), "alarm_ids": stored}


@router.get("/alarms")
async def list_alarms(request: Request, limit: int = 100) -> list:
    repo = request.app.state.repo
    return [a.model_dump(mode="json") for a in await repo.list_alarms(limit=limit)]


@router.get("/correlation/pending")
async def pending_groups(request: Request) -> dict:
    """What the correlation engine is currently holding, and when it will promote."""
    correlator = getattr(request.app.state, "correlator", None)
    if correlator is None:
        return {"groups": []}
    return {"groups": correlator.pending_summary()}


@router.post("/correlation/flush", status_code=202)
async def flush_correlation(request: Request) -> dict:
    """Promote every buffered group immediately. Useful for demos and drills."""
    correlator = getattr(request.app.state, "correlator", None)
    if correlator is None:
        raise HTTPException(status_code=503, detail="correlation engine not running")
    incidents = await correlator.sweep(now=_far_future())
    return {"promoted": [i.id for i in incidents]}


@router.get("/incidents")
async def list_incidents(request: Request, limit: int = 50) -> list:
    repo = request.app.state.repo
    return [i.model_dump(mode="json") for i in await repo.list_incidents(limit=limit)]


@router.get("/incidents/{incident_id}")
async def get_incident(incident_id: str, request: Request) -> dict:
    repo = request.app.state.repo
    incident = await repo.get_incident(incident_id)
    if not incident:
        raise HTTPException(status_code=404, detail="incident not found")
    evidence = await repo.list_evidence(incident_id)
    alarms = await repo.list_alarms(incident_id=incident_id)
    return {
        "incident": incident.model_dump(mode="json"),
        "alarms": [a.model_dump(mode="json") for a in alarms],
        "evidence": [e.model_dump(mode="json") for e in evidence],
    }


@router.get("/incidents/{incident_id}/report")
async def get_report(
    incident_id: str,
    request: Request,
    format: str = Query(default="json", pattern="^(json|md)$"),
):
    repo = request.app.state.repo
    report = await repo.get_report_for_incident(incident_id)
    if not report:
        raise HTTPException(status_code=404, detail="report not found")
    if format == "md":
        return PlainTextResponse(report.markdown, media_type="text/markdown")
    return report.model_dump(mode="json")


def _far_future():
    from datetime import timedelta

    from tsagent.models import utcnow

    return utcnow() + timedelta(days=365)


# ---------------------------------------------------------------------------
# Observability endpoints for the dashboard: live stream, event history, overview
# ---------------------------------------------------------------------------


@router.get("/api/stream")
async def event_stream(request: Request) -> StreamingResponse:
    """Server-Sent Events stream of everything happening in tsagent.

    The dashboard opens this once and paints from it. Each event is a JSON line with an ``event:``
    field set to its dotted type, and a ``seq`` field usable with ``/api/events?after=`` to resume
    after a dropped connection without replaying history.
    """
    bus = getattr(request.app.state, "events_bus", None)
    collector = getattr(request.app.state, "events", None)
    replay = _app_config(request).events.stream_replay

    async def generate():
        queue = bus.subscribe() if bus else None
        try:
            # Seed the stream with recent history so a fresh page is never empty.
            if collector is not None:
                for event in collector.recent(limit=replay):
                    yield _sse(event.summary_dict(), event_type=event.type, seq=event.sequence)
            yield ": connected\n\n"
            if queue is None:
                yield _sse(
                    {"type": "system", "status": "warn", "title": "Event stream not available"},
                    event_type="system",
                )
                return
            while True:
                try:
                    payload = await queue.get()
                except asyncio.CancelledError:
                    return
                yield _sse(payload, event_type=payload.get("type"), seq=payload.get("seq"))
        finally:
            if queue is not None:
                bus.unsubscribe(queue)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _sse(payload: dict, event_type: str | None = None, seq: int | None = None) -> str:
    lines: list[str] = []
    if seq is not None:
        lines.append(f"id: {seq}")
    if event_type:
        lines.append(f"event: {event_type}")
    lines.append(f"data: {json.dumps(payload, default=str)}")
    lines.append("")
    return "\n".join(lines) + "\n"


@router.get("/api/events")
async def list_events(
    request: Request,
    incident_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=2000),
    after: int | None = None,
) -> list:
    """Event history. ``after=`` is a sequence number; passes are live events only."""
    collector = getattr(request.app.state, "events", None)
    if collector is None:
        return []
    events = collector.recent(limit=limit, after=after)
    if incident_id:
        events = [e for e in events if e.incident_id == incident_id]
    return [e.summary_dict() for e in events]


@router.post("/api/demo", status_code=202)
async def trigger_demo(request: Request, background: bool = True) -> dict:
    """Start one scripted incident through the real event system and data store.

    Useful for a live demo of the dashboard without a real AlertManager/LLM/SSH estate. Returns
    immediately; watch /api/stream for the replay.
    """
    demo = getattr(request.app.state, "demo", None)
    if demo is None:
        raise HTTPException(
            status_code=503, detail="demo driver not available (disabled by demo.enabled)"
        )
    if demo._task and not demo._task.done():
        return {"started": False, "incident_id": demo.scenario_id, "running": True}
    if background:
        demo.submit()
        return {"started": True, "incident_id": demo.scenario_id}
    incident_id = await demo.run()
    return {"started": True, "incident_id": incident_id}


@router.get("/api/preflight")
async def api_preflight(request: Request, timeout: float | None = Query(default=None, ge=1, le=600)):
    """Verify every configured LLM profile, live. Read-only; spends one tiny call each.

    This exists because "the report failed" and "the Route behind it was serving a different
    model" look identical from the dashboard. It answers the second question directly.
    """
    from tsagent.config import get_settings
    from tsagent.llm import LLMGateway
    from tsagent.llm.preflight import preflight

    deps = getattr(request.app.state, "deps", None)
    gateway = getattr(deps, "gateway", None)
    if not isinstance(gateway, LLMGateway):
        gateway = LLMGateway(get_settings().config_dir / "llm.yaml")
    return await preflight(gateway, timeout=timeout)


@router.get("/api/overview")
async def overview(request: Request) -> dict:
    """One call giving the dashboard all the top-level state it needs to render."""
    repo = request.app.state.repo
    correlator = getattr(request.app.state, "correlator", None)
    orchestrator = getattr(request.app.state, "orchestrator", None)

    limits = _app_config(request).api
    incidents = await repo.list_incidents(limit=limits.overview_incidents)
    alarms = await repo.list_alarms(limit=limits.overview_alarms)
    open_alarms = [a for a in alarms if a.status != "resolved"]

    by_status: dict[str, int] = {}
    for inc in incidents:
        by_status[inc.status.value] = by_status.get(inc.status.value, 0) + 1

    pending = correlator.pending_summary() if correlator else []

    return {
        "incidents": [i.model_dump(mode="json") for i in incidents],
        "alarms": [a.model_dump(mode="json") for a in alarms],
        "counts": {
            "incidents": len(incidents),
            "open_alarms": len(open_alarms),
            "alarms": len(alarms),
            "investigating": by_status.get(IncidentStatus.INVESTIGATING.value, 0),
            "open": by_status.get(IncidentStatus.OPEN.value, 0),
            "reported": by_status.get(IncidentStatus.REPORTED.value, 0),
            "failed": by_status.get(IncidentStatus.FAILED.value, 0),
        },
        "by_status": by_status,
        "pending_groups": pending,
        "in_flight": orchestrator.in_flight if orchestrator else 0,
        "collections": {
            "incidents": "/incidents",
            "alarms": "/alarms",
            "pending": "/correlation/pending",
            "report": "/incidents/{id}/report",
            "events": "/api/events",
            "stream": "/api/stream",
        },
    }

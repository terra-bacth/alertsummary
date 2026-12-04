"""Report agent: turns collected evidence into an RCA with recommended corrective actions."""

from __future__ import annotations

import logging

from tsagent.events import emit
from tsagent.graph.context import evidence_digest, incident_header
from tsagent.graph.deps import GraphDeps
from tsagent.graph.schemas import RCA
from tsagent.graph.state import IncidentState
from tsagent.llm import LLMError
from tsagent.models import IncidentStatus, Report
from tsagent.reporting import render_report
from tsagent.reporting.notifier import notify_report

logger = logging.getLogger(__name__)

# Ceiling on reported confidence when nothing could be verified against the cluster.
UNVERIFIED_CONFIDENCE_CAP = 0.2
# Ceiling when every metric query returned no data: the metric side is blind (wrong metric
# names/labels, or a dead exporter), so the RCA rests on node evidence alone at best.
EMPTY_METRICS_CONFIDENCE_CAP = 0.5


def _dedupe_evidence(items: list[dict]) -> list[dict]:
    """Drop replayed evidence before it reaches the report.

    A reflection retry re-enters the step and can produce the same command block again;
    without this the report shows every result once per attempt. The first occurrence of
    each executed request is kept, and the internal 'NOTE:' steering records — which never
    executed anything — are dropped entirely.
    """
    seen: set[tuple[str, str]] = set()
    kept: list[dict] = []
    for item in items:
        result = str(item.get("result", ""))
        if result.startswith("NOTE:"):
            continue
        key = (str(item.get("request", "")), result)
        if key in seen:
            continue
        seen.add(key)
        kept.append(item)
    return kept

SYSTEM = (
    "You are an SRE writing the root-cause section of an incident report for a RHOSP platform "
    "team. Ground every claim in the evidence provided; if the evidence is thin, say so and "
    "lower the confidence rather than guessing. Recommendations must be concrete actions an "
    "operator can take. Always reply in English.\n"
    "The root cause is why the ALARM fired. If a tool failed — Prometheus unreachable, a TLS or "
    "auth error, a model timeout — that is a failure of this investigation, not the cause of the "
    "incident. Put it in caveats, keep the root cause as what is actually unknown, and set a low "
    "confidence. Never report a monitoring failure as the root cause of an infrastructure alarm.\n"
    "\n"
    "Evidence interpretation:\n"
    "- /proc/meminfo HugePages_Total=N and HugePages_Free=0 means the hugepage pool is FULLY "
    "  allocated (the hugepage alarm firing is expected/accurate). If Free is falling over time "
    "  guests are claiming pages; a flat low count on a populated compute node is normal.\n"
    "- hugetlb near MemTotal means hugepages dominate RAM by design (hugepagesz=1G on kernel "
    "  cmdline), not a leak.\n"
    "- podman ps: 'Up' = running, 'Restarting' = crash-loop, 'Exited' = stopped. Read the exit "
    "  code: Exited (143) is SIGTERM — a graceful stop ordered by pacemaker or an operator "
    "  (often a resource migration), NOT a crash; Exited (137) is OOM-killed; Exited (1) is an "
    "  application error. Never call Exited (143) a crash without more evidence.\n"
    "- A name like *-podman-N is a pacemaker bundle. A container 'Exited' on one controller may "
    "  simply mean the resource migrated: pcs resource status 'Started' on another controller "
    "  means the service is running there, not lost.\n"
    "- An 'empty result (no series matched)' is NOT a healthy measurement — it means the query "
    "  looked at the wrong metric names or labels. If every metric query came back empty, say "
    "  the metric side is unverified, keep confidence at or below 0.5, and put it in caveats."
)


async def report_node(state: IncidentState, deps: GraphDeps) -> dict:
    await emit(
        deps.events,
        type="agent.started",
        status="running",
        incident_id=state.get("incident_id", ""),
        cluster=state.get("cluster", ""),
        agent="report",
        step="report",
        title="Report agent drafting RCA",
        detail="Synthesizing evidence into a root-cause analysis and recommendations.",
    )
    promql_evidence = _dedupe_evidence(state.get("promql_evidence") or [])
    node_evidence = _dedupe_evidence(state.get("node_evidence") or [])
    plan = state.get("plan") or {}
    caveats = list(dict.fromkeys(state.get("caveats") or []))
    report_cfg = deps.app_config.report
    budget = {
        "limit": report_cfg.evidence_items,
        "max_chars": report_cfg.evidence_max_chars,
        "result_chars": report_cfg.evidence_result_chars,
    }

    messages = [
        {"role": "system", "content": SYSTEM},
        {
            "role": "user",
            "content": (
                f"{incident_header(state)}\n\n"
                f"Hypotheses: {'; '.join(plan.get('hypotheses') or []) or 'none'}\n\n"
                # Keep the evidence bounded: the 8B model has a 4096-token context
                # window, and a podman ps / pcs status dump across retries easily
                # exceeds it, failing the whole report step. max_chars here is the
                # hard TOTAL budget for each digest; result_chars caps each result.
                f"Metric evidence:\n{evidence_digest(promql_evidence, **budget)}\n\n"
                f"Node evidence:\n{evidence_digest(node_evidence, **budget)}\n\n"
                'Reply with JSON only: {"root_cause": "...", "confidence": 0.0, '
                '"recommendations": ["..."], "caveats": ["..."], "timeline": ["..."]}'
            ),
        },
    ]

    try:
        rca = await deps.gateway.complete_json(
            "report", messages, RCA, max_tokens=report_cfg.max_tokens
        )
    except LLMError as exc:
        logger.error("RCA generation failed: %s", exc)
        await emit(
            deps.events,
            type="agent.fallback",
            status="warn",
            incident_id=state.get("incident_id", ""),
            cluster=state.get("cluster", ""),
            agent="report",
            step="report",
            title="Report model unavailable",
            detail=str(exc),
        )
        rca = RCA(
            root_cause="Undetermined — the reporting model was unavailable.",
            confidence=0.0,
            recommendations=[
                "Review the evidence below manually.",
                "Check that the configured LLM endpoint is reachable from the agent pod.",
            ],
        )
        caveats.append(f"The RCA section was not generated by a model ({exc}).")

    caveats.extend(c for c in rca.caveats if c not in caveats)

    # A model with no evidence will still answer confidently — in lab testing it reported a TLS
    # failure as the root cause of a hugepage alarm at 100% confidence. Confidence is a claim
    # about evidence, so when none was collected the number has to reflect that regardless of
    # what the model asserted.
    verified = [e for e in promql_evidence + node_evidence if e.get("ok")]
    if not verified and rca.confidence > UNVERIFIED_CONFIDENCE_CAP:
        logger.warning(
            "capping reported confidence %.2f -> %.2f: no evidence was successfully collected",
            rca.confidence, UNVERIFIED_CONFIDENCE_CAP,
        )
        rca.confidence = UNVERIFIED_CONFIDENCE_CAP
        caveats.insert(
            0,
            "No evidence was successfully collected, so the root cause below is inferred from "
            "the alarm text alone and has not been verified against the cluster.",
        )

    # Every metric query answering "empty result" is a blind metric side — the queries named
    # metrics or labels this stack does not have. A model will happily read that as a healthy
    # system at high confidence; it is unverified and the number must say so.
    metric_results = [str(e.get("result", "")) for e in promql_evidence]
    if metric_results and all("empty result" in r for r in metric_results):
        if rca.confidence > EMPTY_METRICS_CONFIDENCE_CAP:
            logger.warning(
                "capping reported confidence %.2f -> %.2f: every metric query returned no data",
                rca.confidence, EMPTY_METRICS_CONFIDENCE_CAP,
            )
            rca.confidence = EMPTY_METRICS_CONFIDENCE_CAP
        caveats.append(
            "Every metric query returned no data (wrong metric names or labels, or a dead "
            "exporter), so the metric side of this incident is unverified."
        )

    caveats = list(dict.fromkeys(caveats))

    incident = dict(state.get("incident") or {})
    markdown = render_report(
        incident=incident,
        alarms=state.get("alarms") or [],
        plan=plan,
        promql_evidence=promql_evidence,
        node_evidence=node_evidence,
        rca=rca.model_dump(),
        caveats=caveats,
        decision_reason=state.get("decision_reason", ""),
    )

    report = Report(
        incident_id=state["incident_id"],
        root_cause=rca.root_cause,
        confidence=rca.confidence,
        recommendations=rca.recommendations,
        caveats=caveats,
        markdown=markdown,
        data={
            "plan": plan,
            "promql_evidence": promql_evidence,
            "node_evidence": node_evidence,
            "reflections": state.get("reflections") or [],
            "decision": state.get("decision", ""),
            "decision_reason": state.get("decision_reason", ""),
        },
    )

    if deps.repo:
        await deps.repo.save_report(report)
        stored = await deps.repo.get_incident(state["incident_id"])
        if stored:
            stored.status = IncidentStatus.REPORTED
            stored.summary = stored.summary or incident.get("summary", "")
            await deps.repo.save_incident(stored)

    await notify_report(
        report_cfg.notify_webhook,
        report,
        timeout_seconds=report_cfg.notify_timeout_seconds,
        token_env=report_cfg.notify_token_env,
    )

    logger.info(
        "report ready: incident=%s confidence=%.2f recommendations=%d",
        state["incident_id"], rca.confidence, len(rca.recommendations),
    )
    await emit(
        deps.events,
        type="report.ready",
        status="ok",
        incident_id=state.get("incident_id", ""),
        cluster=state.get("cluster", ""),
        agent="report",
        step="report",
        title="Report ready",
        detail=rca.root_cause,
        data={
            "root_cause": rca.root_cause,
            "confidence": rca.confidence,
            "recommendations": rca.recommendations,
            "caveats": caveats,
        },
    )
    return {"report": report.model_dump(mode="json"), "caveats": []}

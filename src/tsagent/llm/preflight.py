"""Preflight: is every LLM profile this config names actually reachable and the right size?

With several models behind different Routes (some vLLM, some Ollama, deployed by other
people) the question at 03:00 is not "is the app up" but "which of these five endpoints is
lying to me". This module answers it without spending an incident to find out:

* **Is the Route reachable and is the model served under that exact name?** A Route that
  answers 200 but serves `qwen3:32b` when the profile says `qwen3-32b` fails every agent on
  that profile, forever, with a 404 that reads like a network problem.
* **Does the server honour the structured-output request?** vLLM with no guided-decoding
  backend silently ignores or rejects `response_format`; Ollama only applies `format` when the
  model supports it. Either way the answer comes back as prose and the parse fails after the
  call has been paid for.
* **Is the window the size the config claims?** vLLM defaults to 4096 when `--max-model-len`
  is absent, Ollama to 2048. Both are *below* what the prompts assume, and both fail quietly
  (truncation) or as a generic 400 (vLLM). This probes the real number and compares it with
  the profile's ``max_context_tokens`` / ``num_ctx``.

Everything here is read-only: one tiny completion per profile against a throwaway prompt.
Nothing is written to the case store.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from tsagent.graph.schemas import Reflection
from tsagent.llm.gateway import (
    LLMGateway,
    ProfileConfig,
    estimate_tokens,
    json_schema_for,
    resolve_api_key,
)

logger = logging.getLogger(__name__)

# A schema small enough to cost nothing, and non-empty because "{}" is a valid answer to a
# schema with no required fields — it would prove nothing about guided decoding.
_PROBE_SCHEMA = Reflection.model_json_schema()
_PROBE_MESSAGES = [
    {"role": "user", "content": "Reply with verdict OK and empty feedback. JSON only."},
]

OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass
class Check:
    """One thing that was verified about a profile."""

    name: str
    status: str
    detail: str
    hint: str = ""  # what to change when this is not OK


@dataclass
class ProfileReport:
    profile: str
    model: str  # as configured
    served_model: str = ""  # what the endpoint claims to serve, when it says
    api_base: str = ""
    provider: str = ""
    checks: list[Check] = field(default_factory=list)

    @property
    def status(self) -> str:
        statuses = {check.status for check in self.checks}
        if FAIL in statuses:
            return FAIL
        if WARN in statuses:
            return WARN
        return OK

    def add(self, name: str, status: str, detail: str, hint: str = "") -> None:
        self.checks.append(Check(name=name, status=status, detail=detail, hint=hint))

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "model": self.model,
            "served_model": self.served_model,
            "api_base": self.api_base,
            "provider": self.provider,
            "status": self.status,
            "checks": [
                {"name": c.name, "status": c.status, "detail": c.detail, "hint": c.hint}
                for c in self.checks
            ],
        }


def _provider_of(model: str) -> str:
    """The LiteLLM provider prefix, which is also how the endpoint is spoken to."""
    return model.split("/", 1)[0] if "/" in model else ""


def _served_name(model: str) -> str:
    """The model name to send: everything after the provider prefix."""
    return model.split("/", 1)[1] if "/" in model else model


def _served_by_litellm(model: str) -> bool:
    try:
        from litellm import get_llm_provider

        get_llm_provider(model=model)
        return True
    except Exception:  # noqa: BLE001 - any failure means "not a provider prefix"
        return False


def _api_root(profile: ProfileConfig) -> str:
    """``.../v1`` for OpenAI-compatible servers, bare origin for Ollama."""
    base = (profile.api_base or "").rstrip("/")
    if base.endswith("/v1"):
        return base[: -len("/v1")]
    return base


def _headers(profile: ProfileConfig) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    key = resolve_api_key(profile.api_key_env)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


async def discover_models(profile: ProfileConfig) -> list[str]:
    """Model names the endpoint lists, or [] when it will not say.

    vLLM serves ``GET /v1/models`` listing exactly the ``--model`` it was started with — the
    cheapest way to catch a typo between config and deployment. Ollama exposes ``/api/tags``;
    its ``/v1/models`` is an OpenAI-compat shim that is not always mounted.
    """
    import httpx

    provider = _provider_of(profile.model)
    timeout = httpx.Timeout(10.0)
    urls = (
        [f"{_api_root(profile)}/api/tags"]
        if provider.startswith("ollama")
        else [f"{_api_root(profile)}/v1/models"]
    )
    async with httpx.AsyncClient(timeout=timeout, trust_env=True) as client:
        for url in urls:
            try:
                response = await client.get(url, headers=_headers(profile))
            except httpx.HTTPError as exc:
                logger.info("model discovery failed for %s: %s", url, exc)
                continue
            if response.status_code != 200:
                continue
            try:
                payload = response.json()
            except ValueError:
                continue
            if "data" in payload:  # OpenAI shape
                return [str(m.get("id", "")) for m in payload.get("data") or [] if m.get("id")]
            if "models" in payload:  # Ollama shape
                return [str(m.get("name", "")) for m in payload.get("models") or [] if m.get("name")]
    return []


def _matches(configured: str, available: list[str]) -> list[str]:
    """Names in ``available`` that could be the configured model.

    Exact, then with/without a ``:tag`` suffix (Ollama's ``llama3.1:8b`` vs a config saying
    ``llama3.1``), then case-insensitively. Deliberately not fuzzy: the whole point is to catch
    a name that does not exist, and a fuzzy match would hide it.
    """
    wanted = configured.strip().lower()
    hits = [name for name in available if name.lower() == wanted]
    if hits:
        return hits
    return [
        name
        for name in available
        if name.lower().split(":")[0] == wanted.split(":")[0]
    ]


async def _probe_json(profile: ProfileConfig, timeout: float) -> tuple[str, str]:
    """One tiny structured completion. Returns (status, detail)."""
    import httpx

    provider = _provider_of(profile.model)
    model = _served_name(profile.model)
    schema = json_schema_for(Reflection)

    if provider.startswith("ollama"):
        url = f"{_api_root(profile)}/api/chat"
        body: dict[str, Any] = {
            "model": model,
            "messages": _PROBE_MESSAGES,
            "stream": False,
            # This is the field that matters: Ollama constrains decoding to a schema only
            # through `format`. Without it the model answers prose.
            "format": schema,
            "options": {"num_predict": 48, "temperature": 0},
        }
        if profile.num_ctx:
            body["options"]["num_ctx"] = profile.num_ctx
        extract = lambda payload: (
            (payload.get("message") or {}).get("content") or ""
        )
    else:
        url = f"{_api_root(profile)}/v1/chat/completions"
        body = {
            "model": model,
            "messages": _PROBE_MESSAGES,
            "max_tokens": 48,
            "temperature": 0,
            "response_format": {"type": "json_schema", "json_schema": {"name": "probe", "schema": schema}},
        }
        extract = lambda payload: (
            ((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        )

    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout), trust_env=True) as client:
        try:
            response = await client.post(url, json=body, headers=_headers(profile))
        except httpx.HTTPError as exc:
            return FAIL, f"{type(exc).__name__}: {exc}"

    if response.status_code == 404:
        # vLLM answers a bad model name with a 404 whose body is an OpenAI error object, and
        # some proxies answer with an empty body. Either way the useful fact is the name.
        return FAIL, (
            f"404 from {url} — the model or route does not exist. The request named "
            f"{model!r}; {response.text[:160] or 'the server returned no body'}"
        )
    if response.status_code >= 400:
        return FAIL, f"HTTP {response.status_code}: {response.text[:240]}"

    try:
        content = extract(response.json())
    except (ValueError, AttributeError, TypeError) as exc:
        return FAIL, f"unparseable response from {url}: {exc}"

    import json

    if not content.strip():
        # A model that was cut off before emitting anything (max_tokens too small, or an empty
        # completion). Not a schema question — report it as the empty answer it is.
        return FAIL, (
            f"the server returned an empty answer from {url}. Usually the completion cap is "
            f"too small for this model to even open its JSON object"
        )

    try:
        parsed = json.loads(content)
    except ValueError:
        return WARN, (
            "the server accepted the schema but answered prose, so it is not enforcing it "
            f"(answer: {content[:120]!r}). Agents will still work via the prompt fallback, "
            "one repair call later."
        )
    if not isinstance(parsed, dict) or "verdict" not in parsed:
        return WARN, f"answer did not follow the schema: {content[:120]!r}"
    return OK, f"schema-constrained JSON in one pass ({content[:60]!r})"


async def check_profile(
    gateway: LLMGateway, name: str, timeout: float | None = None
) -> ProfileReport:
    """Verify one profile end to end: reachability, model identity, window, JSON mode."""
    profile = gateway.profiles[name]
    provider = _provider_of(profile.model)
    report = ProfileReport(
        profile=name,
        model=profile.model,
        api_base=profile.api_base or "",
        provider=provider,
    )
    timeout = timeout or float(profile.timeout_seconds)

    if not _served_by_litellm(profile.model):
        report.add(
            "routing",
            FAIL,
            f"{profile.model!r} has no LiteLLM provider prefix",
            "start the model with a provider prefix: hosted_vllm/<served name> or ollama_chat/<tag>",
        )
        return report
    report.add("routing", OK, f"provider {provider}")

    if not profile.api_base and provider not in ("openai", "anthropic", "gemini"):
        report.add(
            "api_base",
            FAIL,
            "no api_base configured",
            f"point it at the Route, e.g. api_base: http://<route-host>"
            f"{'/v1' if not provider.startswith('ollama') else ''}",
        )
        return report

    available = await discover_models(profile)
    if not available:
        report.add(
            "discovery",
            WARN,
            "the endpoint did not list its models (no /v1/models or /api/tags), so the model "
            "name could not be verified — the probe below still tests it",
        )
    else:
        hits = _matches(_served_name(profile.model), available)
        if hits:
            report.served_model = hits[0]
            report.add("model", OK, f"served as {hits[0]!r}")
        else:
            shown = ", ".join(sorted(available)[:12])
            report.add(
                "model",
                FAIL,
                f"{_served_name(profile.model)!r} is not served here; the endpoint lists: {shown}",
                "use the exact served name from that list (Ollama adds :tag, vLLM uses the same "
                "string as --model)",
            )

    window = profile.num_ctx if provider.startswith("ollama") else profile.max_context_tokens
    if window:
        report.add("window", OK, f"configured as {window} tokens")
    else:
        report.add(
            "window",
            WARN,
            "no window configured, so the server default applies "
            "(Ollama 2048, vLLM 4096) and prompts sized for more will be truncated or rejected",
            "set num_ctx (Ollama) or max_context_tokens (vLLM) to what the model actually runs",
        )

    # The probe is the only check that proves the whole path — DNS, Route, auth, model name,
    # context option and structured output — in one request.
    prompt_tokens = estimate_tokens(_PROBE_MESSAGES) + 48
    if window and prompt_tokens > window:
        report.add(
            "probe",
            FAIL,
            f"the probe itself ({prompt_tokens} tokens) does not fit the configured "
            f"{window}-token window, which means no agent prompt can either",
            "raise num_ctx / max_context_tokens — this window is smaller than the app's needs",
        )
        return report

    status, detail = await _probe_json(profile, timeout)
    hint = ""
    if status == WARN:
        hint = (
            "vLLM: start the server with a structured-output backend (xgrammar is the default "
            "when structured outputs are enabled); Ollama: the model must support format/schema"
        )
    if status == FAIL:
        hint = "check the Route, the served model name, and whether the pod may reach it"
    report.add("probe", status, detail, hint)
    return report


async def preflight(gateway: LLMGateway, timeout: float | None = None) -> dict[str, Any]:
    """Check every profile, and the per-agent routing that selects them."""
    names = sorted(gateway.profiles)
    reports = await asyncio.gather(*(check_profile(gateway, name, timeout) for name in names))

    routing: list[Check] = []
    for agent in sorted(set(gateway.per_agent_overrides) | {"planner", "promql", "reflection",
                                                           "decision", "node_agent", "report"}):
        target = gateway.profile_name_for(agent)
        if target not in gateway.profiles:
            routing.append(
                Check(
                    name=agent,
                    status=FAIL,
                    detail=f"agent routed to profile {target!r}, which is not defined",
                    hint="add the profile or remove the per_agent_overrides entry",
                )
            )
        elif not gateway.profiles[target].api_base and _provider_of(
            gateway.profiles[target].model
        ) not in ("openai", "anthropic", "gemini"):
            routing.append(
                Check(
                    name=agent,
                    status=WARN,
                    detail=f"agent routed to profile {target!r} with no api_base",
                    hint="set api_base on that profile",
                )
            )
        else:
            routing.append(
                Check(name=agent, status=OK, detail=f"-> {target} ({gateway.profiles[target].model})")
            )

    overall = (
        FAIL
        if any(r.status == FAIL for r in reports) or any(c.status == FAIL for c in routing)
        else WARN
        if any(r.status == WARN for r in reports) or any(c.status == WARN for c in routing)
        else OK
    )
    return {
        "status": overall,
        "profiles": [r.as_dict() for r in reports],
        "routing": [
            {"agent": c.name, "status": c.status, "detail": c.detail, "hint": c.hint}
            for c in routing
        ],
    }


def render_text(result: dict[str, Any]) -> str:
    """A terminal/log readable preflight report — this is what an operator actually reads."""
    icon = {OK: "[ok]", WARN: "[warn]", FAIL: "[FAIL]"}
    lines = [f"preflight: {result['status'].upper()}", ""]
    for profile in result["profiles"]:
        endpoint = profile["api_base"] or "(no api_base)"
        lines.append(
            f"{icon[profile['status']]} profile {profile['profile']} "
            f"({profile['provider']}) -> {endpoint}"
        )
        if profile["model"]:
            served = f" [served: {profile['served_model']}]" if profile["served_model"] else ""
            lines.append(f"       model {profile['model']}{served}")
        for check in profile["checks"]:
            if check["status"] == OK:
                continue
            lines.append(f"       {icon[check['status']]} {check['name']}: {check['detail']}")
            if check["hint"]:
                lines.append(f"              fix: {check['hint']}")
    lines.append("")
    lines.append("agent routing:")
    for route in result["routing"]:
        lines.append(f"  {icon[route['status']]} {route['agent']:11s} {route['detail']}")
        if route["status"] != OK and route["hint"]:
            lines.append(f"                fix: {route['hint']}")
    return "\n".join(lines)

"""LLM preflight: does the config match what each endpoint actually serves?

Every case here is a real way a multi-Route estate fails: the Route 404s, it serves a
differently-named model, it answers without honouring the schema, or it runs a smaller context
than the prompts assume. The value of the preflight is that each one is reported *before* an
incident depends on it.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx
import yaml

from tsagent.llm import LLMGateway
from tsagent.llm.preflight import check_profile, preflight, render_text

VLLM = "http://llama31.apps.example"
OLLAMA = "http://ollama.apps.example"


@pytest.fixture
def gateway(tmp_path) -> LLMGateway:
    config = {
        "default_profile": "llama31",
        "defaults": {"max_attempts": 1, "retry_backoff_seconds": 0},
        "profiles": {
            "llama31": {
                "model": "hosted_vllm/meta-llama/Llama-3.1-8B-Instruct",
                "api_base": f"{VLLM}/v1",
                "max_context_tokens": 32768,
            },
            "ollama": {
                "model": "ollama/llama3.1:8b",
                "api_base": OLLAMA,
                "num_ctx": 8192,
            },
        },
        "per_agent_overrides": {"report": "ollama"},
    }
    path = tmp_path / "llm.yaml"
    path.write_text(yaml.safe_dump(config))
    return LLMGateway(path)


def _openai_models(*names: str) -> dict:
    return {"data": [{"id": name, "object": "model"} for name in names]}


def _openai_answer(content: str) -> dict:
    return {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 5},
    }


# -- model identity ---------------------------------------------------------


@respx.mock
async def test_matching_model_and_enforced_schema_is_ok(gateway):
    respx.get(f"{VLLM}/v1/models").mock(
        return_value=httpx.Response(200, json=_openai_models("meta-llama/Llama-3.1-8B-Instruct"))
    )
    respx.post(f"{VLLM}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200, json=_openai_answer(json.dumps({"verdict": "OK", "feedback": ""}))
        )
    )

    report = await check_profile(gateway, "llama31")

    assert report.status == "ok", report.as_dict()
    assert report.served_model == "meta-llama/Llama-3.1-8B-Instruct"
    assert {c.name: c.status for c in report.checks}["probe"] == "ok"


@respx.mock
async def test_a_model_name_the_endpoint_does_not_serve_is_a_hard_failure(gateway):
    """The classic multi-Route bug: config says qwen3-32b, the Route serves qwen3:32b."""
    respx.get(f"{VLLM}/v1/models").mock(
        return_value=httpx.Response(200, json=_openai_models("some-other-model"))
    )
    respx.post(f"{VLLM}/v1/chat/completions").mock(
        return_value=httpx.Response(404, text='{"error":"model not found"}')
    )

    report = await check_profile(gateway, "llama31")

    assert report.status == "fail"
    checks = {c.name: c for c in report.checks}
    assert "not served here" in checks["model"].detail
    assert "some-other-model" in checks["model"].detail
    assert checks["model"].hint


@respx.mock
async def test_an_unreachable_route_fails_the_probe_with_the_route_in_the_message(gateway):
    respx.get(f"{VLLM}/v1/models").mock(side_effect=httpx.ConnectError("name resolution"))
    respx.post(f"{VLLM}/v1/chat/completions").mock(side_effect=httpx.ConnectError("name resolution"))

    report = await check_profile(gateway, "llama31")

    assert report.status == "fail"
    probe = {c.name: c for c in report.checks}["probe"]
    assert "ConnectError" in probe.detail


@respx.mock
async def test_a_server_that_ignores_the_schema_is_a_warning_not_a_failure(gateway):
    """Prompt mode still produces a report; the warning says the guarantee is missing."""
    respx.get(f"{VLLM}/v1/models").mock(
        return_value=httpx.Response(200, json=_openai_models("meta-llama/Llama-3.1-8B-Instruct"))
    )
    respx.post(f"{VLLM}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_openai_answer("Sure! The verdict is OK."))
    )

    report = await check_profile(gateway, "llama31")

    assert report.status == "warn"
    probe = {c.name: c for c in report.checks}["probe"]
    assert "not enforcing" in probe.detail


# -- ollama -----------------------------------------------------------------


def test_ollama_profiles_are_moved_to_the_chat_route(gateway):
    """`ollama/` resolves, but only `ollama_chat/` turns response_format into `format`."""
    assert gateway.profiles["ollama"].model == "ollama_chat/llama3.1:8b"


@respx.mock
async def test_ollama_is_probed_on_its_native_api_with_the_schema_as_format(gateway):
    respx.get(f"{OLLAMA}/api/tags").mock(
        return_value=httpx.Response(200, json={"models": [{"name": "llama3.1:8b"}]})
    )
    probe = respx.post(f"{OLLAMA}/api/chat").mock(
        return_value=httpx.Response(200, json={"message": {"content": '{"verdict": "OK"}'}})
    )

    report = await check_profile(gateway, "ollama")

    assert report.status == "ok", report.as_dict()
    body = json.loads(probe.calls[0].request.content)
    assert body["model"] == "llama3.1:8b"
    assert body["format"]["properties"]["verdict"], "Ollama only constrains decoding via format"
    assert body["options"]["num_ctx"] == 8192, "without num_ctx Ollama runs at 2048 and truncates"


@respx.mock
async def test_an_ollama_tag_mismatch_still_matches_on_the_model_name(gateway):
    respx.get(f"{OLLAMA}/api/tags").mock(
        return_value=httpx.Response(200, json={"models": [{"name": "llama3.1:70b"}]})
    )
    respx.post(f"{OLLAMA}/api/chat").mock(
        return_value=httpx.Response(200, json={"message": {"content": '{"verdict": "OK"}'}})
    )

    report = await check_profile(gateway, "ollama")

    assert report.served_model == "llama3.1:70b"
    assert {c.name: c.status for c in report.checks}["model"] == "ok"


# -- window -----------------------------------------------------------------


@respx.mock
async def test_an_unset_window_is_flagged_because_server_defaults_are_too_small(gateway):
    gateway.profiles["llama31"].max_context_tokens = None
    respx.get(f"{VLLM}/v1/models").mock(
        return_value=httpx.Response(200, json=_openai_models("meta-llama/Llama-3.1-8B-Instruct"))
    )
    respx.post(f"{VLLM}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_openai_answer('{"verdict": "OK"}'))
    )

    report = await check_profile(gateway, "llama31")

    window = {c.name: c for c in report.checks}["window"]
    assert window.status == "warn"
    assert "2048" in window.detail and "4096" in window.detail


# -- preflight as a whole ---------------------------------------------------


@respx.mock
async def test_preflight_reports_routing_that_points_at_a_missing_profile(gateway):
    gateway.per_agent_overrides["planner"] = "qwen3-32b"
    respx.get(f"{VLLM}/v1/models").mock(
        return_value=httpx.Response(200, json=_openai_models("meta-llama/Llama-3.1-8B-Instruct"))
    )
    respx.post(f"{VLLM}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_openai_answer('{"verdict": "OK"}'))
    )
    respx.get(f"{OLLAMA}/api/tags").mock(return_value=httpx.Response(200, json={"models": []}))
    respx.post(f"{OLLAMA}/api/chat").mock(
        return_value=httpx.Response(200, json={"message": {"content": '{"verdict": "OK"}'}})
    )

    result = await preflight(gateway)

    planner = {r["agent"]: r for r in result["routing"]}["planner"]
    assert planner["status"] == "fail"
    assert "not defined" in planner["detail"]


@respx.mock
async def test_every_agent_gets_a_routing_line_even_without_overrides(gateway):
    respx.get(f"{VLLM}/v1/models").mock(
        return_value=httpx.Response(200, json=_openai_models("meta-llama/Llama-3.1-8B-Instruct"))
    )
    respx.post(f"{VLLM}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_openai_answer('{"verdict": "OK"}'))
    )
    respx.get(f"{OLLAMA}/api/tags").mock(
        return_value=httpx.Response(200, json={"models": [{"name": "llama3.1:8b"}]})
    )
    respx.post(f"{OLLAMA}/api/chat").mock(
        return_value=httpx.Response(200, json={"message": {"content": '{"verdict": "OK"}'}})
    )

    result = await preflight(gateway)

    agents = {r["agent"] for r in result["routing"]}
    assert {"planner", "promql", "reflection", "decision", "node_agent", "report"} <= agents
    assert result["status"] == "ok", result


def test_render_text_says_what_to_change_not_just_what_is_wrong(gateway):
    """The text form is what gets pasted into an incident channel."""
    result = {
        "status": "fail",
        "profiles": [
            {
                "profile": "qwen3-32b",
                "model": "hosted_vllm/Qwen/Qwen3-32B",
                "served_model": "",
                "api_base": "http://qwen3.apps.example/v1",
                "provider": "hosted_vllm",
                "status": "fail",
                "checks": [
                    {
                        "name": "model",
                        "status": "fail",
                        "detail": "'Qwen/Qwen3-32B' is not served here",
                        "hint": "use the exact served name",
                    }
                ],
            }
        ],
        "routing": [{"agent": "report", "status": "ok", "detail": "-> llama31", "hint": ""}],
    }

    text = render_text(result)

    assert "[FAIL]" in text and "profile qwen3-32b" in text
    assert "fix: use the exact served name" in text
    assert "report      -> llama31" in text


# -- the shipped seed config -------------------------------------------------


def test_the_openshift_seed_config_is_usable_as_shipped():
    """The bundle's llm.yaml must resolve to a working gateway with no env at all.

    It is applied to a cluster before anyone has filled in Route hosts, so a missing variable
    has to fall back to the placeholder rather than to an empty api_base — which would turn
    every agent into "no api_base configured" at 03:00 instead of at install time.
    """
    import os
    from pathlib import Path

    seed = Path(__file__).resolve().parents[1] / "deploy/openshift/oc/config/llm.yaml"
    previous = dict(os.environ)
    try:
        for key in list(os.environ):
            if key.split("_")[0] in ("LLAMA31", "QWEN3", "LLAMA4", "VLLM", "OLLAMA"):
                del os.environ[key]
        gateway = LLMGateway(seed)
        assert set(gateway.profiles) >= {"llama31-8b", "qwen3-32b", "llama4-16b", "ollama-llama3-8b"}
        for name, profile in gateway.profiles.items():
            assert profile.api_base, f"{name} has no api_base"
            assert profile.api_base.startswith("http"), profile.api_base
        ollama = gateway.profiles["ollama-llama3-8b"]
        assert ollama.model.startswith("ollama_chat/")
        assert ollama.num_ctx and ollama.num_ctx > 2048
        assert ollama.api_base and not ollama.api_base.endswith("/v1")
        for profile in gateway.profiles.values():
            if profile.model.startswith("hosted_vllm/"):
                assert profile.max_context_tokens, f"{profile.model} has no window configured"
                assert profile.api_base.endswith("/v1"), profile.api_base
        # The default profile must be one that exists, or every agent fails at boot.
        assert gateway.default_profile in gateway.profiles
    finally:
        os.environ.clear()
        os.environ.update(previous)


def test_the_openshift_seed_routes_agents_to_defined_profiles():
    from pathlib import Path

    seed = Path(__file__).resolve().parents[1] / "deploy/openshift/oc/config/llm.yaml"
    gateway = LLMGateway(seed)
    for override in gateway.per_agent_overrides.values():
        assert override in gateway.profiles, override

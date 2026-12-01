"""LiteLLM gateway: one call path for vLLM, Ollama, Gemini, OpenAI and Anthropic.

Switching provider is a config edit (``config/llm.yaml`` or the ``TSAGENT_LLM_PROFILE`` env var);
no agent code knows which backend it is talking to. Profiles are resolved per agent so the
planner can run on a different model than reflection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ValidationError

from tsagent.config import load_yaml

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)

_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
_LITERAL_KEY_PREFIX = "plain:"
_OLLAMA_COMPLETION_PREFIX = "ollama/"
_OLLAMA_CHAT_PREFIX = "ollama_chat/"


class LLMError(RuntimeError):
    """Raised when every profile in the chain failed, or a profile is unusable."""


class ContextBudgetError(LLMError):
    """The request cannot fit the profile's window.

    Distinct from a provider fault: retrying it buys nothing (the prompt does not shrink), and
    the message names the setting to change. ``complete`` therefore fails the profile at once and
    moves on, rather than spending the retry budget on an error that is deterministic.
    """


_JSON_INSTRUCTION = "Respond with a single valid JSON object only — no prose, no code fence."

# Substrings seen when a server rejects the response_format field itself rather than the request.
# vLLM surfaces guided-decoding backend failures (outlines / xgrammar) this way.
_GUIDED_DECODING_ERRORS = (
    "guided",
    "response_format",
    "json_object",
    "structured output",
    "outlines",
    "xgrammar",
    "lm-format-enforcer",
    "does not support",
)

# Substrings seen when the request simply did not fit the server's context window. This is the
# failure the brain-dump prompts used to hit; a budget that adds up correctly, and a cap on
# max_tokens, is the actual fix.
_CONTEXT_ERRORS = (
    "maximum context length",
    "context length",
    "max_model_len",
    "max model length",
    "too many tokens",
    "reduce the length of the messages",
    "prompt is too long",
)


def _is_context_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _CONTEXT_ERRORS)


# Rough tokens-per-character for English prose and JSON. Deliberately pessimistic (a rule of
# thumb for Llama's tokenizer is ~4 chars/token): over-estimating makes the pre-flight check
# refuse a request that would just have fit, under-estimating makes it fail at the server.
_CHARS_PER_TOKEN = 3.5
_PER_MESSAGE_OVERHEAD = 8  # role markers and separators each message costs


def estimate_tokens(messages: list[dict], max_tokens: int = 0) -> int:
    """Conservative token estimate for a chat request, prompt + completion."""
    chars = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):  # multimodal parts
            chars += sum(len(str(part.get("text", ""))) for part in content if isinstance(part, dict))
        chars += len(str(message.get("name") or ""))
    return int(chars / _CHARS_PER_TOKEN) + _PER_MESSAGE_OVERHEAD * len(messages) + max_tokens


def _budget_error(prompt_tokens: int, max_tokens: int, limit: int) -> str:
    """Explain *which* prompt is too big — the number alone sends people to the wrong knob."""
    return (
        f"this prompt is roughly {prompt_tokens} tokens and completion is capped at {max_tokens}, "
        f"so the request would not fit max_context_tokens={limit}. Shrink the prompt with "
        f"report.evidence_max_chars / report.evidence_items, investigation.max_promql_queries or "
        f"ssh.output_max_chars — or raise max_model_len on the vLLM server and this budget with it."
    )


# Keywords vLLM's structured-output backends compile into the grammar. Anything else in a
# schema is ignored by the backend, and a validation rule that only exists server-side in
# pydantic (maxLength, pattern, format) will *not* be enforced by the model — so it is dropped
# rather than left in a schema that looks stricter than it is.
_SCHEMA_KEYWORDS = frozenset(
    {
        "type", "properties", "required", "items", "enum", "const", "anyOf", "oneOf", "allOf",
        "additionalProperties", "minItems", "maxItems", "minLength", "maxLength", "minimum",
        "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "pattern", "title",
        "description", "default",
    }
)


def json_schema_for(model: type[BaseModel]) -> dict:
    """A JSON Schema shaped for guided decoding rather than for documentation.

    Pydantic emits `$ref`/`$defs` for nested models and `anyOf: [{type: X}, {type: null}]` for
    optionals. Both are legal JSON Schema and both cost the grammar compiler time — and on CPU
    inference compile time is paid per request. Nested schemas here are flat, so `$defs` are
    inlined and stashed onto the object schema, which is the form vLLM's json_schema mode
    accepts without a resolution step.
    """
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                resolved = defs.get(ref.removeprefix("#/$defs/"))
                if resolved is not None:
                    return inline(resolved)
            return {k: inline(v) for k, v in node.items()}
        if isinstance(node, list):
            return [inline(item) for item in node]
        return node

    return {k: v for k, v in inline(schema).items() if k in _SCHEMA_KEYWORDS}


def _nudge_json(messages: list[dict], json_schema: dict | None = None) -> list[dict]:
    """Add a JSON-only instruction (and the shape, if known) without mutating the caller's list.

    The instruction is merged into the leading system message rather than appended as a second
    one: Llama and Qwen chat templates expect a single system turn at the front, and a trailing
    system message is either dropped or renders oddly depending on the template.

    The schema is included because prompting cannot constrain decoding — showing the model the
    exact keys and allowed values is the only lever left, and a 400-character hint is cheap next
    to the repair call it saves.
    """
    instruction = _JSON_INSTRUCTION
    if json_schema:
        instruction = f"{instruction}\nSchema: {json.dumps(json_schema, separators=(',', ':'))}"
    copied = [dict(m) for m in messages]
    for message in copied:
        if message.get("role") == "system":
            message["content"] = f"{message.get('content', '')}\n{instruction}".strip()
            return copied
    return [{"role": "system", "content": instruction}, *copied]


def _is_guided_decoding_error(exc: Exception) -> bool:
    text = str(exc).lower()
    if any(marker in text for marker in _GUIDED_DECODING_ERRORS):
        return True
    # "does not support" alone is too broad (models reject tools and images that way too), so it
    # only counts as a structured-output rejection when the message is about JSON.
    return "not support" in text and ("json" in text or "schema" in text)


def resolve_api_key(reference: str) -> str:
    """The key a profile's ``api_key_env`` points at, or "" when there is none.

    An all-caps, whitespace-free string is treated as an *environment variable name* and
    looked up, because that is what the field is called and what the docs say. Anything else is
    the key itself. That makes ``api_key_env: "123"`` work (the labs use a literal placeholder)
    without logging "config references ${123}" or quietly sending a bogus bearer token, and it
    keeps ``api_key_env: TSAGENT_VLLM_API_KEY`` reading from the Secret.

    A name that points at nothing yields "" — no header. Sending the *name* as a bearer token is
    what a naive ``os.environ.get(name) or name`` does, and it turns a missing Secret into a 401
    that reads like the server rejected the request.
    """
    reference = (reference or "").strip()
    if not reference:
        return ""
    if reference.startswith(_LITERAL_KEY_PREFIX):
        return reference[len(_LITERAL_KEY_PREFIX):]
    from_env = os.environ.get(reference)
    if from_env:
        return from_env
    if _ENV_NAME.fullmatch(reference):
        # Looks like a variable name but nothing is set: almost certainly a missing Secret key.
        logger.warning(
            "api_key_env %r looks like an environment variable name but is not set; sending no "
            "API key. Use 'plain:%s' if it really is the key.", reference, reference,
        )
        return ""
    return reference


def _resolves(model: str) -> bool:
    """Whether LiteLLM can route this model name on its own.

    Asking LiteLLM directly beats maintaining our own prefix list: bare names for the big public
    providers (``claude-sonnet-5``, ``gpt-4o``) resolve without a prefix, while a served model
    name like ``Qwen/Qwen2.5-VL-7B-Instruct`` does not — ``Qwen`` is a HuggingFace org, not a
    provider.
    """
    try:
        from litellm import get_llm_provider
    except ImportError:  # litellm is an optional extra
        return True
    try:
        get_llm_provider(model=model)
    except Exception:  # noqa: BLE001 - any resolution failure means "not routable"
        return False
    return True


@dataclass
class LLMResponse:
    content: str
    model: str
    profile: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: list[dict] = field(default_factory=list)


class ProfileConfig(BaseModel):
    model: str
    api_base: str | None = None
    # Name of an env var holding the key, or the literal key itself. "plain:X" forces the literal
    # reading — needed when a real key looks like a variable name (all-caps, no whitespace).
    api_key_env: str = ""
    # Ollama only: the context window to run this model at. The server default is 2048 tokens,
    # so without this a long prompt is silently truncated (no error, no marker) — unlike vLLM,
    # where the same mistake shows up as a 400. Sent as the num_ctx option via extra_body.
    num_ctx: int | None = None
    timeout_seconds: int = 300
    max_tokens: int = 1024
    temperature: float = 0.1
    max_attempts: int = 3
    retry_backoff_seconds: float = 2.0
    # Total context the server accepts per request (input + output). vLLM's number is whatever
    # was passed as --max-model-len, and it is the number to set here: with prompt budgets that
    # add up to more than this, the server rejects the request and the step fails. None disables
    # the pre-flight budget check.
    max_context_tokens: int | None = None
    # How to ask for JSON: "response_format" sends the OpenAI field; "json_schema" adds the
    # model's Pydantic schema so vLLM constrains decoding to it (the model cannot emit a
    # malformed or over-long answer); "prompt" only instructs the model in the system message.
    structured_output: Literal["json_schema", "response_format", "prompt"] = "json_schema"


class LLMGateway:
    """Async LiteLLM wrapper with per-agent profiles, retries and a fallback chain."""

    def __init__(self, config_path: Path | str = Path("config/llm.yaml")):
        self.config_path = Path(config_path)
        raw = self._load_raw()
        self.defaults: dict[str, Any] = raw.get("defaults") or {}
        self.default_profile: str = os.environ.get(
            "TSAGENT_LLM_PROFILE", raw.get("default_profile", "llama-lab")
        )
        self.per_agent_overrides: dict[str, str] = raw.get("per_agent_overrides") or {}
        self.fallback_chain: list[str] = raw.get("fallback_chain") or []
        self.profiles: dict[str, ProfileConfig] = {
            name: ProfileConfig.model_validate({**self.defaults, **(cfg or {})})
            for name, cfg in (raw.get("profiles") or {}).items()
        }
        if not self.profiles:
            raise LLMError(f"no LLM profiles defined in {self.config_path}")
        self._normalize_models()

    def _normalize_models(self) -> None:
        """Ensure every model carries a LiteLLM provider prefix, and say so in the log.

        LiteLLM routes on a ``<provider>/<model>`` prefix. A served model name like
        ``Qwen/Qwen2.5-VL-7B-Instruct`` looks prefixed but ``Qwen`` is a HuggingFace org, not a
        provider, so the call fails instantly with "LLM Provider NOT provided" — once per agent,
        per incident, indefinitely. When the profile has an api_base it is an OpenAI-compatible
        endpoint and the prefix is inferable; when it does not, the config is simply wrong and
        should fail at boot rather than quietly degrade every investigation.
        """
        for name, profile in self.profiles.items():
            # `ollama/foo` resolves, but only the `ollama_chat/` route turns response_format
            # into Ollama's structured-output `format` field; the legacy completion route
            # ignores it. Silent difference between "asked for a schema" and "got one".
            if profile.model.startswith(_OLLAMA_COMPLETION_PREFIX):
                fixed = _OLLAMA_CHAT_PREFIX + profile.model[len(_OLLAMA_COMPLETION_PREFIX):]
                logger.info(
                    "profile '%s': %r uses the Ollama completion route, which ignores "
                    "response_format; using %r for structured output.",
                    name, profile.model, fixed,
                )
                profile.model = fixed
            if _resolves(profile.model):
                continue
            if profile.api_base:
                fixed = f"hosted_vllm/{profile.model}"
                logger.warning(
                    "profile '%s': model %r has no LiteLLM provider prefix; assuming an "
                    "OpenAI-compatible endpoint and using %r. Set this explicitly in llm.yaml.",
                    name, profile.model, fixed,
                )
                profile.model = fixed
            else:
                raise LLMError(
                    f"profile '{name}': model {profile.model!r} has no LiteLLM provider prefix "
                    f"and no api_base to infer one from. Use e.g. 'hosted_vllm/{profile.model}' "
                    f"for a vLLM endpoint, or 'openai/...', 'ollama/...', 'anthropic/...'."
                )
        logger.info(
            "LLM profiles: %s",
            ", ".join(f"{n}->{p.model}" for n, p in sorted(self.profiles.items())),
        )

    def _load_raw(self) -> dict:
        if not self.config_path.exists():
            logger.warning("%s missing, falling back to a bare ollama profile", self.config_path)
            return {
                "default_profile": "ollama",
                "profiles": {"ollama": {"model": "ollama/llama3.2:3b"}},
            }
        return load_yaml(self.config_path)

    # -- profile resolution -------------------------------------------------

    def profile_name_for(self, agent_name: str) -> str:
        return self.per_agent_overrides.get(agent_name, self.default_profile)

    def _chain_for(self, agent_name: str) -> list[str]:
        primary = self.profile_name_for(agent_name)
        chain = [primary] + [p for p in self.fallback_chain if p != primary]
        known = [p for p in chain if p in self.profiles]
        if not known:
            raise LLMError(f"profile '{primary}' for agent '{agent_name}' is not defined")
        return known

    # -- completion ---------------------------------------------------------

    async def complete(
        self,
        agent_name: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        json_schema: dict | None = None,
    ) -> LLMResponse:
        """Run a completion for ``agent_name``, walking the fallback chain on failure."""
        last_error: Exception | None = None
        for profile_name in self._chain_for(agent_name):
            profile = self.profiles[profile_name]
            for attempt in range(1, profile.max_attempts + 1):
                try:
                    return await self._call(
                        agent_name, profile_name, profile, messages, tools, max_tokens,
                        json_mode, json_schema,
                    )
                except ContextBudgetError as exc:
                    # Deterministic: the prompt does not get smaller, so a retry cannot help.
                    # Another profile may have a larger window, so the chain still advances.
                    last_error = exc
                    logger.error(
                        "request does not fit profile=%s: %s", profile_name, exc,
                    )
                    break
                except Exception as exc:  # noqa: BLE001 - provider errors are opaque by nature
                    # The estimate said it fits but the server disagreed (a different tokenizer,
                    # or max_context_tokens left unset). Same reasoning: do not retry, and turn
                    # the provider's 400 into the knob that fixes it.
                    if _is_context_error(exc):
                        last_error = exc
                        logger.error(
                            "server rejected a request on profile=%s as too long: %s",
                            profile_name, str(exc)[:300],
                        )
                        break
                    last_error = exc
                    # A server that rejects response_format will reject it every time, so flip
                    # this profile to prompt-based JSON for the rest of the process rather than
                    # burning the whole retry budget — and every future call — on the same error.
                    if (
                        json_mode
                        and profile.structured_output != "prompt"
                        and _is_guided_decoding_error(exc)
                    ):
                        profile.structured_output = "prompt"
                        logger.warning(
                            "profile '%s' rejected response_format (%s); falling back to "
                            "prompt-based JSON for this profile. Set structured_output: prompt "
                            "in llm.yaml to make this permanent.",
                            profile_name, str(exc)[:160],
                        )
                        # Retried here rather than by looping, so diagnosing the server's own
                        # config does not eat an attempt that the model may still need.
                        try:
                            return await self._call(
                                agent_name, profile_name, profile, messages, tools,
                                max_tokens, json_mode, json_schema,
                            )
                        except Exception as retry_exc:  # noqa: BLE001
                            last_error = retry_exc
                            logger.warning(
                                "llm call failed after dropping response_format: "
                                "agent=%s profile=%s: %s",
                                agent_name, profile_name, retry_exc,
                            )
                    else:
                        logger.warning(
                            "llm call failed: agent=%s profile=%s attempt=%d/%d: %s",
                            agent_name, profile_name, attempt, profile.max_attempts, exc,
                        )
                    if attempt < profile.max_attempts and profile.retry_backoff_seconds:
                        await asyncio.sleep(
                            min(profile.retry_backoff_seconds * 2 ** (attempt - 1), 10)
                        )
        raise LLMError(f"all LLM profiles failed for agent '{agent_name}': {last_error}")

    async def _call(
        self,
        agent_name: str,
        profile_name: str,
        profile: ProfileConfig,
        messages: list[dict],
        tools: list[dict] | None,
        max_tokens: int | None,
        json_mode: bool,
        json_schema: dict | None = None,
    ) -> LLMResponse:
        from litellm import acompletion  # imported lazily: heavy, and unused in unit tests

        completion_cap = max_tokens or profile.max_tokens
        self._check_context_budget(agent_name, profile_name, profile, messages, completion_cap)

        kwargs: dict[str, Any] = {
            "model": profile.model,
            "messages": messages,
            "timeout": profile.timeout_seconds,
            "temperature": profile.temperature,
            "max_tokens": completion_cap,
        }
        if profile.api_base:
            kwargs["api_base"] = profile.api_base
        key = resolve_api_key(profile.api_key_env)
        if key:
            kwargs["api_key"] = key
        if profile.num_ctx:
            # Ollama reads num_ctx from the options block; LiteLLM forwards an OpenAI-style
            # extra_body verbatim, so this is how the option gets there. Harmless elsewhere.
            kwargs["extra_body"] = {"num_ctx": profile.num_ctx}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        if json_mode:
            mode = profile.structured_output
            logger.info(
                "json mode: agent=%s mode=%s schema=%s",
                agent_name, mode, "yes" if json_schema else "no",
            )
            if mode == "json_schema" and json_schema:
                # vLLM compiles this into a grammar: the model physically cannot emit a key that
                # is not in the schema, a list longer than maxItems, or a value outside an enum.
                # That is what turns "one JSON step" into one pass instead of parse-retry-parse.
                kwargs["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": f"{agent_name}_output",
                        "schema": json_schema,
                    },
                }
            elif mode in ("json_schema", "response_format"):
                # json_schema mode with no schema to constrain to (a direct complete() call):
                # ask for an object without guided decoding rather than falling back to prose.
                kwargs["response_format"] = {"type": "json_object"}
            else:
                kwargs["messages"] = _nudge_json(messages, json_schema)

        started = time.perf_counter()
        response = await acompletion(**kwargs)
        latency_ms = int((time.perf_counter() - started) * 1000)

        choice = response.choices[0].message
        raw_tool_calls = getattr(choice, "tool_calls", None) or []
        tool_calls = [
            {
                "id": getattr(tc, "id", ""),
                "name": tc.function.name,
                "arguments": tc.function.arguments,
            }
            for tc in raw_tool_calls
        ]
        usage = getattr(response, "usage", None)
        result = LLMResponse(
            content=choice.content or "",
            model=profile.model,
            profile=profile_name,
            latency_ms=latency_ms,
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
            tool_calls=tool_calls,
        )
        logger.info(
            "llm ok: agent=%s profile=%s model=%s latency=%dms tokens=%d/%d tools=%d",
            agent_name, profile_name, profile.model, latency_ms,
            result.prompt_tokens, result.completion_tokens, len(tool_calls),
        )
        return result

    def _check_context_budget(
        self,
        agent_name: str,
        profile_name: str,
        profile: ProfileConfig,
        messages: list[dict],
        max_tokens: int,
    ) -> None:
        """Refuse a request that cannot fit ``max_context_tokens``, before it is sent.

        Without this the request goes out, vLLM answers 400 "maximum context length", and the
        step degrades — which is exactly how the report step used to fail on a 4k-window
        deployment while every individual prompt looked reasonable. Checking first also turns a
        provider error into a message that names the knob to turn.
        """
        limit = profile.max_context_tokens
        if not limit:
            return
        prompt_tokens = estimate_tokens(messages)
        if prompt_tokens + max_tokens <= limit:
            return
        logger.error(
            "context budget exceeded: agent=%s profile=%s prompt~%d + completion %d > %d",
            agent_name, profile_name, prompt_tokens, max_tokens, limit,
        )
        raise ContextBudgetError(
            f"agent '{agent_name}' on profile '{profile_name}': "
            + _budget_error(prompt_tokens, max_tokens, limit)
        )

    # -- structured output --------------------------------------------------

    async def complete_json(
        self,
        agent_name: str,
        messages: list[dict],
        schema: type[T],
        max_tokens: int | None = None,
    ) -> T:
        """Complete and validate against ``schema``, re-prompting once on a parse failure.

        With ``structured_output: json_schema`` the schema is sent to the server, so the first
        answer already conforms and the repair turn below never runs. With the prompt fallback
        it still does, exactly once — a small model gets a second try, not a loop.
        """
        response = await self.complete(
            agent_name,
            messages,
            max_tokens=max_tokens,
            json_mode=True,
            json_schema=json_schema_for(schema),
        )
        try:
            return schema.model_validate(extract_json(response.content))
        except (ValueError, ValidationError) as exc:
            logger.warning("structured output invalid for agent=%s: %s", agent_name, exc)
            repair = messages + [
                {"role": "assistant", "content": response.content},
                {
                    "role": "user",
                    "content": (
                        f"That was not valid for the required schema ({exc}). "
                        "Reply with the corrected JSON object only — no prose, no code fence."
                    ),
                },
            ]
            retry = await self.complete(
                agent_name,
                repair,
                max_tokens=max_tokens,
                json_mode=True,
                json_schema=json_schema_for(schema),
            )
            try:
                return schema.model_validate(extract_json(retry.content))
            except (ValueError, ValidationError) as exc2:
                raise LLMError(f"agent '{agent_name}' produced unusable JSON: {exc2}") from exc2


def extract_json(text: str) -> Any:
    """Pull a JSON value out of a model response, tolerating fences and surrounding prose."""
    text = (text or "").strip()
    if not text:
        raise ValueError("empty response")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fenced = _JSON_FENCE.search(text)
    if fenced:
        try:
            return json.loads(fenced.group(1).strip())
        except json.JSONDecodeError:
            pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return json.loads(text[start : end + 1])
    raise ValueError(f"no JSON object found in response: {text[:200]!r}")

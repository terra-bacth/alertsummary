# Running tsagent against `vllm-cpu-llama-3-1-8b-instruct`

Your Deployment (`meta-llama/Llama-3.1-8B-Instruct`, `--max-model-len 32768`,
`--max-num-batched-tokens 8192`, 32 CPU / 70Gi, 20 GB KV cache) is a sound
configuration. **It is not what caused the "context length" error.** Three things in
the app were:

1. **Prompts were budgeted for a 4096-token window** by guesswork, not measured.
2. **Nothing checked that prompt + completion cap fit what vLLM accepts.** When it did
   not fit, you got vLLM's own `maximum context length` 400 back and the step degraded.
3. **`--max-model-len` has a silent trap:** if the arg is ever dropped or reformatted,
   vLLM's default is **4096**, and everything looks like a "context length issue" on a
   server you believe is at 32k. `--max-model-len "32768"` is correct as written.

## What changed in the app (branch `arena/7d1414db-alertsummary`, commit `4c31d3a`)

| Before | After |
|---|---|
| JSON asked for by prompting (or `{"type":"json_object"}`) | `response_format: {type: json_schema}` carrying each agent's Pydantic schema — vLLM compiles it into a grammar, so the answer **cannot** be malformed or over-long |
| Malformed JSON → a second "repair" call (3× CPU cost) | First pass conforms; the repair path stays only as a fallback |
| Prompt budgets guessed against 4k | `max_context_tokens` per profile (= your `--max-model-len`), checked **before** sending |
| Overflow → vLLM 400, retried 3× | Overflow → fails fast, names the oversized knob, moves to the next profile |
| `report.evidence_*`, `ssh.output_max_chars` cut for 4k | Sized for 32k; the rendered report always shows *all* evidence anyway |

Measured worst case per agent (schema + completion cap included): **3.3k tokens** against
your 32768 window. Nothing in the pipeline is near the limit any more.

## Wiring it to your Route

`config/llm.yaml` → `llama-lab` is already pointed at `meta-llama/Llama-3.1-8B-Instruct`
with `max_context_tokens: 32768` and `structured_output: json_schema`. Set the Route:

```bash
# point the app at your Route (no trailing slash, /v1 included)
oc set env deploy/tsagent TSAGENT_VLLM_API_BASE="http://<your-route-host>/v1"

# if the Route terminates TLS, use https:// and let the app trust the CA (trustedCABundle)
```

Or deploy the whole thing with the matching Helm preset:

```bash
helm upgrade --install tsagent deploy/helm/tsagent -n tsagent \
  -f deploy/helm/tsagent/values-llama31-8b-cpu.yaml \
  --set env.TSAGENT_VLLM_API_BASE="http://<your-route-host>/v1"
```

That preset runs **one model for all agents** (`per_agent_overrides: {}`) — with a single
CPU deployment, routing the planner to a `qwen3-lab` Route that does not exist fails that
agent on every incident. If you do run one Llama only, override the per-agent entries.

## Two checks before you trust the report

```bash
# 1. What does the server actually accept? (not what you think you passed)
oc exec deploy/vllm-cpu-llama-3-1-8b-instruct -- \
  curl -s localhost:8000/v1/models | jq '.data[0].max_model_len'

# 2. Does the server honour a schema, or reject it?
curl -s http://<route>/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "meta-llama/Llama-3.1-8B-Instruct",
  "messages": [{"role":"user","content":"Name one symptom of a full disk."}],
  "max_tokens": 64,
  "response_format": {"type":"json_schema","json_schema":{"name":"t","schema":{
    "type":"object","properties":{"symptom":{"type":"string"}},"required":["symptom"]}}}
}' | jq '.choices[0].message.content'
```

If **2** returns `{"symptom": "..."}` you get the one-pass behaviour. If it returns a
400 mentioning guided decoding / xgrammar / outlines, the app downgrades that profile to
prompting automatically and logs a warning — but you lose the guarantee, so it is worth
fixing on the server side (a vLLM build with a working structured-output backend).

## Behaviour expectations on this hardware

* `--max-num-seqs 4` with 20 GB KV cache is the real ceiling: a handful of concurrent 32k
  requests would not fit. Effectively you are running one investigation at a time.
* Prefill dominates. A 2–3k-token prompt on 32 OMP threads with 8k chunked prefill is one
  chunk — that is why the report prompts were kept around 1.7k rather than "all the
  evidence".
* `reflection.enabled` is the first knob to turn off if an incident takes too long: it is
  an extra LLM call per step and rarely changes the verdict on an 8B.
* Concurrency > 1 investigation: `--max-num-seqs` is not the limiter you want to raise
  before KV cache (`VLLM_CPU_KVCACHE_SPACE`) is.

## Why the JSON schema helps with your goal

You asked for JSON schema mode so the model returns "specific data required". Two effects,
only one of which is about tokens:

* **Correctness/shape**: guided decoding makes `root_cause`, `confidence`,
  `recommendations[]`, `caveats[]`, `timeline[]` structurally guaranteed — the report
  template renders evidence itself, so the model can no longer invent a query result or
  drop the field the report needs.
* **Cost**: no malformed answer → no repair call. On CPU that is the difference between one
  pass and three.
* It does **not** shrink context by itself. What it does remove is the old workaround of
  cutting prompts to the bone to make parse failures rarer — budgets now come from the
  server's real window.

## Note on the guarantee

vLLM's guided decoding constrains the *shape*, not the *truth*: a `maxItems: 4` list is
guaranteed, a truthful root cause is not. The report template already treats evidence as
fact (rendered from what was executed) and the model's contribution as opinion, and caps
confidence when no evidence was verified. Keep that split; do not move evidence rendering
into the model just because the JSON now validates.

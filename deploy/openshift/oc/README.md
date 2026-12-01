# tsagent on OpenShift with plain `oc apply`

No Helm, no Kustomize. Manifests you can read in one sitting, applied into one project. Config
lives in ConfigMaps **in the cluster**: after the first install, the cluster is the source of
truth and editing the repo does not change what runs.

```
deploy/openshift/oc/
├── 10-configmaps.yaml      settings.yaml + llm.yaml + clusters.yaml, allowlist, runbooks, knowledge
├── 20-deployment.yaml      Deployment (1 replica), ServiceAccount, PVC
├── 30-env.yaml             tsagent-env ConfigMap: TSAGENT_* and the LLM Route endpoints
├── 40-service-route.yaml   Service + Route (edge TLS, 1h timeout for the SSE dashboard)
├── 50-build.yaml           ImageStream + BuildConfig (delete if you use an external registry)
├── 60-networkpolicy.yaml   ingress-only policy; egress is deliberately open (see the file)
├── 70-trusted-ca.yaml      optional: cluster CA bundle for https:// Routes
└── config/                 the SEED files rendered into 10-configmaps.yaml
```

---

## 1. Install

```bash
oc new-project tsagent

# namespaces + image, before anything else
oc apply -f deploy/openshift/oc/20-deployment.yaml
oc apply -f deploy/openshift/oc/50-build.yaml
oc start-build tsagent -n tsagent --follow

# config and env (edit first — see step 2)
oc apply -f deploy/openshift/oc/10-configmaps.yaml
oc apply -f deploy/openshift/oc/30-env.yaml

# service + route, then rollout
oc apply -f deploy/openshift/oc/40-service-route.yaml
oc apply -f deploy/openshift/oc/60-networkpolicy.yaml
oc rollout latest deploy/tsagent -n tsagent

oc get route tsagent -n tsagent -o jsonpath='{.spec.host}{"\n"}'
```

Optional, depending on your setup:

| File | When |
|---|---|
| `70-trusted-ca.yaml` | LLM Prometheus/Route URLs are `https://` and the pod logs certificate errors |
| `50-build.yaml` | delete when you have your own image; set `image:` in `20-deployment.yaml` |

SSH and credentials are Secrets, never in the ConfigMaps:

```bash
oc create secret generic tsagent-ssh -n tsagent \
  --from-file=sshPrivateKey=$HOME/.ssh/tsagent_ed25519 \
  --from-file=sshKnownHosts=./known_hosts

oc create secret generic tsagent-env-secrets -n tsagent \
  --from-literal=TSAGENT_DIRECTOR_PASSWORD=... \
  --from-literal=TSAGENT_PROM_TOKEN=...
```

---

## 2. Fill in your estate (the five endpoints)

`llm.yaml` has a profile per model. Two things must match the deployment exactly, and both are
a 404 on every call when they do not: the **Route host** and the **served model name**.

```bash
oc get route -A | grep -Ei 'vllm|ollama|llama|qwen'
oc get deploy -A -o yaml | grep -E -- '--model|--max-model-len'    # vLLM: what it actually serves
```

Then set the endpoints in one place — `30-env.yaml`, or live:

```bash
oc set env deploy/tsagent -n tsagent \
  LLAMA31_API_BASE=http://llama31-vllm.apps.cluster.example/v1 \
  QWEN3_API_BASE=http://qwen3-vllm.apps.cluster.example/v1 \
  OLLAMA_API_BASE=http://ollama.apps.cluster.example
```

`llm.yaml` reads them as `"${LLAMA31_API_BASE:-http://placeholder}"`, so the file itself rarely
needs editing. The shapes differ and that is the single most common mistake:

| Backend | `model:` prefix | `api_base` | Window setting |
|---|---|---|---|
| vLLM | `hosted_vllm/<served name>` | `http://<route>/v1` | `max_context_tokens:` = `--max-model-len` |
| Ollama | `ollama_chat/<name:tag>` | `http://<route>` — **no** `/v1` | `num_ctx:` (never leave it out) |

> **Ollama's default context is 2048 tokens and it truncates silently.** No error, no warning,
> the prompt is just shortened and the model answers confident nonsense. `num_ctx` is set on
> every Ollama profile in this bundle for that reason. vLLM's equivalent default is 4096 — it
> does error, which is at least honest.

### Which agents use which model

`per_agent_overrides` in `llm.yaml` (empty by default: every agent on `default_profile`). With
5 endpoints, a reasonable split is:

```yaml
per_agent_overrides:
  planner: qwen3-32b       # strongest reasoner for the plan
  report: qwen3-32b        # and for the RCA text
  promql: llama31-8b
  reflection: llama31-8b   # one extra call per step; keep it cheap
  decision: llama31-8b
  node_agent: llama31-8b
```

Only route to profiles that exist — an override naming a missing profile fails that agent on
every incident. The preflight checks exactly this.

---

## 3. Verify before an incident needs it

```bash
oc exec deploy/tsagent -n tsagent -- python -m tsagent preflight
curl -s https://$(oc get route tsagent -n tsagent -o jsonpath='{.spec.host}')/api/preflight | jq
```

It checks, per profile: the Route answers; the model you named is the model it serves; the
server actually honours the JSON schema (not just accepts the field); and the window is the
size the config claims. Then it prints which agent is routed where. Exit code is 1 on a hard
failure, so it can gate CI or an initContainer.

```
preflight: FAIL

[FAIL] profile qwen3-32b (hosted_vllm) -> http://qwen3-vllm.apps.example/v1
       model hosted_vllm/Qwen/Qwen3-32B
       [FAIL] model: 'Qwen/Qwen3-32B' is not served here; the endpoint lists: Qwen/Qwen3-32B-AWQ
              fix: use the exact served name from that list
[warn] profile llama4-16b (hosted_vllm) -> http://llama4-vllm.apps.example/v1
       [warn] probe: the server accepted the schema but answered prose, so it is not enforcing it
              fix: vLLM: start the server with a structured-output backend
[ok] profile ollama-llama3-8b (ollama_chat) -> http://ollama.apps.example
```

---

## 4. Day 2: editing config in the cluster

```bash
oc edit configmap tsagent-config -n tsagent        # settings.yaml, llm.yaml, clusters.yaml
oc rollout restart deploy/tsagent -n tsagent       # REQUIRED: a ConfigMap edit does not roll the pod
```

That is the whole model: **the ConfigMap is the source of truth**. `oc apply -f
10-configmaps.yaml` will not overwrite an existing ConfigMap, so re-applying the bundle is
safe after a first install — and to reset to the shipped seed:

```bash
oc delete configmap tsagent-config -n tsagent
oc apply -f deploy/openshift/oc/10-configmaps.yaml
```

To change the seed itself, edit `deploy/openshift/oc/config/*.yaml`, then:

```bash
scripts/render-oc-config.sh          # regenerate 10-configmaps.yaml / 30-env.yaml
scripts/render-oc-config.sh --check  # exit 1 when the manifest is stale (tests run this)
```

For a one-off, `oc set env` is often faster than editing the ConfigMap:

```bash
oc set env deploy/tsagent -n tsagent TSAGENT_REFLECTION__ENABLED=false
oc set env deploy/tsagent -n tsagent TSAGENT_REPORT__EVIDENCE_MAX_CHARS=800
```

Precedence is `built-in default < settings.yaml (ConfigMap) < TSAGENT_* env var`, so env vars
win. `llm.yaml` and `clusters.yaml` have no env equivalent — edit the ConfigMap for those.

> **If a ConfigMap edit seems to do nothing**, the pod was not restarted. This is the one
> operational sharp edge of plain `oc apply`: Helm and Kustomize both put a checksum/hash in
> the pod template so a config change rolls the Deployment automatically. `oc rollout restart`
> is the manual equivalent.

---

## 5. HTTPS Routes

If a Route terminates TLS (`edge`/`reencrypt`), the host certificate is signed by the cluster's
own CA, which is not in the image's trust store. Two options:

```bash
# Trust the cluster CA (preferred: one ConfigMap, App teams already have this permission)
oc apply -f deploy/openshift/oc/70-trusted-ca.yaml
# then add the mount + env vars (they are in 20-deployment.yaml's comments / the Helm chart's
# trustedCABundle block):
#   volume: configMap tsagent-trusted-ca, item ca-bundle.crt -> /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem
#   env: SSL_CERT_FILE, REQUESTS_CA_BUNDLE = that path
```

or, for a lab only, call the Service directly over plain HTTP instead of the Route
(`http://<service>.<namespace>.svc:8000/v1`) — no CA involved.

---

## 6. AlertManager

Point it at the Route, not the Service:

```yaml
receivers:
  - name: tsagent
    webhook_configs:
      - url: https://tsagent.apps.cluster.example/alerts
        send_resolved: true
        max_alerts: 0      # 0 = no cap; the correlation engine wants every alarm
```

`send_resolved: true` matters: the correlator decides whether to raise an incident based on
alarms resolving inside the window. Without resolved notifications, every flap becomes an
incident.

---

## 7. Troubleshooting

| Symptom | Cause |
|---|---|
| `CreateContainerConfigError`, missing ConfigMap | applied `20-` before `10-`/`30-` |
| Pod runs, `/api/preflight` shows `no api_base` | a profile's `${VAR}` is empty and has no default |
| `404 model not found` on every call | served name ≠ config name — run the preflight |
| Report has truncated/garbled reasoning, no error | Ollama profile without `num_ctx` (2048 default) |
| `maximum context length` 400 | `max_context_tokens` larger than the server's `--max-model-len` |
| `CrashLoopBackOff`, `bind: address family not supported` | no IPv6 in the pod network: `TSAGENT_HOST=0.0.0.0` (already set) |
| Config edit ignored | `oc rollout restart deploy/tsagent` |
| Dashboard reconnects every 30s | the Route's 1h timeout annotation is gone |
| SSH: `node ... is not in the overcloud inventory` | inventory lookup failed, or the alarm's host label does not match the cluster — check `list_nodes` in the log |

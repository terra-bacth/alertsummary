#!/usr/bin/env bash
# Render deploy/openshift/oc/config/*.yaml into the ConfigMap manifest (10-configmaps.yaml),
# and 30-env.yaml's tsagent-env ConfigMap from env.properties.
#
# Why a script: a plain `oc apply -f 10-configmaps.yaml` cannot read a file from disk, so the
# YAML has to be embedded in the manifest. The embedding must be exact — a hand-edited copy
# drifting from deploy/openshift/oc/config/ is the bug this script exists to prevent.
#
#   scripts/render-oc-config.sh            # regenerate
#   scripts/render-oc-config.sh --check    # exit 1 if the manifest is stale (CI)
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
seed="$root/deploy/openshift/oc/config"
out="$root/deploy/openshift/oc/10-configmaps.yaml"
envout="$root/deploy/openshift/oc/30-env.yaml"
check=false
[[ "${1:-}" == "--check" ]] && check=true

indent() { sed 's/^/    /'; }

render() {
  local files=(
    "settings.yaml:$seed/settings.yaml"
    "llm.yaml:$seed/llm.yaml"
    "clusters.yaml:$seed/clusters.yaml"
  )
  cat <<'EOF'
# ConfigMaps for tsagent. These are SEEDS: `oc apply -f` creates them if they are absent and
# leaves an existing (possibly hand-edited) ConfigMap alone. After the first install, the
# cluster copy is the source of truth — edit it there:
#
#   oc edit configmap tsagent-config -n tsagent
#   oc rollout restart deploy/tsagent -n tsagent     # a ConfigMap edit does NOT roll the pod
#
# This file is generated from deploy/openshift/oc/config/ by scripts/render-oc-config.sh.
# Edit the files under config/, re-run the script, apply. To see what would change:
#   oc get cm tsagent-config -n tsagent -o jsonpath='{.data.llm\.yaml}' | diff - config/llm.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: tsagent-config
  labels:
    app.kubernetes.io/name: tsagent
    app.kubernetes.io/part-of: tsagent
    app.kubernetes.io/component: config
data:
EOF
  local pair name path
  for pair in "${files[@]}"; do
    name="${pair%%:*}"; path="${pair#*:}"
    printf '  %s: |\n' "$name"
    indent < "$path"
  done
  cat <<'EOF'
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: tsagent-allowlist
  labels:
    app.kubernetes.io/name: tsagent
    app.kubernetes.io/part-of: tsagent
    app.kubernetes.io/component: config
data:
  # The security boundary for node access. Generated from config/ssh_allowlist.yaml.
  ssh_allowlist.yaml: |
EOF
  indent < "$seed/ssh_allowlist.yaml"
  cat <<'EOF'
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: tsagent-runbooks
  labels:
    app.kubernetes.io/name: tsagent
    app.kubernetes.io/part-of: tsagent
    app.kubernetes.io/component: config
data:
EOF
  local rb
  for rb in "$seed"/runbooks/*.yaml; do
    printf '  %s: |\n' "$(basename "$rb")"
    indent < "$rb"
  done
  cat <<'EOF'
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: tsagent-knowledge
  labels:
    app.kubernetes.io/name: tsagent
    app.kubernetes.io/part-of: tsagent
    app.kubernetes.io/component: config
data:
  # Known-good PromQL used as worked examples.
  promql_library.yaml: |
EOF
  indent < "$seed/promql_library.yaml"
  # Optional metric catalogues: config/metrics/<cluster-key>.txt, one metric per line.
  shopt -s nullglob
  local metrics=("$seed"/metrics/*.txt)
  shopt -u nullglob
  for rb in "${metrics[@]}"; do
    printf '  %s: |\n' "$(basename "$rb")"
    indent < "$rb"
  done
}

render_env() {
  cat <<'EOF'
# Process settings (TSAGENT_*) and secret references for tsagent.
#
# Everything here can also be set with `oc set env deploy/tsagent NAME=value`, which edits the
# Deployment rather than this ConfigMap. Both work; this file is for the settings you want
# versioned. https://docs.openshift.com — "environment variables" — is the same mechanism.
apiVersion: v1
kind: ConfigMap
metadata:
  name: tsagent-env
  labels:
    app.kubernetes.io/name: tsagent
    app.kubernetes.io/part-of: tsagent
    app.kubernetes.io/component: config
data:
  TSAGENT_LOG_LEVEL: INFO
  TSAGENT_LOG_FORMAT: json
  TSAGENT_ACCESS_LOG: "true"
  TSAGENT_HOST: 0.0.0.0
  TSAGENT_PORT: "8080"
  TSAGENT_CORS_ORIGINS: "*"
  TSAGENT_METRICS_ENABLED: "true"
  TSAGENT_TIMEOUT_KEEP_ALIVE: "5"
  TSAGENT_TIMEOUT_GRACEFUL_SHUTDOWN: "20"
  TSAGENT_FORWARDED_ALLOW_IPS: "*"
  LITELLM_LOCAL_MODEL_COST_MAP: "True"
  LITELLM_TELEMETRY: "False"
  # Where the vLLM / Ollama Routes actually are. llm.yaml references these with ${VAR} so the
  # Route list lives in one place instead of being repeated in every profile. Read from
  # deploy/openshift/oc/config/endpoints.properties; comments there are not rendered.
EOF
  if [[ -f "$seed/endpoints.properties" ]]; then
    # NAME=value -> NAME: "value" (YAML), so a value with : or spaces cannot break the manifest.
    grep -E '^[A-Z][A-Z0-9_]*=' "$seed/endpoints.properties" \
      | while IFS='=' read -r key value; do
          printf '  %s: "%s"\n' "$key" "${value//\"/\\\"}"
        done
  fi
}

if $check; then
  if ! diff -q <(render) "$out" >/dev/null 2>&1; then
    echo "out of date: deploy/openshift/oc/10-configmaps.yaml"
    echo "run scripts/render-oc-config.sh"
    exit 1
  fi
  if ! diff -q <(render_env) "$envout" >/dev/null 2>&1; then
    echo "out of date: deploy/openshift/oc/30-env.yaml"
    echo "run scripts/render-oc-config.sh"
    exit 1
  fi
  echo "openshift/oc manifests are in sync with deploy/openshift/oc/config/"
  exit 0
fi

render > "$out"
render_env > "$envout"
echo "rendered deploy/openshift/oc/10-configmaps.yaml from deploy/openshift/oc/config/"
echo "rendered deploy/openshift/oc/30-env.yaml"

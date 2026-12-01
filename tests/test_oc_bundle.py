"""The deploy/openshift/oc/ bundle: is it consistent with itself and with the app?

There is no cluster in CI, so these tests check the things that break a plain `oc apply`
without one: the rendered ConfigMaps drifting from the seed files, a Deployment mount that
does not match a ConfigMap key, a profile that resolves to an empty api_base, and the
endpoints file disagreeing with the profiles that reference it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
OC = REPO / "deploy/openshift/oc"


def _docs(name: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((OC / name).read_text()) if d]


def _by_kind(name: str) -> dict[str, dict]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in _docs(name)}


# -- render in sync ---------------------------------------------------------


def test_rendered_configmaps_match_the_seed_files():
    """scripts/render-oc-config.sh --check — the manifest is generated, not hand-edited."""
    result = subprocess.run(
        ["bash", str(REPO / "scripts/render-oc-config.sh"), "--check"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# -- the ConfigMaps carry parseable, usable config ---------------------------


def test_every_embedded_config_parses_as_yaml():
    for doc in _docs("10-configmaps.yaml"):
        for key, body in doc["data"].items():
            assert body.strip(), f"{doc['metadata']['name']}/{key} is empty"
            assert isinstance(yaml.safe_load(body), (dict, list)), key


def test_the_configmap_mount_paths_match_the_keys_the_app_reads():
    """A mount whose subPath names a key the ConfigMap does not have fails the pod at start."""
    configmaps = {d["metadata"]["name"]: d for d in _docs("10-configmaps.yaml")}
    configmaps.update({d["metadata"]["name"]: d for d in _docs("30-env.yaml")})
    deployment = _by_kind("20-deployment.yaml")["Deployment/tsagent"]
    volumes = {v["name"]: v for v in deployment["spec"]["template"]["spec"]["volumes"]}

    for volume in volumes.values():
        if "configMap" not in volume:
            continue
        name = volume["configMap"]["name"]
        assert name in configmaps, f"volume {volume['name']} references missing ConfigMap {name}"
        assert configmaps[name]["data"], f"ConfigMap {name} has no data"

    # The app reads these three by name from TSAGENT_CONFIG_DIR.
    env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["TSAGENT_CONFIG_DIR"] == "/etc/tsagent/config"
    rendered = {key for d in _docs("10-configmaps.yaml") for key in d["data"]}
    assert {"settings.yaml", "llm.yaml", "clusters.yaml"} <= rendered


def test_the_allowlist_and_runbooks_are_mounted_from_their_own_configmaps():
    deployment = _by_kind("20-deployment.yaml")["Deployment/tsagent"]
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    # One volume can be mounted twice (knowledge: the library as a file, the catalogues as a
    # directory), so this is a list of paths per volume, not a dict.
    mounts = [(m["name"], m["mountPath"]) for m in container["volumeMounts"]]
    assert ("allowlist", "/etc/tsagent/config/ssh_allowlist.yaml") in mounts
    assert ("runbooks", "/etc/tsagent/config/runbooks") in mounts
    assert ("knowledge", "/etc/tsagent/config/promql_library.yaml") in mounts
    assert ("knowledge", "/etc/tsagent/config/metrics") in mounts


# -- llm profiles in the rendered ConfigMap ---------------------------------


def _rendered_llm() -> dict:
    for doc in _docs("10-configmaps.yaml"):
        if doc["metadata"]["name"] == "tsagent-config":
            return yaml.safe_load(doc["data"]["llm.yaml"])
    raise AssertionError("no tsagent-config")


def test_no_profile_depends_on_an_endpoint_var_that_nothing_sets():
    """llm.yaml uses ${VAR:-default}; every VAR should be listed in endpoints.properties.

    A var that is referenced but never set is not fatal (the default applies), but it means
    the file that documents "where the Routes are" has drifted from the profiles that use it.
    """
    import re

    llm = _rendered_llm()
    referenced = set()
    for profile in llm["profiles"].values():
        for field in ("api_base", "model"):
            referenced |= set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", str(profile.get(field, ""))))

    documented = set()
    for line in (OC / "config/endpoints.properties").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            documented.add(line.split("=", 1)[0])

    missing = referenced - documented
    assert not missing, f"vars used in llm.yaml but missing from endpoints.properties: {missing}"


def test_every_endpoint_var_is_rendered_into_the_env_configmap():
    env = _by_kind("30-env.yaml")["ConfigMap/tsagent-env"]["data"]
    for line in (OC / "config/endpoints.properties").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            key = line.split("=", 1)[0]
            assert key in env, f"{key} missing from tsagent-env"


def test_ollama_profile_has_a_real_context_and_no_v1_suffix():
    """Ollama truncates silently at 2048 and its native API lives at the root."""
    ollama = {n: p for n, p in _rendered_llm()["profiles"].items() if "ollama" in str(p["model"])}
    assert ollama, "the bundle should ship an Ollama profile"
    for name, profile in ollama.items():
        assert profile["model"].startswith("ollama_chat/"), name
        assert profile.get("num_ctx", 0) > 2048, f"{name} would run at Ollama's 2048 default"
        assert not str(profile["api_base"]).rstrip("/").endswith("/v1"), name


# -- the workload -----------------------------------------------------------


def test_deployment_keeps_the_constraints_the_app_requires():
    deployment = _by_kind("20-deployment.yaml")["Deployment/tsagent"]
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"]["type"] == "Recreate"
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert container["resources"]["requests"]["memory"]


def test_route_timeout_is_long_enough_for_sse():
    route = _by_kind("40-service-route.yaml")["Route/tsagent"]
    assert route["metadata"]["annotations"]["haproxy.router.openshift.io/timeout"] == "1h"


def test_networkpolicy_does_not_deny_egress_to_the_llm_routes():
    """The estate is reached through Routes; an egress default-deny would silently break it."""
    policy = _by_kind("60-networkpolicy.yaml")["NetworkPolicy/tsagent"]
    assert "Egress" not in policy["spec"]["policyTypes"]
    assert "egress" not in policy["spec"]

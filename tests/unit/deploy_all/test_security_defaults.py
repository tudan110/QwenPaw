"""Packaging security regressions; no cluster or image build is required."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[3]
CHART = ROOT / "deploy-all/qwenpaw/helm/qwenpaw"
BUNDLE = ROOT / "deploy-all/helm/cnos-inoe-agent-1.1.6.tgz"


def render(chart: Path = CHART, *args: str) -> list[dict]:
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm is not installed")
    # Only the umbrella packaging step generates MCP resources.
    chart_args = ("--set", "zhiguanMcp.enabled=false") if chart == CHART else ()
    result = subprocess.run(
        [helm, "template", "security-test", str(chart), *chart_args, *args],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def resource(documents: list[dict], kind: str) -> dict:
    return next(
        doc
        for doc in documents
        if doc["kind"] == kind and doc["metadata"]["name"] == "qwenpaw"
    )


@pytest.mark.parametrize("chart", [CHART, BUNDLE])
def test_chart_and_shipped_bundle_use_restricted_defaults(chart: Path) -> None:
    documents = render(chart)
    service = resource(documents, "Service")["spec"]
    assert service["type"] == "ClusterIP"
    assert "nodePort" not in service["ports"][0]

    pod = resource(documents, "Deployment")["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    context = pod["securityContext"]
    assert context["runAsNonRoot"] is True
    assert context["runAsUser"] == context["runAsGroup"] == 10001
    assert context["fsGroup"] == 10001
    assert context["fsGroupChangePolicy"] == "OnRootMismatch"
    assert context["seccompProfile"]["type"] == "RuntimeDefault"
    assert {item["name"] for item in pod["initContainers"]} == {
        "pvc-layout-bootstrap",
        "managed-seed-sync",
    }
    for container in pod["containers"] + pod["initContainers"]:
        security = container["securityContext"]
        assert security["allowPrivilegeEscalation"] is False
        assert security["readOnlyRootFilesystem"] is True
        assert security["capabilities"]["drop"] == ["ALL"]
    app = pod["containers"][0]
    env = {item["name"]: item["value"] for item in app["env"] if "value" in item}
    assert env["QWENPAW_SSO_TOKEN_REQUIRED"] == "true"
    assert env["QWENPAW_ADMIN_INOE_USER_IDS"] == "1"
    assert env["QWENPAW_INTERNAL_API_ORIGINS"] == "http://qwenpaw:8088"
    assert "QWENPAW_AUTH_ENABLED" not in env
    assert app["envFrom"][0]["secretRef"] == {
        "name": "qwenpaw-runtime-secrets",
        "optional": True,
    }
    mounts = {item["mountPath"] for item in app["volumeMounts"]}
    assert {
        "/app/runtime",
        "/tmp",
        "/app/working",
        "/app/working.secret",
        "/app/working.backups",
    } <= mounts

    assert all(doc["kind"] != "NetworkPolicy" for doc in documents)


def test_explicit_nodeport_service_override() -> None:
    documents = render(
        CHART, "--set", "service.type=NodePort,service.nodePort=30088"
    )
    service = resource(documents, "Service")["spec"]
    assert service["type"] == "NodePort"
    assert service["ports"][0]["nodePort"] == 30088
    cluster_ip = resource(
        render(CHART, "--set", "service.nodePort=30088"),
        "Service",
    )
    assert "nodePort" not in cluster_ip["spec"]["ports"][0]


@pytest.mark.parametrize("chart,prefix", [(CHART, ""), (BUNDLE, "qwenpaw.")])
def test_operator_can_override_default_admin_to_empty(
    chart: Path, prefix: str
) -> None:
    deployment = resource(
        render(
            chart,
            "--set-string",
            f"{prefix}env.QWENPAW_ADMIN_INOE_USER_IDS=",
        ),
        "Deployment",
    )
    env = {
        item["name"]: item["value"]
        for item in deployment["spec"]["template"]["spec"]["containers"][0][
            "env"
        ]
        if "value" in item
    }
    assert env["QWENPAW_ADMIN_INOE_USER_IDS"] == ""


@pytest.mark.parametrize("chart,prefix", [(CHART, ""), (BUNDLE, "qwenpaw.")])
def test_legacy_values_cannot_restore_removed_network_policies(
    chart: Path, prefix: str
) -> None:
    documents = render(chart, "--set", f"{prefix}networkPolicy.enabled=true")
    assert all(doc["kind"] != "NetworkPolicy" for doc in documents)


@pytest.mark.parametrize(
    "args",
    [
        ["--set", "persistence.enabled=false", "--set-json", "envFrom=[]"],
        [
            "--set",
            "persistence.workingDir.enabled=false",
            "--set",
            "persistence.secretDir.enabled=false",
            "--set",
            "persistence.backupsDir.enabled=false",
        ],
        [
            "--set",
            "persistence.rootBootstrap.enabled=false",
            "--set",
            "skillSync.enabled=false",
        ],
    ],
)
def test_storage_variants_have_writable_runtime_mounts(
    args: list[str],
) -> None:
    pod = resource(render(CHART, *args), "Deployment")["spec"]["template"][
        "spec"
    ]
    volumes = {item["name"] for item in pod["volumes"]}
    app = pod["containers"][0]
    mounts = {item["mountPath"]: item["name"] for item in app["volumeMounts"]}
    for directory in (
        "/app/runtime",
        "/tmp",
        "/app/working",
        "/app/working.secret",
        "/app/working.backups",
    ):
        assert mounts[directory] in volumes
    if "envFrom=[]" in args:
        assert "envFrom" not in app
        assert "initContainers" not in pod
    if "skillSync.enabled=false" in args:
        assert "initContainers" not in pod


def test_pvc_bootstrap_creates_private_custom_layout(tmp_path: Path) -> None:
    documents = render(
        CHART,
        "--set",
        f"persistence.rootBootstrap.mountPath={tmp_path}",
        "--set",
        "persistence.workingDir.subPath=custom/working",
        "--set",
        "persistence.secretDir.subPath=custom/secret",
        "--set",
        "persistence.backupsDir.subPath=custom/backups",
    )
    pod = resource(documents, "Deployment")["spec"]["template"]["spec"]
    bootstrap = pod["initContainers"][0]["command"][2]
    subprocess.run(["sh", "-ec", bootstrap], check=True)
    assert (tmp_path / "custom/secret").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "custom/working").stat().st_mode & 0o777 == 0o750
    assert (tmp_path / "custom/backups").stat().st_mode & 0o777 == 0o750
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    legacy = subprocess.run(
        ["sh", "-ec", bootstrap],
        capture_output=True,
        text=True,
    )
    assert legacy.returncode != 0
    assert "migration is required" in legacy.stderr


def test_image_excludes_credentials_and_drops_root_after_install() -> None:
    dockerfile = (ROOT / "deploy-all/qwenpaw/Dockerfile").read_text()
    copies = re.findall(r"^COPY .*(?:\n\s+.*)?", dockerfile, re.MULTILINE)
    assert all("qwenpaw/data" not in line for line in copies)
    assert ".working.secret.backup" not in dockerfile
    assert dockerfile.rindex("USER 10001:10001") > dockerfile.rindex("RUN ")
    assert "ENV QWENPAW_SSO_TOKEN_REQUIRED=true" in dockerfile
    assert 'ENV QWENPAW_ADMIN_INOE_USER_IDS="1"' in dockerfile
    assert "QWENPAW_AUTH_ENABLED" not in dockerfile
    assert "--legacy-peer-deps" not in dockerfile
    assert "chmod 777" not in dockerfile
    ignore = (ROOT / ".dockerignore").read_text().splitlines()
    assert "deploy-all/qwenpaw/data" in ignore
    assert "**/.master_key" in ignore
    assert not any(
        line.startswith("!deploy-all/qwenpaw/data") for line in ignore
    )
    entrypoint = (ROOT / "deploy-all/qwenpaw/entrypoint.sh").read_text()
    assert "SECRET_BACKUP" not in entrypoint
    supervisor = (
        ROOT / "deploy-all/qwenpaw/config/supervisord.conf.template"
    ).read_text()
    assert "user=root" not in supervisor
    assert "/var/log/" not in supervisor
    assert "--system" not in supervisor
    subprocess.run(
        ["sh", "-n", str(ROOT / "deploy-all/qwenpaw/entrypoint.sh")],
        check=True,
    )


def test_managed_intranet_mcp_uses_single_port_and_exact_path() -> None:
    opts = (
        "--set-string", "global.zhiguanMcpIntranet.host=192.168.160.211",
        "--set-string", "global.zhiguanMcpIntranet.nodePort=31081",
    )
    docs = render(BUNDLE, *opts)
    by_name = {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}
    assert by_name["Service", "higress-gateway"]["spec"]["type"] == "ClusterIP"
    name = "zhiguan-mcp-intranet"
    service = by_name["Service", name]["spec"]
    assert service["externalTrafficPolicy"] == "Local"
    assert service["type"] == "NodePort"
    assert service["ports"][0]["nodePort"] == 31081
    proxy = by_name["DaemonSet", name]["spec"]["template"]["spec"]
    assert proxy["containers"][0]["image"] == "digital-workforce-portal:0.1.0"
    cfg = by_name["ConfigMap", name]["data"]["nginx.conf"]
    assert "location = /mcp-servers/zhiguan" in cfg
    assert "location / { return 404; }" in cfg
    assert "proxy_set_header X-API-Key $http_x_api_key;" in cfg
    assert "proxy_buffering off;" in cfg
    assert "deny all;" in cfg
    qwen = resource(docs, "Deployment")
    env = qwen["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {item["value"] for item in env if item["name"] == "QWENPAW_MCP_PUBLIC_BASE_URL"} == {
        "http://192.168.160.211:31081",
    }
    assert all(doc["metadata"]["name"] != name for doc in render(BUNDLE))
    https = render(BUNDLE, "--set-string", "qwenpaw.zhiguanMcp.publicBaseUrl=https://mcp.example.test")
    assert all(doc["metadata"]["name"] != name for doc in https)


@pytest.mark.parametrize(
    "override,error",
    [
        ("global.zhiguanMcpIntranet.host=8.8.8.8", "RFC1918"),
        ("global.zhiguanMcpIntranet.host=192.168.1.299", "RFC1918"),
        ("global.zhiguanMcpIntranet.nodePort=31080", "requires host"),
        ("global.zhiguanMcpIntranet.host=10.1.2.3,global.zhiguanMcpIntranet.nodePort=80", "30000"),
        ("qwenpaw.zhiguanMcp.publicBaseUrl=http://192.168.1.1:31080", "must use HTTPS"),
    ],
)
def test_invalid_intranet_mcp_configuration_is_rejected(override: str, error: str) -> None:
    with pytest.raises(AssertionError, match=error):
        render(BUNDLE, "--set-string", override)

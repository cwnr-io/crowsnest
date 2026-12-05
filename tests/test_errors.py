"""Connection failure classification against real sockets and fake kubeconfigs."""

import socket

import pytest
import yaml

from crowsnest.collect import collect_cluster
from crowsnest.model import ClusterStatus, ClusterTarget


def kubeconfig(tmp_path, server: str, name: str = "kc.yaml"):
    path = tmp_path / name
    path.write_text(
        yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "clusters": [
                    {"name": "c", "cluster": {"server": server, "insecure-skip-tls-verify": True}}
                ],
                "users": [{"name": "u", "user": {"token": "t"}}],
                "contexts": [{"name": "ctx", "context": {"cluster": "c", "user": "u"}}],
                "current-context": "ctx",
            }
        )
    )
    return path


def scan(path, timeout=2.0, **kw):
    target = ClusterTarget(name="t", kubeconfig=path, timeout=timeout, **kw)
    return collect_cluster(target, [], lambda _: None)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_missing_kubeconfig_is_config_error(tmp_path):
    result = scan(tmp_path / "nope.yaml")
    assert result.status is ClusterStatus.CONFIG_ERROR


def test_unknown_context_is_config_error(tmp_path):
    result = scan(kubeconfig(tmp_path, "https://127.0.0.1:1"), context="missing")
    assert result.status is ClusterStatus.CONFIG_ERROR


@pytest.mark.network
def test_closed_port_is_unreachable(tmp_path):
    result = scan(kubeconfig(tmp_path, f"https://127.0.0.1:{free_port()}"))
    assert result.status is ClusterStatus.UNREACHABLE, result.error


@pytest.mark.network
def test_silent_server_is_timeout(tmp_path):
    # Accepts TCP but never speaks TLS: the handshake/read times out.
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        result = scan(kubeconfig(tmp_path, f"https://127.0.0.1:{port}"), timeout=0.5)
    assert result.status is ClusterStatus.TIMEOUT, result.error

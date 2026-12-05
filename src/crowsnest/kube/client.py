"""A minimal Kubernetes client: authenticated GETs returning parsed JSON.

Each target gets its own `Configuration` and `ApiClient`. The library's global
default configuration is never touched, which is what makes parallel scans safe.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from crowsnest.model import ClusterTarget


class KubeClient:
    def __init__(self, target: ClusterTarget) -> None:
        self.target = target
        cfg = client.Configuration()
        if target.in_cluster:
            config.load_incluster_config(client_configuration=cfg)
        else:
            if target.kubeconfig and not target.kubeconfig.is_file():
                raise FileNotFoundError(f"kubeconfig not found: {target.kubeconfig}")
            config.load_kube_config(
                config_file=str(target.kubeconfig) if target.kubeconfig else None,
                context=target.context,
                client_configuration=cfg,
                persist_config=False,
            )
        cfg.retries = 0  # fail fast; one scan is a one-shot snapshot, not a retry loop
        self._api = client.ApiClient(cfg)

    @property
    def server(self) -> str:
        return urlparse(self._api.configuration.host).netloc or self._api.configuration.host

    def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """GET `path` and return the decoded JSON body. Raises ApiException on non-2xx."""
        connect = self.target.timeout
        read = timeout if timeout is not None else self.target.request_timeout
        method, url, headers, _, _ = self._api.param_serialize(
            "GET",
            path,
            query_params=[(k, v) for k, v in (params or {}).items() if v is not None],
            header_params={"Accept": "application/json"},
            auth_settings=["BearerToken"],
        )
        response = self._api.call_api(
            method, url, header_params=headers, _request_timeout=(connect, read)
        )
        body = response.read()
        if not 200 <= response.status < 300:
            raise ApiException.from_response(
                http_resp=response, body=body.decode(errors="replace"), data=None
            )
        return json.loads(body)

    def version(self) -> dict[str, Any]:
        return self.get("/version", timeout=self.target.timeout)

    def close(self) -> None:
        self._api.close()

    def __enter__(self) -> KubeClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

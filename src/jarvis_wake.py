"""On-demand wake for sleepy-warm JARVIS (Watchtower k3s).

When Odysseus points at in-cluster JARVIS and the Service has no endpoints
(replicas 0), interactive chat would otherwise fail with connection refused /
dead-host cooldown. This module scales the JARVIS Deployment to 1 (no GPU
lease — idle-sleep still reclaims after idle), waits for OpenAI-compatible
health, and clears Odysseus's dead-host cooldown.

Opt-in via JARVIS_WAKE_ENABLED=1 plus a ServiceAccount that can patch
deployments/scale in the JARVIS namespace (see homelab-k3s manifests).
"""

from __future__ import annotations

import logging
import os
import ssl
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import httpx

from src.model_context import is_local_endpoint

logger = logging.getLogger(__name__)

_SA_TOKEN = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
_SA_CA = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
_SA_NS = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")


def wake_enabled() -> bool:
    return str(os.getenv("JARVIS_WAKE_ENABLED", "")).lower() in {
        "1", "true", "yes", "on",
    }


def wake_namespace() -> str:
    return (os.getenv("JARVIS_WAKE_NAMESPACE") or "jarvis").strip() or "jarvis"


def wake_deployment() -> str:
    return (os.getenv("JARVIS_WAKE_DEPLOYMENT") or "jarvis").strip() or "jarvis"


def wake_timeout_s() -> float:
    try:
        return max(5.0, float(os.getenv("JARVIS_WAKE_TIMEOUT", "180")))
    except ValueError:
        return 180.0


def is_wakeable_llm_url(url: str) -> bool:
    """Only auto-wake for local / in-cluster JARVIS-style hosts."""
    if not url or not is_local_endpoint(url):
        return False
    host = (urlsplit(url if "://" in url else f"http://{url}").hostname or "").lower()
    match = (os.getenv("JARVIS_WAKE_HOST_SUBSTR") or "jarvis").strip().lower()
    return bool(match) and match in host


def _models_probe_url(endpoint_url: str) -> str:
    raw = (endpoint_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    parts = urlsplit(raw)
    base = f"{parts.scheme}://{parts.netloc}"
    path = (parts.path or "").rstrip("/")
    if path.endswith("/v1/chat/completions"):
        path = path[: -len("/v1/chat/completions")]
    elif path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")]
    if path.endswith("/v1"):
        return f"{base}{path}/models"
    if path:
        return f"{base}{path}/v1/models"
    return f"{base}/v1/models"


async def probe_llm_reachable(endpoint_url: str, *, timeout: float = 2.0) -> bool:
    models_url = _models_probe_url(endpoint_url)
    if not models_url:
        return False
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(models_url)
            return r.status_code < 500
    except Exception:
        return False


def _k8s_api_base() -> str:
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "").strip()
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443").strip() or "443"
    if not host:
        raise RuntimeError("not running in-cluster (no KUBERNETES_SERVICE_HOST)")
    return f"https://{host}:{port}"


def _k8s_headers() -> Dict[str, str]:
    token = _SA_TOKEN.read_text().strip()
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/strategic-merge-patch+json",
    }


def _k8s_ssl() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if _SA_CA.exists():
        ctx.load_verify_locations(cafile=str(_SA_CA))
    return ctx


async def _scale_deployment(replicas: int) -> None:
    ns = wake_namespace()
    name = wake_deployment()
    url = (
        f"{_k8s_api_base()}/apis/apps/v1/namespaces/{ns}"
        f"/deployments/{name}/scale"
    )
    body = {"spec": {"replicas": int(replicas)}}
    async with httpx.AsyncClient(timeout=15.0, verify=_k8s_ssl()) as client:
        r = await client.patch(url, headers=_k8s_headers(), json=body)
        if r.status_code >= 300:
            raise RuntimeError(
                f"scale {ns}/{name} to {replicas} failed: "
                f"HTTP {r.status_code} {r.text[:300]}"
            )


async def ensure_llm_awake(
    endpoint_url: str,
    *,
    on_status: Optional[Any] = None,
) -> Dict[str, Any]:
    """Ensure a wakeable local LLM is reachable; scale JARVIS up if needed.

    Returns ``{"woke": bool, "waited_s": float, "skipped": str|None}``.
    Does not acquire a GPU lease — chat traffic warms idle-sleep metrics.
    """
    result: Dict[str, Any] = {"woke": False, "waited_s": 0.0, "skipped": None}
    if not wake_enabled():
        result["skipped"] = "disabled"
        return result
    if not is_wakeable_llm_url(endpoint_url):
        result["skipped"] = "not_wakeable_url"
        return result

    # Always clear a stale cooldown before probing so a previous cold miss
    # does not short-circuit recovery after we bring the Service back.
    try:
        from src.llm_core import _clear_host_dead
        _clear_host_dead(endpoint_url)
    except Exception:
        pass

    if await probe_llm_reachable(endpoint_url):
        result["skipped"] = "already_up"
        return result

    async def _status(msg: str) -> None:
        if on_status is None:
            return
        maybe = on_status(msg)
        if hasattr(maybe, "__await__"):
            await maybe

    await _status("Waking model…")
    t0 = time.time()
    logger.info(
        "JARVIS wake: scaling %s/%s to 1 for %s",
        wake_namespace(), wake_deployment(), endpoint_url,
    )
    try:
        await _scale_deployment(1)
    except Exception as e:
        logger.warning("JARVIS wake scale failed: %s", e)
        result["skipped"] = f"scale_failed:{e}"
        result["waited_s"] = round(time.time() - t0, 3)
        return result

    deadline = t0 + wake_timeout_s()
    while time.time() < deadline:
        if await probe_llm_reachable(endpoint_url, timeout=3.0):
            waited = time.time() - t0
            try:
                from src.llm_core import _clear_host_dead
                _clear_host_dead(endpoint_url)
            except Exception:
                pass
            await _status("Model ready")
            logger.info("JARVIS wake: reachable after %.1fs", waited)
            result["woke"] = True
            result["waited_s"] = round(waited, 3)
            return result
        await _status("Waking model…")
        # Brief pause between probes
        import asyncio
        await asyncio.sleep(2.0)

    waited = time.time() - t0
    result["waited_s"] = round(waited, 3)
    result["skipped"] = "timeout"
    logger.warning("JARVIS wake: timed out after %.1fs waiting for %s", waited, endpoint_url)
    return result

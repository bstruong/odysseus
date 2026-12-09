"""On-demand wake for sleepy-warm JARVIS (Watchtower k3s).

When Odysseus points at in-cluster JARVIS and the Service has no endpoints
(replicas 0), interactive chat would otherwise fail with connection refused /
dead-host cooldown. This module scales the JARVIS Deployment to 1 (no GPU
lease — idle-sleep still reclaims after idle), waits for OpenAI-compatible
health, and clears Odysseus's dead-host cooldown.

It GETs ``lease/jarvis-gpu`` before using JARVIS (whether already up or
needing a scale-up). If any campaign/eval holds an unexpired lease
(``alpha-campaign``, ``friday-campaign``, etc.), chat is refused with a
clear user message — interactive traffic must not share the GPU.

Opt-in via JARVIS_WAKE_ENABLED=1 plus a ServiceAccount that can get the
named Lease and patch deployments/scale in the JARVIS namespace
(see homelab-k3s manifests).
"""

from __future__ import annotations

import logging
import os
import ssl
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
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


def wake_lease_name() -> str:
    return (os.getenv("JARVIS_WAKE_LEASE") or "jarvis-gpu").strip() or "jarvis-gpu"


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


def _k8s_headers(*, patch: bool = False) -> Dict[str, str]:
    token = _SA_TOKEN.read_text().strip()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if patch:
        headers["Content-Type"] = "application/strategic-merge-patch+json"
    return headers


def _k8s_ssl() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if _SA_CA.exists():
        ctx.load_verify_locations(cafile=str(_SA_CA))
    return ctx


def _parse_k8s_microtime(raw: Optional[str]) -> Optional[float]:
    """Parse a Kubernetes MicroTime / RFC3339 string to epoch seconds."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _lease_expired(renew_epoch: Optional[float], duration_s: int) -> bool:
    if renew_epoch is None or renew_epoch <= 0:
        return True
    return time.time() > (renew_epoch + max(0, int(duration_s)))


def lease_holder_message(holder: str) -> str:
    return f"GPU is leased by {holder}"


async def _active_lease_holder() -> Tuple[Optional[str], Optional[str]]:
    """Return ``(holder, None)`` when an unexpired lease is held.

    Soft-fails to ``(None, reason)`` on missing RBAC / API errors so a
    missing lease-get Role during rollout does not permanently block wake.
    """
    ns = wake_namespace()
    name = wake_lease_name()
    url = (
        f"{_k8s_api_base()}/apis/coordination.k8s.io/v1/namespaces/{ns}"
        f"/leases/{name}"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0, verify=_k8s_ssl()) as client:
            r = await client.get(url, headers=_k8s_headers())
    except Exception as e:
        logger.warning("JARVIS wake: lease get failed: %s", e)
        return None, f"lease_get_failed:{e}"

    if r.status_code == 404:
        return None, None
    if r.status_code >= 300:
        logger.warning(
            "JARVIS wake: lease get HTTP %s %s",
            r.status_code, r.text[:200],
        )
        return None, f"lease_get_http:{r.status_code}"

    try:
        data = r.json()
    except Exception as e:
        logger.warning("JARVIS wake: lease JSON parse failed: %s", e)
        return None, f"lease_get_failed:{e}"

    spec = data.get("spec") or {}
    holder = (spec.get("holderIdentity") or "").strip()
    if not holder:
        return None, None

    try:
        duration = int(spec.get("leaseDurationSeconds") or 60)
    except (TypeError, ValueError):
        duration = 60
    renew_epoch = _parse_k8s_microtime(spec.get("renewTime"))
    if _lease_expired(renew_epoch, duration):
        return None, None
    return holder, None


async def _scale_deployment(replicas: int) -> None:
    ns = wake_namespace()
    name = wake_deployment()
    url = (
        f"{_k8s_api_base()}/apis/apps/v1/namespaces/{ns}"
        f"/deployments/{name}/scale"
    )
    body = {"spec": {"replicas": int(replicas)}}
    async with httpx.AsyncClient(timeout=15.0, verify=_k8s_ssl()) as client:
        r = await client.patch(url, headers=_k8s_headers(patch=True), json=body)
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

    Returns ``{"woke": bool, "waited_s": float, "skipped": str|None,
    "message": str|None, "holder": str|None}``.
    Does not acquire a GPU lease — when the lease is free, chat traffic
    warms idle-sleep metrics. Any unexpired holder blocks chat entirely.
    """
    result: Dict[str, Any] = {
        "woke": False,
        "waited_s": 0.0,
        "skipped": None,
        "message": None,
        "holder": None,
    }
    if not wake_enabled():
        result["skipped"] = "disabled"
        return result
    if not is_wakeable_llm_url(endpoint_url):
        result["skipped"] = "not_wakeable_url"
        return result

    async def _status(msg: str) -> None:
        if on_status is None:
            return
        maybe = on_status(msg)
        if hasattr(maybe, "__await__"):
            await maybe

    # Exclusive GPU: refuse chat while any campaign/eval holds the lease,
    # even when JARVIS is already awake (do not share inference).
    holder, lease_err = await _active_lease_holder()
    if holder:
        msg = lease_holder_message(holder)
        logger.info("JARVIS wake: refused — %s", msg)
        result["skipped"] = "lease_held"
        result["holder"] = holder
        result["message"] = msg
        await _status(msg)
        return result
    if lease_err:
        # Soft-fail: proceed if lease cannot be read (RBAC rollout gap).
        logger.warning("JARVIS wake: proceeding without lease check (%s)", lease_err)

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
        result["message"] = f"Failed to wake model: {e}"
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
    result["message"] = f"Timed out waking model after {round(waited):.0f}s"
    logger.warning("JARVIS wake: timed out after %.1fs waiting for %s", waited, endpoint_url)
    return result

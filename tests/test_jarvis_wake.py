"""On-demand JARVIS wake helpers."""

import asyncio

import pytest

from src import jarvis_wake as jw


def test_is_wakeable_only_for_local_jarvis_hosts(monkeypatch):
    monkeypatch.setenv("JARVIS_WAKE_HOST_SUBSTR", "jarvis")
    assert jw.is_wakeable_llm_url("http://jarvis.jarvis.svc.cluster.local:8080/v1")
    assert not jw.is_wakeable_llm_url("http://127.0.0.1:8080/v1")
    assert not jw.is_wakeable_llm_url("https://api.openai.com/v1")


def test_models_probe_url_shapes():
    assert jw._models_probe_url("http://jarvis.jarvis.svc.cluster.local:8080").endswith("/v1/models")
    assert jw._models_probe_url("http://jarvis.jarvis.svc.cluster.local:8080/v1").endswith("/v1/models")
    assert jw._models_probe_url(
        "http://jarvis.jarvis.svc.cluster.local:8080/v1/chat/completions"
    ).endswith("/v1/models")


@pytest.mark.asyncio
async def test_ensure_llm_awake_skips_when_disabled(monkeypatch):
    monkeypatch.delenv("JARVIS_WAKE_ENABLED", raising=False)
    out = await jw.ensure_llm_awake("http://jarvis.jarvis.svc.cluster.local:8080/v1")
    assert out["woke"] is False
    assert out["skipped"] == "disabled"


@pytest.mark.asyncio
async def test_ensure_llm_awake_already_up(monkeypatch):
    monkeypatch.setenv("JARVIS_WAKE_ENABLED", "1")
    monkeypatch.setenv("JARVIS_WAKE_HOST_SUBSTR", "jarvis")

    async def ok(url, timeout=2.0):
        return True

    monkeypatch.setattr(jw, "probe_llm_reachable", ok)
    scaled = {"n": 0}

    async def boom(replicas):
        scaled["n"] += 1

    monkeypatch.setattr(jw, "_scale_deployment", boom)
    out = await jw.ensure_llm_awake("http://jarvis.jarvis.svc.cluster.local:8080/v1")
    assert out["woke"] is False
    assert out["skipped"] == "already_up"
    assert scaled["n"] == 0


@pytest.mark.asyncio
async def test_ensure_llm_awake_scales_then_probes(monkeypatch):
    monkeypatch.setenv("JARVIS_WAKE_ENABLED", "1")
    monkeypatch.setenv("JARVIS_WAKE_HOST_SUBSTR", "jarvis")
    monkeypatch.setenv("JARVIS_WAKE_TIMEOUT", "5")
    probes = {"n": 0}

    async def probe(url, timeout=2.0):
        probes["n"] += 1
        return probes["n"] >= 2  # first miss, then hit

    scaled = {"n": 0}

    async def scale(replicas):
        scaled["n"] += 1
        assert replicas == 1

    statuses = []

    async def on_status(msg):
        statuses.append(msg)

    monkeypatch.setattr(jw, "probe_llm_reachable", probe)
    monkeypatch.setattr(jw, "_scale_deployment", scale)
    monkeypatch.setattr(jw.asyncio if hasattr(jw, "asyncio") else __import__("asyncio"), "sleep", lambda *_a, **_k: asyncio.sleep(0))
    # Patch sleep used inside ensure via local import — replace module sleep
    import asyncio as aio
    monkeypatch.setattr(aio, "sleep", lambda *_a, **_k: aio.sleep(0))

    out = await jw.ensure_llm_awake(
        "http://jarvis.jarvis.svc.cluster.local:8080/v1",
        on_status=on_status,
    )
    assert scaled["n"] == 1
    assert out["woke"] is True
    assert any("Waking" in s for s in statuses)


def test_chat_routes_wake_before_build_context():
    from pathlib import Path
    src = Path("routes/chat_routes.py").read_text(encoding="utf-8")
    assert src.index("ensure_llm_awake") < src.index("_chat_ctx_coro = build_chat_context(")
    assert '"type": "waking_model"' in src or "'type': 'waking_model'" in src


def test_release_preparing_also_drops_waking_phase():
    from routes import chat_routes
    sid = "sess-wake-release"
    chat_routes._active_streams.pop(sid, None)
    try:
        chat_routes._claim_preparing_stream(sid, query="q", mode="chat", phase="waking")
        chat_routes._release_preparing_stream(sid)
        assert sid not in chat_routes._active_streams
    finally:
        chat_routes._active_streams.pop(sid, None)

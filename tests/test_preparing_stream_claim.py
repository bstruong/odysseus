"""Prep-time stream claim keeps the stale-local watchdog from aborting.

The browser registers a local stream at send time. /stream_status must report
streaming while chat_stream is still blocked in build_chat_context (web search /
compaction), or the 15s stale-local watchdog unlocks the composer and aborts
before SSE headers arrive.
"""
from pathlib import Path

from routes import chat_routes


def test_claim_preparing_stream_reports_streaming():
    sid = "sess-prep-claim"
    chat_routes._active_streams.pop(sid, None)
    try:
        chat_routes._claim_preparing_stream(
            sid, query="parts list", mode="agent", is_research=False
        )
        rec = chat_routes._active_streams[sid]
        assert rec["status"] == "streaming"
        assert rec["phase"] == "preparing"
        assert rec["mode"] == "agent"
        assert rec["query"] == "parts list"
    finally:
        chat_routes._active_streams.pop(sid, None)


def test_release_preparing_stream_only_drops_preparing_phase():
    sid = "sess-prep-release"
    chat_routes._active_streams.pop(sid, None)
    try:
        chat_routes._claim_preparing_stream(
            sid, query="q", mode="chat", is_research=False
        )
        chat_routes._release_preparing_stream(sid)
        assert sid not in chat_routes._active_streams

        chat_routes._active_streams[sid] = {
            "status": "streaming",
            "phase": "running",
            "query": "q",
            "mode": "agent",
            "is_research": False,
            "partial": "",
        }
        chat_routes._release_preparing_stream(sid)
        assert chat_routes._active_streams[sid]["phase"] == "running"
    finally:
        chat_routes._active_streams.pop(sid, None)


def test_chat_stream_claims_before_build_chat_context():
    src = Path("routes/chat_routes.py").read_text(encoding="utf-8")
    claim_at = src.index("_claim_preparing_stream(")
    build_at = src.index("ctx = await build_chat_context(")
    assert claim_at < build_at
    assert "_release_preparing_stream(session)" in src
    assert '"phase": "running"' in src

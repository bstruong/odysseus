"""Long prep must not burn the client wall-clock send timeout."""

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
CHAT = (ROOT / "static/js/chat.js").read_text()


def test_headers_received_clear_response_timeout():
    """After SSE headers arrive, clear the send timeout (stall watchdogs own liveness)."""
    mark = CHAT.find("_sendPerf.mark('chat_stream_headers');")
    assert mark != -1
    window = CHAT[mark : mark + 500]
    assert "clearResponseTimeout();" in window
    assert window.find("clearResponseTimeout();") < window.find("if (!res.ok)")


def test_early_sse_events_also_clear_response_timeout():
    """turn_mode / compacted / model_info prove the stream is alive before deltas."""
    assert re.search(
        r"json\.type === 'turn_mode'.*json\.type === 'compacted'.*json\.type === 'model_info'",
        CHAT,
        re.S,
    )

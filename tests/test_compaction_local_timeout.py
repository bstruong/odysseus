"""Local JARVIS compaction needs a longer read budget than hosted APIs."""

from src.context_compactor import (
    _COMPACT_TIMEOUT_LOCAL_S,
    _COMPACT_TIMEOUT_REMOTE_S,
    _compaction_timeout_s,
)


def test_compaction_timeout_is_longer_for_cluster_local_jarvis():
    assert _compaction_timeout_s("http://jarvis.jarvis.svc.cluster.local:8080/v1") == _COMPACT_TIMEOUT_LOCAL_S
    assert _compaction_timeout_s("http://127.0.0.1:8080/v1") == _COMPACT_TIMEOUT_LOCAL_S
    assert _COMPACT_TIMEOUT_LOCAL_S > _COMPACT_TIMEOUT_REMOTE_S


def test_compaction_timeout_stays_short_for_hosted_apis():
    assert _compaction_timeout_s("https://api.openai.com/v1") == _COMPACT_TIMEOUT_REMOTE_S

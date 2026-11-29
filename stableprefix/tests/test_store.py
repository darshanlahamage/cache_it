import json

import pytest

from stableprefix import RebuildDriftError, SessionStore, canonical_json
from stableprefix.backends import FileBackend, MemoryBackend
from stableprefix.store import ConflictError, StoredBlock

MSGS = [{"role": "user", "content": "find rate limits"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "search", "input": {"q": "rate", "n": 1.0}}]}]


def test_roundtrip_and_rebuild_identical_bytes(tmp_path):
    hot = MemoryBackend()
    store = SessionStore(durable=FileBackend(tmp_path), hot=hot)
    store.append("s1", MSGS)
    before = [canonical_json(m) for m in store.load("s1")]
    hot.evict("s1")                                   # Redis miss / pod switch
    after = [canonical_json(m) for m in store.load("s1")]
    assert before == after
    assert store.last_load.source == "durable" and store.last_load.verified
    store.load("s1")
    assert store.last_load.source == "hot"            # re-warmed


def test_drift_detected(tmp_path):
    durable = FileBackend(tmp_path)
    store = SessionStore(durable=durable)
    store.append("s1", MSGS)
    path = tmp_path / "s1.jsonl"
    lines = path.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["data"] = rec["data"].replace('"n":1.0', '"n":1')   # a "harmless" reformat
    path.write_text(lines[0] + "\n" + json.dumps(rec) + "\n")
    with pytest.raises(RebuildDriftError):
        store.load("s1")
    lenient = SessionStore(durable=durable, on_drift="log_and_rerender")
    assert len(lenient.load("s1")) == 2 and not lenient.last_load.verified


def test_idempotent_append_and_conflict():
    be = MemoryBackend()
    b0 = StoredBlock(0, b'{"a":1}', "h0")
    be.append("s", [b0])
    be.append("s", [b0])                               # retry: no-op
    assert len(be.read_all("s")) == 1
    with pytest.raises(ConflictError):
        be.append("s", [StoredBlock(0, b'{"a":2}', "h1")])
    with pytest.raises(ConflictError):
        be.append("s", [StoredBlock(5, b'{}', "h5")])


def test_rewrite_and_delete(tmp_path):
    store = SessionStore(durable=FileBackend(tmp_path), hot=MemoryBackend())
    store.append("s", MSGS)
    store.rewrite("s", [{"role": "user", "content": "summary"}], renderer_version="2")
    assert store.load("s") == [{"role": "user", "content": "summary"}]
    store.delete("s")
    assert store.load("s") == []

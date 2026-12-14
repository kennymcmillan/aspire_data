"""aspire_data.sharepoint: cTag change detection, one download per change, last-good on failure."""
from __future__ import annotations

import threading
import time

import pytest

from aspire_data import sharepoint as sp


class FakeGraph:
    def __init__(self):
        self.meta = {"id": "I1", "cTag": "c1", "eTag": "e1", "lastModifiedDateTime": "2026-12-14T08:00:00Z"}
        self.blob = b"v1"
        self.calls = {"meta": 0, "content": 0}
        self.down = False

    def get(self, path, raw=False):
        if self.down:
            raise sp.SharePointError(503, "down")
        if path.endswith("/content"):
            self.calls["content"] += 1
            time.sleep(0.05)                          # widen the race window
            return self.blob
        self.calls["meta"] += 1
        return dict(self.meta)


@pytest.fixture()
def g(tmp_path, monkeypatch):
    fake = FakeGraph()
    monkeypatch.setattr(sp, "_get", fake.get)
    monkeypatch.setattr(sp, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(sp, "_ensure_poller", lambda: None)
    sp._entries.clear()
    return fake


def test_unchanged_ctag_does_not_download(g):
    assert sp.read_bytes("D", "a.csv") == b"v1"
    sp.refresh("D", "a.csv")
    sp.refresh("D", "a.csv")
    assert g.calls["content"] == 1 and g.calls["meta"] == 3


def test_ctag_change_downloads_etag_only_change_does_not(g):
    sp.read_bytes("D", "a.csv")
    g.meta["eTag"] = "e2"                             # metadata-only change (rename, property)
    sp.refresh("D", "a.csv")
    assert g.calls["content"] == 1
    g.meta["cTag"], g.blob = "c2", b"v2"
    sp.refresh("D", "a.csv")
    assert sp.read_bytes("D", "a.csv") == b"v2" and g.calls["content"] == 2


def test_etag_fallback_when_no_ctag(g):
    del g.meta["cTag"]
    sp.read_bytes("D", "a.csv")
    g.meta["eTag"], g.blob = "e2", b"v2"
    sp.refresh("D", "a.csv")
    assert sp.read_bytes("D", "a.csv") == b"v2"


def test_failure_keeps_last_good_copy(g):
    sp.read_bytes("D", "a.csv")
    g.down = True
    st = sp.refresh("D", "a.csv")
    assert sp.read_bytes("D", "a.csv") == b"v1" and "503" in st["error"]
    g.down = False
    assert sp.refresh("D", "a.csv")["error"] == ""


def test_no_copy_and_down_raises(g):
    g.down = True
    with pytest.raises(sp.SharePointError):
        sp.read_bytes("D", "a.csv")


def test_concurrent_cold_readers_download_once(g):
    out = []
    ts = [threading.Thread(target=lambda: out.append(sp.read_bytes("D", "a.csv"))) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == [b"v1"] * 8 and g.calls["content"] == 1


def test_new_process_serves_disk_copy_without_download(g, monkeypatch):
    sp.read_bytes("D", "a.csv")
    sp._entries.clear()                               # a second worker / app on the same cache dir
    g.down = True                                     # SharePoint unreachable for it
    assert sp.read_bytes("D", "a.csv") == b"v1"
    assert g.calls["content"] == 1


def test_parse_runs_once_per_version(g):
    n = []
    parse = lambda b: n.append(1) or b.decode()       # noqa: E731
    assert sp.read("D", "a.csv", parse) == "v1"
    assert sp.read("D", "a.csv", parse) == "v1"
    assert len(n) == 1
    g.meta["cTag"], g.blob = "c2", b"v2"
    sp.refresh("D", "a.csv")
    assert sp.read("D", "a.csv", parse) == "v2" and len(n) == 2


def test_poller_batch_checks_and_downloads_only_changed(g, monkeypatch):
    sp.read_bytes("D", "a.csv")
    sp.read_bytes("D", "b.csv")
    calls = []

    def batch(paths):
        calls.append(paths)
        return {p: {"status": 200, "body": dict(g.meta, cTag="c2" if "b.csv" in p else "c1")} for p in paths}
    monkeypatch.setattr(sp, "_batch", batch)
    before = g.calls["meta"]
    g.blob = b"v2"
    sp._check_many([(k, e) for k, e in sp._entries.items()])
    assert len(calls) == 1 and len(calls[0]) == 2       # one request for both files
    assert sp.read_bytes("D", "a.csv") == b"v1" and sp.read_bytes("D", "b.csv") == b"v2"
    assert g.calls["meta"] == before and g.calls["content"] == 3


def test_batch_item_error_keeps_copy(g, monkeypatch):
    sp.read_bytes("D", "a.csv")
    monkeypatch.setattr(sp, "_batch", lambda paths: {p: {"status": 404, "body": {"error": {"message": "gone"}}}
                                                    for p in paths})
    sp._check_many(list(sp._entries.items()))
    assert sp.read_bytes("D", "a.csv") == b"v1" and "404" in sp.status("D", "a.csv")["error"]


def test_read_table_parses_once_and_parquet_serves_new_worker(g, monkeypatch):
    import io

    import pandas as pd
    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as w:
        pd.DataFrame({"id": [1, 2], "cmj": [41.5, 38.2]}).to_excel(w, sheet_name="A", index=False)
        pd.DataFrame({"x": ["p", "q"]}).to_excel(w, sheet_name="B", index=False)
    g.blob = buf.getvalue()
    parses = []
    real = sp._parse_tables
    monkeypatch.setattr(sp, "_parse_tables", lambda b, p: parses.append(1) or real(b, p))
    t = sp.read_table("D", "t.xlsx")
    assert list(t) == ["A", "B"] and t["A"]["cmj"].tolist() == [41.5, 38.2]
    sp.read_table("D", "t.xlsx")
    sp._entries.clear()                                   # new worker: Parquet, no Excel parse
    t2 = sp.read_table("D", "t.xlsx")
    assert len(parses) == 1 and t2["B"].equals(t["B"])

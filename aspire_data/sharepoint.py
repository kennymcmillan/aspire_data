"""SharePoint files for apps: shown at once from cache, change-checked in the background.
THE one way an app reads a SharePoint file (Graph, app-only token from the Connect
"Sharepoint Integration"; skill `sharepoint-connect`).

    from aspire_data import sharepoint as sp

    drive = sp.drive_id("/sites/Sports_Science_data")            # cached
    df = sp.read(drive, "Table Tennis/plan.xlsx", parse=pd.read_excel_bytes)
    sp.status(drive, "Table Tennis/plan.xlsx")   # {"fetched_at", "checked_at", "error", ...}

Rules baked in (Kenny's spec, 2026-12-14):
  * Change check = the item's cTag (changes only when CONTENT changes); eTag when no cTag.
    A file is downloaded and parsed only when the tag moved or no valid cached copy exists.
  * read() answers from cache at once (memory, then disk). Only a file never seen
    on this host waits for its first download.
  * One daemon thread per process re-checks every file read in the last IDLE_S seconds,
    every POLL_S seconds. Idle files are not polled (the app is not in use).
  * A failed check or download keeps the last good copy; status() carries the error.
  * Copies live on disk in CACHE_DIR (env ASPIRE_SHAREPOINT_CACHE, default <tmp>/aspire_sharepoint),
    keyed by drive + path + tag, with a lock file per download: workers, sessions and apps that
    share the directory download each change once.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import httpx

__all__ = ["read", "read_bytes", "refresh", "status", "drive_id", "set_token", "SharePointError",
           "POLL_S", "IDLE_S"]

GRAPH = "https://graph.microsoft.com/v1.0"
HOST = os.environ.get("SHAREPOINT_HOST", "aspirezoneqa.sharepoint.com")
POLL_S = 60          # change check interval while a file is in use
IDLE_S = 900         # stop polling a file nobody has read for 15 min
LOCK_STALE_S = 300   # a download lock older than this is a dead worker's: take it
TIMEOUT = 60
CACHE_DIR = Path(os.environ.get("ASPIRE_SHAREPOINT_CACHE") or Path(tempfile.gettempdir()) / "aspire_sharepoint")


class SharePointError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"SharePoint said HTTP {status}: {message}")
        self.status = status


# ---------- Graph ----------

_token_fn: Callable[[], str] | None = None
_client_lock = threading.Lock()


def set_token(fn: Callable[[], str]) -> None:
    """Use another token source (local dev, tests). Default: the Connect OAuth integration."""
    global _token_fn
    _token_fn = fn


def _token() -> str:
    global _token_fn
    if _token_fn is None:
        with _client_lock:
            if _token_fn is None:
                from posit.connect import Client        # ONE long-lived client: a temporary one dies (weakref bug)
                client = Client()
                _token_fn = lambda: client.oauth.get_content_credentials()["access_token"]  # noqa: E731
    return _token_fn()


def _get(path: str, raw: bool = False):
    """GET a Graph path. Patched in tests."""
    r = httpx.get(GRAPH + path, headers={"Authorization": f"Bearer {_token()}"},
                  timeout=TIMEOUT, follow_redirects=True)      # /content answers 302 to the file
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message", "")
        except ValueError:
            msg = r.text[:200]
        raise SharePointError(r.status_code, msg)
    return r.content if raw else r.json()


_drives: dict[tuple[str, str], str] = {}


def drive_id(site_path: str, library: str = "") -> str:
    """Drive id of a site's library (default library when blank). Cached for the process: ids never change."""
    k = (site_path, library)
    if k not in _drives:
        site = _get(f"/sites/{HOST}:{site_path}?$select=id")["id"]
        if library:
            drives = _get(f"/sites/{site}/drives?$select=id,name")["value"]
            hit = [d["id"] for d in drives if d["name"] == library]
            if not hit:
                raise SharePointError(404, f"no library '{library}' in {site_path}")
            _drives[k] = hit[0]
        else:
            _drives[k] = _get(f"/sites/{site}/drive?$select=id")["id"]
    return _drives[k]


def _meta(drive: str, path: str) -> dict:
    return _get(f"/drives/{drive}/root:/{quote(path.strip('/'))}?$select=id,cTag,eTag,size,lastModifiedDateTime")


def _tag(meta: dict) -> str:
    return meta.get("cTag") or meta.get("eTag") or ""


# ---------- cache ----------

class _Entry:
    __slots__ = ("blob", "tag", "modified", "fetched_at", "checked_at", "error", "last_read", "parsed", "lock")

    def __init__(self):
        self.blob: bytes | None = None
        self.tag = self.modified = self.error = ""
        self.fetched_at = self.checked_at = self.last_read = 0.0
        self.parsed: dict[Any, Any] = {}          # parse fn -> parsed value for this blob
        self.lock = threading.Lock()              # single flight per file in this process


_entries: dict[tuple[str, str], _Entry] = {}
_entries_lock = threading.Lock()


def _entry(drive: str, path: str) -> _Entry:
    k = (drive, path.strip("/"))
    with _entries_lock:
        if k not in _entries:
            _entries[k] = _Entry()
        return _entries[k]


def _stem(drive: str, path: str) -> Path:
    return CACHE_DIR / hashlib.sha256(f"{drive}|{path.strip('/')}".encode()).hexdigest()[:32]


def _disk_meta(stem: Path) -> dict:
    try:
        return json.loads(stem.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return {}


def _load_disk(e: _Entry, stem: Path) -> bool:
    m = _disk_meta(stem)
    try:
        blob = stem.with_suffix(".bin").read_bytes() if m else None
    except OSError:
        blob = None
    if blob is None or len(blob) != m.get("size"):
        return False                                  # missing or torn copy
    e.blob, e.tag, e.modified, e.fetched_at = blob, m["tag"], m.get("modified", ""), m["fetched_at"]
    e.parsed = {}
    return True


def _save_disk(stem: Path, blob: bytes, meta: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for suffix, data in ((".bin", blob), (".json", json.dumps(meta).encode())):   # blob first: json = done
        tmp = stem.with_suffix(f"{suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, stem.with_suffix(suffix))


def _lock_file(stem: Path, wait_s: float = TIMEOUT) -> int | None:
    """Cross-process download lock (O_EXCL file). Returns an fd, or None after wait_s."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    lock, end = stem.with_suffix(".lock"), time.time() + wait_s
    while True:
        try:
            return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > LOCK_STALE_S:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            if time.time() > end:
                return None
            time.sleep(0.25)


def _check(drive: str, path: str, e: _Entry) -> None:
    """Compare the live tag with ours; download only on a change. Caller holds e.lock."""
    try:
        meta = _meta(drive, path)
        tag = _tag(meta)
        e.checked_at = time.time()
        if e.blob is not None and tag == e.tag:
            e.error = ""
            return
        stem = _stem(drive, path)
        if _disk_meta(stem).get("tag") == tag and _load_disk(e, stem):   # another worker or app got it
            e.error = ""
            return
        fd = _lock_file(stem)
        try:
            if _disk_meta(stem).get("tag") == tag and _load_disk(e, stem):   # finished while we waited
                e.error = ""
                return
            blob = _get(f"/drives/{drive}/items/{meta['id']}/content", raw=True)
            now = time.time()
            # shortcut: tag is from the metadata read just before; a save between the two reads is
            # picked up by the next poll (the tag will differ again), never lost.
            _save_disk(stem, blob, {"tag": tag, "modified": meta.get("lastModifiedDateTime", ""),
                                    "fetched_at": now, "size": len(blob), "path": path, "drive": drive})
            e.blob, e.tag, e.modified, e.fetched_at, e.parsed = (
                blob, tag, meta.get("lastModifiedDateTime", ""), now, {})
            e.error = ""
        finally:
            if fd is not None:
                os.close(fd)
                _stem(drive, path).with_suffix(".lock").unlink(missing_ok=True)
    except Exception as ex:  # noqa: BLE001 - keep the last good copy; status() reports it
        e.error = f"{type(ex).__name__}: {ex}"


# ---------- poller ----------

_poller: threading.Thread | None = None


def _poll_forever() -> None:
    while True:
        time.sleep(POLL_S)
        now = time.time()
        with _entries_lock:
            live = [(k, e) for k, e in _entries.items() if now - e.last_read < IDLE_S]
        for (drive, path), e in live:
            if e.lock.acquire(blocking=False):        # a reader is already fetching it
                try:
                    _check(drive, path, e)
                finally:
                    e.lock.release()


def _ensure_poller() -> None:
    global _poller
    if _poller is None or not _poller.is_alive():
        with _entries_lock:
            if _poller is None or not _poller.is_alive():
                _poller = threading.Thread(target=_poll_forever, name="aspire-sharepoint-poll", daemon=True)
                _poller.start()


# ---------- public ----------

def read_bytes(drive: str, path: str) -> bytes:
    """The file's bytes: cached copy at once, else the first download. Raises only when no copy exists."""
    e = _entry(drive, path)
    e.last_read = time.time()
    _ensure_poller()
    if e.blob is None:
        with e.lock:
            if e.blob is None:
                if _load_disk(e, _stem(drive, path)):     # shown now; may be old, so check it right away
                    threading.Thread(target=refresh, args=(drive, path), daemon=True).start()
                else:
                    _check(drive, path, e)
    if e.blob is None:
        raise SharePointError(503, f"{path}: no copy yet and SharePoint failed ({e.error})")
    return e.blob


def read(drive: str, path: str, parse: Callable[[bytes], Any] = bytes) -> Any:
    """read_bytes, parsed. Each parse fn runs once per file version, not per call."""
    blob = read_bytes(drive, path)
    e = _entry(drive, path)
    if parse not in e.parsed or e.blob is not blob:
        value = parse(blob)
        if e.blob is blob:
            e.parsed[parse] = value
        return value
    return e.parsed[parse]


def refresh(drive: str, path: str) -> dict:
    """Check now (after this app saved the file, or a Refresh button). Returns status()."""
    e = _entry(drive, path)
    e.last_read = time.time()
    with e.lock:
        _check(drive, path, e)
    return status(drive, path)


def status(drive: str, path: str) -> dict:
    """For a 'data as of' line: fetched_at / checked_at (epoch s), modified (SharePoint time), error."""
    e = _entry(drive, path)
    return {"has_copy": e.blob is not None, "fetched_at": e.fetched_at or None, "checked_at": e.checked_at or None,
            "modified": e.modified, "tag": e.tag, "error": e.error}

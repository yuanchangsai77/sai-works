"""Private task notebook storage. Not registered as a model tool or Runtime API.

The trusted caller binds owner/task identity. Body and source references remain
model-authored data; this store never executes them or creates external evidence.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .notebook_projection import pinned_view, _size

try:
    import fcntl
except ImportError:
    fcntl = None


class NotebookError(ValueError):
    """Internal storage rejection; not a published model/API error code."""


class NotebookConflict(NotebookError):
    pass


class NotebookQuotaExceeded(NotebookError):
    pass


class NotebookCommitUncertain(NotebookError):
    """Replacement occurred but durability could not be confirmed. Reopen/retry."""
    def __init__(self, message, scope):
        super().__init__(message)
        self.scope = scope


class NotebookBusy(NotebookError):
    pass


@dataclass(frozen=True)
class NotebookLimits:
    max_notes: int = 64
    max_note_bytes: int = 32_768
    max_active_bytes: int = 262_144
    max_pinned_chars: int = 8_000
    max_batch_operations: int = 16
    max_batch_bytes: int = 65_536
    max_commits: int = 256
    max_snapshot_bytes: int = 4_194_304
    lock_timeout_seconds: int = 5

    def __post_init__(self):
        if any(type(value) is not int or value < 1 for value in vars(self).values()):
            raise NotebookError("Notebook limits must be positive integers")
        if self.max_pinned_chars < 2:
            raise NotebookError("Pinned budget must fit an empty view")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _identity(value, label):
    if not isinstance(value, str) or not value or len(value) > 160:
        raise NotebookError(f"Invalid {label}")
    return value


def _note_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise NotebookError("Invalid note id")
    return value


def notebook_usage(state):
    return {"notes":len(state["notes"]),"commits":state["revision"],
            "active_bytes":sum(len(note["body"].encode("utf-8")) for note in state["notes"].values()),
            "pinned_chars":_size(pinned_view(state["notes"]))}


class NotebookStore:
    def __init__(self, root: str | Path, limits: NotebookLimits | None = None, *, cancellation=None):
        self.root = Path(root).absolute()
        self.limits = limits or NotebookLimits()
        self.cancellation = cancellation
        if self.root.is_symlink():
            raise NotebookError("Notebook root must not be a symlink")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.stat().st_mode & 0o077:
            raise NotebookError("Notebook root must be private (mode 700)")

    def create(self, *, owner_id: str, task_id: str):
        notebook = self._handle(uuid4().hex, owner_id, task_id)
        with notebook._locked():
            if notebook.path.exists():
                raise NotebookConflict("Notebook identity already exists")
            notebook._write(dict(format=1, scope=notebook.scope, owner=owner_id,
                                 task=task_id, revision=0, notes={}, receipts={}))
        return notebook

    def open(self, scope: str, *, owner_id: str, task_id: str):
        notebook = self._handle(scope, owner_id, task_id)
        notebook.snapshot()  # Validate persisted identity before exposing a handle.
        return notebook

    def bind_task(self, *, owner_id: str, task_id: str):
        """Trusted Runtime binding; no scope/path selector is exposed to models."""
        owner_id, task_id = _identity(owner_id, "owner"), _identity(task_id, "task")
        scope = hashlib.sha256(_json(["runtime-task", owner_id, task_id]).encode()).hexdigest()[:32]
        notebook = self._handle(scope, owner_id, task_id)
        with notebook._locked():
            if not notebook.path.exists() and not notebook.path.is_symlink():
                notebook._write(dict(format=1, scope=scope, owner=owner_id,
                                     task=task_id, revision=0, notes={}, receipts={}))
            notebook._load()
        return notebook

    def _handle(self, scope, owner_id, task_id):
        if not isinstance(scope, str) or not re.fullmatch(r"[a-f0-9]{32}", scope):
            raise NotebookError("Invalid notebook identity")
        return Notebook(self, scope, _identity(owner_id, "owner"), _identity(task_id, "task"))


class Notebook:
    def __init__(self, store, scope, owner_id, task_id):
        self.store, self.scope = store, scope
        self.owner_id, self.task_id = owner_id, task_id
        self.path = store.root / (scope + ".json")

    @contextmanager
    def _locked(self):
        if fcntl is None:
            raise NotebookError("This storage prototype requires POSIX file locking")
        fd = os.open(self.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as handle:
            deadline=time.monotonic()+self.store.limits.lock_timeout_seconds
            while True:
                if self.store.cancellation is not None and self.store.cancellation.is_set():
                    raise KeyboardInterrupt
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic()>=deadline:
                        raise NotebookBusy("Private notebook lock acquisition timed out; no commit dispatched")
                    time.sleep(0.01)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _load(self):
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise NotebookError("Notebook snapshot is not a regular file")
            data = handle.read(self.store.limits.max_snapshot_bytes + 1)
        if len(data) > self.store.limits.max_snapshot_bytes:
            raise NotebookQuotaExceeded("Notebook snapshot size exceeded")
        try:
            state = json.loads(data)
            if (not isinstance(state, dict) or type(state.get("format")) is not int or state["format"] != 1
                    or state.get("scope") != self.scope or state.get("owner") != self.owner_id
                    or state.get("task") != self.task_id):
                raise NotebookError("Notebook identity or format mismatch")
            revision = state["revision"]
            if type(revision) is not int or not 0 <= revision <= self.store.limits.max_commits:
                raise NotebookError("Invalid notebook revision")
            if not isinstance(state["notes"], dict) or not isinstance(state["receipts"], dict):
                raise NotebookError("Invalid notebook state")
            if len(state["receipts"]) != revision:
                raise NotebookError("Notebook commit receipts are incomplete")
            seen_revisions = set()
            for identity, receipt in state["receipts"].items():
                _identity(identity, "stored operation identity")
                if (not isinstance(receipt, dict) or receipt.get("operation_id") != identity
                        or type(receipt.get("revision")) is not int
                        or not 1 <= receipt["revision"] <= revision
                        or receipt["revision"] in seen_revisions
                        or not isinstance(receipt.get("request_sha256"), str)
                        or not re.fullmatch(r"[a-f0-9]{64}", receipt["request_sha256"])
                        or not isinstance(receipt.get("results"), list)):
                    raise NotebookError("Invalid notebook commit receipt")
                seen_revisions.add(receipt["revision"])
            self._check_notes(state["notes"])
            if any(not 1 <= note["revision"] <= revision for note in state["notes"].values()):
                raise NotebookError("Invalid note revision")
        except (KeyError, TypeError, UnicodeError, json.JSONDecodeError) as error:
            raise NotebookError("Corrupt notebook snapshot") from error
        return state

    def _write(self, state):
        data = _json(state).encode("utf-8")
        if len(data) > self.store.limits.max_snapshot_bytes:
            raise NotebookQuotaExceeded("Notebook snapshot size exceeded")
        pending = self.path.with_name("." + self.path.name + "." + uuid4().hex + ".tmp")
        replaced = False
        try:
            fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(pending, self.path)
            replaced = True
            directory = os.open(self.store.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as error:
            if replaced:
                raise NotebookCommitUncertain("Notebook replaced; reopen and retry the same operation identity", self.scope) from error
            raise
        finally:
            pending.unlink(missing_ok=True)

    def snapshot(self):
        with self._locked():
            return self._load()

    def index(self, *, offset=0, limit=16):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 32:
            raise NotebookError("Invalid index bounds")
        state = self.snapshot()
        notes = sorted(state["notes"].values(), key=lambda note: note["id"])
        entries = [{key: note[key] for key in ("id", "title", "format", "revision", "pinned", "labels")}
                   for note in notes[offset:offset + limit]]
        following = offset + len(entries)
        return dict(revision=state["revision"], entries=entries, total=len(notes),
                    next_offset=following if following < len(notes) else None,
                    usage=notebook_usage(state),limits=dict(vars(self.store.limits)))

    def read(self, note_id, *, offset=0, max_chars=8000):
        if type(offset) is not int or offset < 0 or type(max_chars) is not int or not 1 <= max_chars <= 32000:
            raise NotebookError("Invalid read bounds")
        state = self.snapshot()
        identity = _note_id(note_id)
        if identity not in state["notes"]:
            raise NotebookError("Note does not exist")
        note = copy.deepcopy(state["notes"][identity])
        note["body"] = note["body"][offset:offset + max_chars]
        return dict(revision=state["revision"], note=note,
                    next_offset=offset + len(note["body"]) if offset + len(note["body"]) < len(state["notes"][note_id]["body"]) else None)

    def search(self, query, *, limit=8):
        if not isinstance(query, str) or not 1 <= len(query) <= 256 or type(limit) is not int or not 1 <= limit <= 16:
            raise NotebookError("Invalid search bounds")
        state = self.snapshot()
        matches = []
        for note in sorted(state["notes"].values(), key=lambda n: n["id"]):
            found = re.search(re.escape(query), note["body"], re.IGNORECASE)
            position = found.start() if found else 0
            if found or re.search(re.escape(query), note["title"], re.IGNORECASE):
                matches.append(dict(id=note["id"], revision=note["revision"],
                                    excerpt=note["body"][max(0, position - 40):max(0, position - 40) + 240]))
        return dict(revision=state["revision"], matches=matches[:limit], truncated=len(matches) > limit)

    def apply(self, operations, *, expected_revision, operation_id):
        if type(expected_revision) is not int or expected_revision < 0:
            raise NotebookError("Invalid expected revision")
        _identity(operation_id, "operation identity")
        if not isinstance(operations, list) or not 1 <= len(operations) <= self.store.limits.max_batch_operations:
            raise NotebookQuotaExceeded("Notebook batch operation limit exceeded")
        # Detach caller-owned objects before validation and hashing.
        try:
            encoded = _json(operations).encode("utf-8")
            operations = json.loads(encoded)
        except (TypeError, ValueError, UnicodeError, RecursionError) as error:
            raise NotebookError("Invalid notebook operations") from error
        if len(encoded) > self.store.limits.max_batch_bytes:
            raise NotebookQuotaExceeded("Notebook batch byte limit exceeded")
        digest = hashlib.sha256(_json([expected_revision, operations]).encode("utf-8")).hexdigest()
        with self._locked():
            state = self._load()
            receipt = state["receipts"].get(operation_id)
            if receipt is not None:
                if receipt["request_sha256"] != digest:
                    raise NotebookConflict("Operation identity was used for a different request")
                return copy.deepcopy(receipt)
            if state["revision"] != expected_revision:
                raise NotebookConflict("Notebook revision changed")
            if state["revision"] >= self.store.limits.max_commits:
                raise NotebookQuotaExceeded("Notebook commit budget exhausted")
            revision = state["revision"] + 1
            results = []
            for operation in operations:
                results.append(self._apply_one(state["notes"], operation, revision))
                self._check_notes(state["notes"])
            receipt = dict(operation_id=operation_id, request_sha256=digest, revision=revision, results=results)
            state["revision"] = revision
            state["receipts"][operation_id] = receipt
            self._write(state)
            return copy.deepcopy(receipt)

    def _apply_one(self, notes, operation, revision):
        if not isinstance(operation, dict):
            raise NotebookError("Invalid notebook operation")
        kind, identity = operation.get("op"), _note_id(operation.get("id"))
        if not isinstance(kind, str):
            raise NotebookError("Invalid notebook operation kind")
        fields = {"op", "id", "body", "title", "format", "labels", "sources"} if kind in {"create", "replace"} else {"op", "id"}
        if set(operation) - fields:
            raise NotebookError("Unexpected notebook operation field")
        if kind == "create":
            if identity in notes:
                raise NotebookConflict("Note already exists")
            notes[identity] = dict(id=identity, title=identity, format="text", body="", labels=[], sources=[], pinned=False)
        elif kind not in {"replace", "delete", "pin", "unpin"}:
            raise NotebookError("Unknown notebook operation")
        if identity not in notes:
            raise NotebookError("Note does not exist")
        if kind in {"create", "replace"}:
            if "body" not in operation:
                raise NotebookError("Notebook body is required")
            notes[identity].update({key: value for key, value in operation.items() if key not in {"op", "id"}})
        elif kind == "delete":
            del notes[identity]
        else:
            notes[identity]["pinned"] = kind == "pin"
        if identity in notes:
            notes[identity]["revision"] = revision
        return dict(op=kind, id=identity)

    def _check_notes(self, notes):
        limits = self.store.limits
        total_bytes = 0
        if len(notes) > limits.max_notes:
            raise NotebookQuotaExceeded("Notebook note count exceeded")
        for identity, note in notes.items():
            _note_id(identity)
            if (not isinstance(note, dict) or note.get("id") != identity
                    or type(note.get("pinned")) is not bool or type(note.get("revision")) is not int):
                raise NotebookError("Invalid stored note")
            for key, maximum in (("body", None), ("title", 160), ("format", 64)):
                if not isinstance(note.get(key), str) or maximum is not None and len(note[key]) > maximum:
                    raise NotebookError("Invalid note text field")
            for key, maximum in (("labels", 64), ("sources", 256)):
                values = note.get(key)
                if not isinstance(values, list) or len(values) > 8 or any(not isinstance(v, str) or len(v) > maximum for v in values):
                    raise NotebookError("Invalid note metadata")
            size = len(note["body"].encode("utf-8"))
            if size > limits.max_note_bytes:
                raise NotebookQuotaExceeded("Notebook note byte limit exceeded")
            total_bytes += size
        if total_bytes > limits.max_active_bytes or _size(pinned_view(notes)) > limits.max_pinned_chars:
            raise NotebookQuotaExceeded("Notebook active or pinned budget exceeded")

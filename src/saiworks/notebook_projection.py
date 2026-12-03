"""Bounded current notebook view; no model calls or history mutation."""
import json
from copy import deepcopy


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))


def pinned_view(notes):
    fields = ("id", "revision", "title", "format", "body", "labels", "sources")
    return [{key: deepcopy(note[key]) for key in fields}
            for note in sorted(notes.values(), key=lambda item: item["id"]) if note["pinned"]]


def project_notebook(snapshot, *, max_pinned_chars=8000, max_index_chars=2000):
    """Project one committed snapshot. Callers must label it model-authored data.

    Pin quota includes its serialized metadata. Ordinary entries may be omitted
    from this view; the paged index/read operations remain available.
    """
    if any(type(n) is not int or n < 2 for n in (max_pinned_chars, max_index_chars)):
        raise ValueError("Invalid notebook projection limits")
    pinned = pinned_view(snapshot["notes"])
    if _size(pinned) > max_pinned_chars:
        raise ValueError("Pinned notebook projection cannot fit; data was not truncated")
    ordinary = [note for note in sorted(snapshot["notes"].values(), key=lambda note: note["id"])
                if not note["pinned"]]
    index = []
    for note in ordinary:
        entry = {key: deepcopy(note[key]) for key in ("id", "revision", "title", "format", "labels")}
        if _size([*index, entry]) > max_index_chars:
            break
        index.append(entry)
    return {"notebook_revision": snapshot["revision"], "pinned": pinned, "index": index,
            "omitted_index_entries": len(ordinary) - len(index),
            "pinned_chars": _size(pinned), "index_chars": _size(index)}

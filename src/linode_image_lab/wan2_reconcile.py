"""Reconcile one WAN2 checkpoint using caller-qualified policy readback."""

from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
import fcntl
from http.client import HTTPException
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .wan2_preview import MAX_DOCUMENT_BYTES, PreviewError, plan_wan2, read_document, utc

Document = dict[str, Any]


class WriteNotSubmitted(Exception):
    """The adapter can prove that no write was sent and no async work began."""


def optional_registry(read_registry: Callable[[], Document | None]) -> Document | None:
    try:
        return read_registry()
    except (OSError, ValueError, RecursionError, HTTPException):
        return None


def _save(path: Path, record: Document) -> None:
    data = json.dumps(record).encode()
    if len(data) > MAX_DOCUMENT_BYTES:
        raise PreviewError("WAN2 journal exceeds its size limit")
    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temporary = Path(staged.name)
        try:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def _advance(path: Path, old: Document, plan: Document, observed: Document) -> Document:
    checkpoint = old | plan["next_ownership_after_verified_enforcement"] | {"baseline": observed}
    _save(path, {"checkpoint": checkpoint, "pending": None})
    return checkpoint


def reconcile_wan2(path: Path, *, read_policy: Callable[[], Document],
                   read_registry: Callable[[], Document | None],
                   apply_policy: Callable[[Document, Document, datetime | None], None],
                   matches_enforced: Callable[[Document, Document], bool],
                   now: Callable[[], datetime],
                   stage_policy: Callable[[Document], Document] | None = None) -> str:
    """Run one serialized tick. The caller supplies guarded provider adapters.

    The private journal must already be initialized on qualified persistent storage.
    read_policy returns the complete enforced policy in the adapter's stable shape.
    apply_policy must guard drift against the exact before policy, check the optional
    deadline immediately before submission, and send at most one write. It may
    raise WriteNotSubmitted only if it can prove nothing was sent. An uncertain
    write is never sent again here. matches_enforced must prove the intended
    complete policy and required provider revision on independent readback.
    read_registry returns None for missing or unavailable source data.
    stage_policy can assign provider-specific evidence (such as a new ACL
    revision) before the write intent is persisted.
    """
    with open(path.with_suffix(path.suffix + ".lock"), "a", opener=lambda p, f: os.open(p, f, 0o600)) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        record = read_document(path)
        if set(record) != {"checkpoint", "pending"}:
            raise PreviewError("invalid WAN2 journal shape")
        checkpoint, pending = record["checkpoint"], record["pending"]
        current = read_policy()
        if pending is not None:
            if not matches_enforced(current, pending["desired_preview"]):
                return "pending_readback"
            checkpoint = _advance(path, checkpoint, pending, current)

        registry = read_registry()
        # Recheck the observation deadline after obtaining both remote inputs.
        plan = plan_wan2(checkpoint, current, registry, now=now())
        if plan["desired_preview"] == current:
            if any(checkpoint[k] != v for k, v in plan["next_ownership_after_verified_enforcement"].items()):
                _advance(path, checkpoint, plan, current)
            return "settled"
        if stage_policy is not None:
            plan["desired_preview"] = stage_policy(plan["desired_preview"])
        _save(path, {"checkpoint": checkpoint, "pending": plan})
        try:
            owner = plan["next_ownership_after_verified_enforcement"]["owned"]
            deadline = utc(owner["expires_at"]) if owner is not None else None
            if deadline is not None and now() >= deadline:
                raise WriteNotSubmitted
            apply_policy(deepcopy(current), deepcopy(plan["desired_preview"]), deadline)
        except WriteNotSubmitted:
            _save(path, {"checkpoint": checkpoint, "pending": None})
            return "not_submitted"
        # The journal precedes the write. A later tick can settle it from exact
        # readback even if this process exits after the provider accepted it.
        enforced = read_policy()
        if not matches_enforced(enforced, plan["desired_preview"]):
            return "pending_readback"
        _advance(path, checkpoint, plan, enforced)
        return "settled_expired" if deadline is not None and now() >= deadline else "settled"

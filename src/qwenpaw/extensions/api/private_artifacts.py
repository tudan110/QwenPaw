"""Shared ownership boundary for Portal attachments and generated artifacts."""

from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException

from .chat_isolation import chat_isolation_enabled, chat_scope

_PRIVATE = "portal-private"


def user_artifact_root(base: Path) -> Path:
    """Derive the directory only from verified runtime state, never a URL."""
    scope = chat_scope()
    if scope is None:
        return base
    base = base.resolve()
    path = base / _PRIVATE / scope.owner
    if path.resolve() != path or path.is_symlink() or path.parent.is_symlink():
        raise PermissionError("个人文件目录不能是链接")
    return path


def _private_owner(path: Path) -> str | None:
    parts = [part.casefold() for part in path.parts]
    if _PRIVATE not in parts:
        return None
    index = parts.index(_PRIVATE)
    return parts[index + 1] if index + 1 < len(parts) else ""


def check_artifact_path(candidate: Path, resolved: Path) -> None:
    """Gate both the supplied path and its resolved destination.

    The reserved directory can never be accessed on the legacy path, even
    when isolation is disabled. Old files with no trusted owner are not
    auto-assigned to whichever user first opens them.
    """
    owner = _private_owner(resolved)
    supplied = _private_owner(candidate)
    if owner is not None or supplied is not None:
        try:
            scope = chat_scope()
        except HTTPException as exc:
            raise PermissionError("个人文件需要已验证的身份") from exc
        if scope is None or owner != scope.owner or supplied != owner:
            raise PermissionError("个人文件只能由本人访问")
        # Disallow symlinks within the private directory, including links
        # between distinct artifact roots belonging to the same owner.
        if candidate.absolute() != resolved:
            raise PermissionError("个人文件不能通过链接访问")
        return
    if not chat_isolation_enabled():
        return

    from .. import runtime_data_paths
    from ...constant import DEFAULT_MEDIA_DIR, WORKING_DIR

    if any(
        resolved.is_relative_to(base.resolve())
        for base in (
            runtime_data_paths.REPORTS_DATA_DIR,
            DEFAULT_MEDIA_DIR,
        )
    ):
        raise PermissionError("存量文件未确认所有者")
    # Standard workspaces have shared historical media and Office artifacts;
    # custom media mounts must be inventoried and quarantined before rollout.
    workspaces = (WORKING_DIR / "workspaces").resolve()
    if resolved.is_relative_to(workspaces):
        parts = tuple(
            part.casefold() for part in resolved.relative_to(workspaces).parts
        )
        if parts[1:2] == ("media",) or parts[1:3] == ("artifacts", "office"):
            raise PermissionError("存量文件未确认所有者")

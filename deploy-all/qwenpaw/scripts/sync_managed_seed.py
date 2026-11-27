# -*- coding: utf-8 -*-
"""Apply an image seed's managed files to an existing working directory.

The synchronizer intentionally has a narrow allowlist. It never walks a PVC
looking for files to delete: only paths declared by ``seed-manifest.json`` can
be updated, and target-only files remain untouched.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Iterator
from uuid import uuid4


def _load_integrity_module() -> Any:
    # Load only the pure helper; importing qwenpaw boots runtime env/locks.
    source = Path(__file__).with_name("managed_integrity.py")
    if not source.is_file():
        source = (
            Path(__file__).resolve().parents[3]
            / "src/qwenpaw/extensions/security/managed_integrity.py"
        )
    spec = importlib.util.spec_from_file_location(
        "managed_seed_integrity", source
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Managed integrity helper unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


integrity = _load_integrity_module()


@contextlib.contextmanager
def _file_write_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _lock_path_for(path: Path) -> Path:
    return path.with_name(f".{path.name}.lock")


SEED_MANIFEST_NAME = "seed-manifest.json"
STATE_NAME = ".qwenpaw-managed-sync.json"
SYNC_DIR_NAME = ".qwenpaw-managed-sync"
PROTECTED_SKILL_PARTS = {"builtin_kb", "data"}
PROFILE_LANGUAGE_START = b"<!-- zgpaw-profile-language:start -->"
PROFILE_LANGUAGE_END = b"<!-- zgpaw-profile-language:end -->"
# Removed in 864e9d14e. Older PVCs may still have the shipped copies even
# after another seed sync has replaced the previous manifest state. Only
# repository versions of these exact files qualify; local edits stay put.
_ALARM_SCRIPT_ROOT = Path("workspaces/fault/skills/alarm-analyst/scripts")
_RETIRED_ALARM_CODE_HASHES = {
    _ALARM_SCRIPT_ROOT / "create_manual_workorder.py": {
        "06fe2bc8c917a798e835a64b9a54089e9cee2d42fc96a79ee3e35b6e95814cd7",
        "237f9a3cd7c5347bb78eda0e57e9e827bf62159bb8bf97db8a146125054e061d",
        "33c412291ba96efebd369bac00c6afe46f06c681ca046441068f57a4fa6ace07",
        "77548fe1ec10c4d99cabb51ab9fc2c7151879e68412153e78b7e986561e7603e",
        "7af8256b9e5c247a3e1cc36534d114698654f1c013cbf982003066e677343a07",
        "7b3689e0f35da78204529f534b9c2fca3f1ffd990b91cdf814f74c2078d4d06e",
        "d742767f0bcd7b39584a9f557cb4032378d24636d63df125f18ca674aa60d752",
        "f21cabf47365758f009a5b7fd635c7d9d334171bf41904141e1a5eb748fe7e3e",
    },
    _ALARM_SCRIPT_ROOT / "tests/test_create_manual_workorder.py": {
        "1f77de5b2e19d94a2692351f42a47a9fc8b28c72f6883f1becfe6e5f545edd59",
        "327b56e820fe3ac566a7f9c2b74d6be2f6671d3755553d5859526b1008c94897",
        "33cf8a65950b8a311c6c80ea823c3f1d7337d22ab8018aa517bf092005d3e3ec",
        "7884fe950f0be0122bf81371a5c172ac248a9b3042bcca097ae795169dc7ef1d",
        "9e452b36bd6d3a0111240f618702d147352b924f14da5712130142a11155017a",
        "adb053f6fa56f10b39e5973cb4c7fdcb6a51950f70aaf8e6b0f09ee85d487147",
        "e7c3c3ad9e52ded3b6ff65aa58a6e699f314f33c5c1e1fcc42c291667cb5a0c5",
    },
}
PRESERVED_SKILL_ENTRY_FIELDS = {
    "auto_update",
    "auto_update_synced_hash",
    "auto_update_targets",
    "config",
    "installed_from",
    "tags",
}
MANAGED_AGENT_FIELDS = {
    "description",
    "id",
    "name",
    "system_prompt_files",
    "workspace_dir",
}
WORKSPACE_PREFIX = Path("workspaces")


class ManagedSyncError(RuntimeError):
    """Raised when a managed seed cannot be safely synchronized."""


@dataclass(frozen=True)
class SyncAction:
    """One planned synchronization operation."""

    action: str
    kind: str
    path: str
    reason: str
    source_hash: str | None = None
    target_hash: str | None = None


@dataclass
class SyncResult:
    """Serializable plan/apply result."""

    seed_id: str
    target: str
    dry_run: bool
    actions: list[SyncAction] = field(default_factory=list)
    report_path: str | None = None
    backup_path: str | None = None
    integrity: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for action in self.actions:
            counts[action.action] = counts.get(action.action, 0) + 1
        return counts

    def as_dict(self) -> dict[str, Any]:
        return {
            "seed_id": self.seed_id,
            "target": self.target,
            "dry_run": self.dry_run,
            "summary": self.summary(),
            "report_path": self.report_path,
            "backup_path": self.backup_path,
            "actions": [asdict(action) for action in self.actions],
            "integrity": self.integrity,
        }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManagedSyncError(f"Invalid JSON: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ManagedSyncError(f"Expected JSON object: {path}")
    return value


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    _write_bytes_atomic(
        path,
        (
            json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        ).encode("utf-8"),
    )


def _write_bytes_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            temp_path = Path(handle.name)
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _safe_relative(value: str) -> Path:
    candidate = Path(value)
    if candidate.is_absolute() or not value or ".." in candidate.parts:
        raise ManagedSyncError(f"Unsafe seed path: {value}")
    return candidate


def _safe_child(root: Path, relative: str) -> Path:
    path = (root / _safe_relative(relative)).resolve()
    root_resolved = root.resolve()
    if not path.is_relative_to(root_resolved):
        raise ManagedSyncError(f"Path escapes root: {relative}")
    return path


def _is_protected_skill_path(relative: Path) -> bool:
    return (
        relative.name == ".env"
        or relative.name == ".master_key"
        or bool(PROTECTED_SKILL_PARTS.intersection(relative.parts))
    )


def _load_manifest(seed: Path) -> dict[str, Any]:
    manifest = _read_json(seed / SEED_MANIFEST_NAME, {})
    if manifest.get("schema_version") != "qwenpaw-seed.v2":
        raise ManagedSyncError(
            "Unsupported seed manifest. Rebuild the image with a "
            "qwenpaw-seed.v2 manifest.",
        )
    if not isinstance(manifest.get("managed_files"), dict):
        raise ManagedSyncError("Seed manifest has no managed_files object")
    if not isinstance(manifest.get("managed_skills"), dict):
        raise ManagedSyncError("Seed manifest has no managed_skills object")
    if not isinstance(manifest.get("seed_id"), str):
        raise ManagedSyncError("Seed manifest has no seed_id")
    return manifest


def _target_needs_bootstrap(target: Path) -> bool:
    return not (target / "config.json").is_file()


def _install_seed_into_empty_target(seed: Path, target: Path) -> None:
    """Install a complete seed only into an empty target mount."""
    existing = [
        path
        for path in target.iterdir()
        if path.name != ".qwenpaw_restore.lock"
    ]
    if existing:
        raise ManagedSyncError(
            "Target has no config.json but is not empty; refusing to mix a "
            "full seed with an unknown PVC layout.",
        )
    created: list[Path] = []
    try:
        for source_path in sorted(seed.rglob("*")):
            relative = source_path.relative_to(seed)
            destination = _safe_child(target, str(relative))
            if source_path.is_symlink():
                raise ManagedSyncError(
                    f"Refusing symbolic link seed path: {source_path}",
                )
            if source_path.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                created.append(destination)
            elif source_path.is_file():
                _copy_seed_file(source_path, destination)
                created.append(destination)
    except Exception:
        for created_path in reversed(created):
            with contextlib.suppress(FileNotFoundError, OSError):
                if created_path.is_dir():
                    created_path.rmdir()
                else:
                    created_path.unlink()
        raise


def _skill_root_for(relative: Path) -> Path | None:
    parts = relative.parts
    if len(parts) < 5 or parts[0] != "workspaces" or parts[2] != "skills":
        return None
    return Path(*parts[:4])


def _workspace_for(relative: Path) -> str | None:
    if len(relative.parts) < 2 or relative.parts[0] != "workspaces":
        return None
    return relative.parts[1]


def _target_hash(path: Path) -> str | None:
    if not path.exists():
        return None
    if path.is_symlink():
        raise ManagedSyncError(f"Refusing symbolic link target: {path}")
    if not path.is_file():
        raise ManagedSyncError(f"Expected file target: {path}")
    return _sha256(path)


def _assert_no_symlinks(root: Path) -> None:
    if root.is_symlink():
        raise ManagedSyncError(f"Refusing symbolic link target: {root}")
    if not root.is_dir():
        return
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ManagedSyncError(f"Refusing symbolic link target: {path}")


def _managed_file_entries(
    manifest: dict[str, Any],
) -> Iterable[tuple[Path, dict[str, str]]]:
    for raw_relative, entry in manifest["managed_files"].items():
        if not isinstance(entry, dict):
            raise ManagedSyncError(f"Invalid managed entry: {raw_relative}")
        kind = entry.get("kind")
        source_hash = entry.get("sha256")
        if kind not in {
            "agent_config",
            "skill_file",
            "skill_manifest",
            "workspace_file",
        } or not isinstance(source_hash, str):
            raise ManagedSyncError(f"Invalid managed metadata: {raw_relative}")
        relative = _safe_relative(raw_relative)
        if kind == "skill_file" and _is_protected_skill_path(relative):
            raise ManagedSyncError(
                f"Protected path declared managed: {raw_relative}",
            )
        yield relative, {"kind": kind, "sha256": source_hash}


def _plan(
    manifest: dict[str, Any],
    seed: Path,
    target: Path,
) -> list[SyncAction]:
    actions: list[SyncAction] = []
    grouped_skill_files: dict[Path, list[tuple[Path, dict[str, str]]]] = {}

    for relative, entry in _managed_file_entries(manifest):
        skill_root = _skill_root_for(relative)
        if entry["kind"] == "skill_file" and skill_root is not None:
            grouped_skill_files.setdefault(skill_root, []).append(
                (relative, entry),
            )
            continue
        source = _safe_child(seed, str(relative))
        if not source.is_file() or source.is_symlink():
            raise ManagedSyncError(f"Invalid seed file: {source}")
        target_file = _safe_child(target, str(relative))
        current_hash = _target_hash(target_file)
        action = "add" if current_hash is None else "update"
        effective_hash = entry["sha256"]
        if current_hash is not None and _is_workspace_profile(
            relative, entry["kind"],
        ):
            profile = _merge_profile_language(source, target_file)
            effective_hash = hashlib.sha256(profile).hexdigest()
        if current_hash == effective_hash:
            action = "unchanged"
        actions.append(
            SyncAction(
                action=action,
                kind=entry["kind"],
                path=str(relative),
                reason="managed_seed",
                source_hash=entry["sha256"],
                target_hash=current_hash,
            ),
        )

    for skill_root, entries in sorted(grouped_skill_files.items()):
        destination = _safe_child(target, str(skill_root))
        current_hash = _tree_hash(destination, entries)
        source_hash = manifest["managed_skills"][str(skill_root)][
            "tree_sha256"
        ]
        action = "add" if not destination.exists() else "update"
        if current_hash == source_hash:
            action = "unchanged"
        actions.append(
            SyncAction(
                action=action,
                kind="skill_tree",
                path=str(skill_root),
                reason="managed_seed",
                source_hash=source_hash,
                target_hash=current_hash,
            ),
        )

    actions.extend(_retired_skill_actions(manifest, target))
    for relative in _RETIRED_ALARM_CODE_HASHES:
        if str(relative) in manifest["managed_files"]:
            continue
        digest = _retired_alarm_code_hash(target, relative)
        if digest is not None:
            actions.append(
                SyncAction(
                    action="retire_file",
                    kind="retired_alarm_code",
                    path=str(relative),
                    reason="removed_alarm_workorder_capability",
                    target_hash=digest,
                ),
            )
    return actions


def _retired_alarm_code_hash(target: Path, relative: Path) -> str | None:
    candidate = target / relative
    # Never follow a link inside the PVC, even one pointing to the same skill.
    for part in (candidate, *candidate.parents):
        if part == target:
            break
        if part.is_symlink():
            return None
    if not candidate.is_file():
        return None
    digest = _sha256(candidate)
    if digest in _RETIRED_ALARM_CODE_HASHES[relative]:
        return digest
    return None


def _retired_skill_actions(
    manifest: dict[str, Any],
    target: Path,
) -> list[SyncAction]:
    previous = _read_json(_state_path(target), {}).get("managed_skills", {})
    if not isinstance(previous, dict):
        return []
    retired = set(manifest.get("retired_skills", []))
    current = set(manifest["managed_skills"])
    actions: list[SyncAction] = []
    for raw_root, metadata in previous.items():
        root = _safe_relative(raw_root)
        if root in current or root.name not in retired:
            continue
        if not isinstance(metadata, dict) or not isinstance(
            metadata.get("files"),
            dict,
        ):
            continue
        entries = [
            (root / relative, {"sha256": file_hash})
            for relative, file_hash in metadata["files"].items()
            if isinstance(relative, str) and isinstance(file_hash, str)
        ]
        destination = _safe_child(target, str(root))
        if destination.exists() and _tree_hash(
            destination,
            entries,
        ) == metadata.get("tree_sha256"):
            actions.append(
                SyncAction(
                    action="retire",
                    kind="skill_tree",
                    path=str(root),
                    reason="retired_managed_skill",
                    target_hash=metadata.get("tree_sha256"),
                ),
            )
    return actions


def _tree_hash(
    root: Path,
    entries: list[tuple[Path, dict[str, str]]],
) -> str | None:
    if not root.exists():
        return None
    digest = hashlib.sha256()
    for relative, _entry in sorted(entries):
        source_relative = relative.relative_to(
            _skill_root_for(relative) or relative,
        )
        candidate = root / source_relative
        digest.update(str(source_relative).encode("utf-8"))
        digest.update(b"\0")
        if candidate.is_file() and not candidate.is_symlink():
            digest.update(_sha256(candidate).encode("ascii"))
        else:
            digest.update(b"missing")
        digest.update(b"\n")
    return digest.hexdigest()


def _backup_file(path: Path, target: Path, backup_root: Path) -> None:
    if not path.exists():
        return
    relative = path.resolve().relative_to(target.resolve())
    backup = backup_root / relative
    backup.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():

        def ignore(directory: str, names: list[str]) -> set[str]:
            relative = Path(directory).relative_to(path)
            ignored: set[str] = set()
            for name in names:
                candidate = relative / name
                if _is_protected_skill_path(candidate):
                    ignored.add(name)
            return ignored

        shutil.copytree(path, backup, symlinks=False, ignore=ignore)
    else:
        shutil.copy2(path, backup)


def _backup_managed_skill_files(
    destination: Path,
    target: Path,
    backup_root: Path,
    skill_root: Path,
    entries: list[tuple[Path, dict[str, str]]],
) -> None:
    for relative, _entry in entries:
        in_skill = relative.relative_to(skill_root)
        _backup_file(destination / in_skill, target, backup_root)


def _restore_touched(
    touched: list[Path],
    target: Path,
    backup_root: Path,
) -> None:
    for path in reversed(touched):
        relative = path.resolve().relative_to(target.resolve())
        backup = backup_root / relative
        if path.exists():
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        if backup.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            if backup.is_dir():
                shutil.copytree(backup, path, symlinks=False)
            else:
                shutil.copy2(backup, path)


def _is_workspace_profile(relative: Path, kind: str) -> bool:
    return (
        kind == "workspace_file"
        and len(relative.parts) == 3
        and relative.parts[0] == "workspaces"
        and relative.name == "PROFILE.md"
    )


def _profile_language_section(data: bytes) -> tuple[int, int] | None:
    start = data.find(PROFILE_LANGUAGE_START)
    if start < 0:
        return None
    end = data.find(PROFILE_LANGUAGE_END, start + len(PROFILE_LANGUAGE_START))
    if end < 0:
        return None
    return start, end + len(PROFILE_LANGUAGE_END)


def _merge_profile_language(source: Path, destination: Path) -> bytes:
    seed = source.read_bytes()
    seed_bounds = _profile_language_section(seed)
    if not destination.is_file() or not seed_bounds:
        return seed
    start, end = seed_bounds
    section = seed[start:end]
    current = destination.read_bytes()
    current_bounds = _profile_language_section(current)
    if current_bounds:
        start, end = current_bounds
        return current[:start] + section + current[end:]
    separator = b""
    if current and not current.endswith(b"\n\n"):
        separator = b"\n" if current.endswith(b"\n") else b"\n\n"
    return current + separator + section + b"\n"


def _copy_seed_file(source: Path, destination: Path) -> None:
    if source.is_symlink():
        raise ManagedSyncError(f"Refusing symbolic link seed file: {source}")
    _write_bytes_atomic(destination, source.read_bytes())


def _replace_skill_tree(
    seed: Path,
    target: Path,
    skill_root: Path,
    entries: list[tuple[Path, dict[str, str]]],
) -> None:
    source_root = _safe_child(seed, str(skill_root))
    destination = _safe_child(target, str(skill_root))
    if destination.exists() and destination.is_symlink():
        raise ManagedSyncError(
            f"Refusing symbolic link skill target: {destination}",
        )
    _assert_no_symlinks(destination)

    stage = destination.with_name(
        f".{destination.name}.managed-stage-{uuid4().hex}",
    )
    old = destination.with_name(
        f".{destination.name}.managed-old-{uuid4().hex}",
    )
    try:
        if destination.exists():
            shutil.copytree(destination, stage, symlinks=False)
        else:
            stage.mkdir(parents=True)
        for relative, _entry in entries:
            in_skill = relative.relative_to(skill_root)
            source_file = _safe_child(source_root, str(in_skill))
            if not source_file.is_file() or source_file.is_symlink():
                raise ManagedSyncError(
                    f"Invalid seed skill file: {source_file}",
                )
            _copy_seed_file(source_file, stage / in_skill)
        if destination.exists():
            os.replace(destination, old)
        os.replace(stage, destination)
        shutil.rmtree(old, ignore_errors=True)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(stage)
        if old.exists() and not destination.exists():
            os.replace(old, destination)
        raise


def _retire_skill_tree(
    destination: Path,
    target: Path,
    backup_root: Path,
    entries: list[tuple[Path, dict[str, str]]],
    touched: list[Path],
) -> None:
    for relative, entry in entries:
        path = destination / relative
        if _target_hash(path) != entry["sha256"]:
            continue
        _backup_file(path, target, backup_root)
        touched.append(path)
        path.unlink()
    for directory in sorted(destination.rglob("*"), reverse=True):
        if directory.is_dir() and not directory.is_symlink():
            with contextlib.suppress(OSError):
                directory.rmdir()


def _merge_agent_config(seed_file: Path, target_file: Path) -> dict[str, Any]:
    source = _read_json(seed_file, {})
    target = _read_json(target_file, {})
    if not target_file.exists():
        return source
    merged = dict(target)
    for field_name in MANAGED_AGENT_FIELDS:
        if field_name in source:
            merged[field_name] = source[field_name]
    return merged


def _merge_skill_manifest(
    seed_file: Path,
    target_file: Path,
    managed_skill_names: set[str],
    retired_skill_names: set[str] | None = None,
) -> dict[str, Any]:
    source = _read_json(seed_file, {"skills": {}})
    target = _read_json(target_file, {"skills": {}})
    merged = dict(target)
    source_skills = source.get("skills", {})
    target_skills = merged.setdefault("skills", {})
    if not isinstance(source_skills, dict) or not isinstance(
        target_skills,
        dict,
    ):
        raise ManagedSyncError(f"Invalid skill manifest: {target_file}")

    for name in managed_skill_names:
        entry = source_skills.get(name)
        if not isinstance(entry, dict):
            continue
        next_entry = dict(entry)
        existing = target_skills.get(name)
        if isinstance(existing, dict):
            for field_name in PRESERVED_SKILL_ENTRY_FIELDS:
                if field_name in existing:
                    next_entry[field_name] = existing[field_name]
        target_skills[name] = next_entry
    for name in retired_skill_names or set():
        target_skills.pop(name, None)
    merged.setdefault("schema_version", source.get("schema_version"))
    return merged


def _write_skill_manifest(path: Path, payload: dict[str, Any]) -> None:
    with _file_write_lock(_lock_path_for(path)):
        payload = dict(payload)
        payload["version"] = max(
            int(payload.get("version", 0)) + 1,
            int(time.time() * 1000),
        )
        _write_json_atomic(path, payload)


def _state_path(target: Path) -> Path:
    return target / STATE_NAME


def _report_path(target: Path, seed_id: str) -> Path:
    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return (
        target / SYNC_DIR_NAME / "reports" / f"{timestamp}-{seed_id[:12]}.json"
    )


def _state_payload(
    manifest: dict[str, Any],
    actions: list[SyncAction],
) -> dict[str, Any]:
    return {
        "schema_version": "qwenpaw-managed-sync.v1",
        "seed_id": manifest["seed_id"],
        "source_commit": manifest.get("source_commit", "unknown"),
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "entries": {
            action.path: {
                "kind": action.kind,
                "seed_hash": action.source_hash,
            }
            for action in actions
            if action.action in {"add", "update", "unchanged"}
        },
        "managed_skills": manifest.get("managed_skills", {}),
    }


# pylint: disable=too-many-branches,too-many-statements
def sync_managed_seed(
    seed: Path,
    target: Path,
    *,
    apply: bool = False,
    report_path: Path | None = None,
) -> SyncResult:
    """Plan or apply direct managed-file synchronization from a seed."""
    seed = seed.resolve()
    target = target.resolve()
    if seed == target:
        raise ManagedSyncError("Seed and target directories must differ")
    if not seed.is_dir():
        raise ManagedSyncError(f"Seed directory does not exist: {seed}")
    if not target.is_dir():
        raise ManagedSyncError(f"Target directory does not exist: {target}")

    manifest = _load_manifest(seed)
    bootstrap_needed = _target_needs_bootstrap(target)
    actions = (
        [
            SyncAction(
                action="bootstrap",
                kind="working_seed",
                path=".",
                reason="target_missing_config",
            ),
        ]
        if bootstrap_needed
        else _plan(manifest, seed, target)
    )
    result = SyncResult(
        seed_id=manifest["seed_id"],
        target=str(target),
        dry_run=not apply,
        actions=actions,
        integrity=integrity.inspect_managed_skills(target, manifest),
    )
    selected_report = report_path or _report_path(target, manifest["seed_id"])

    if not apply:
        return result

    if bootstrap_needed:
        with _file_write_lock(target / ".qwenpaw_restore.lock"):
            _install_seed_into_empty_target(seed, target)
            result.integrity = integrity.inspect_managed_skills(
                target, manifest
            )
            result.report_path = str(selected_report)
            report = result.as_dict()
            _write_json_atomic(selected_report, report)
            _write_json_atomic(
                target / SYNC_DIR_NAME / "reports" / "latest.json",
                report,
            )
            _write_json_atomic(
                _state_path(target),
                _state_payload(manifest, actions),
            )
        return result

    backup_root = (
        target
        / SYNC_DIR_NAME
        / "backups"
        / dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    )
    grouped_skill_files: dict[Path, list[tuple[Path, dict[str, str]]]] = {}
    managed_skill_names: dict[str, set[str]] = {}
    previous_state = _read_json(_state_path(target), {})
    previous_skills = previous_state.get("managed_skills", {})
    retired_actions = [
        action for action in actions if action.action == "retire"
    ]
    retired_entries: dict[Path, list[tuple[Path, dict[str, str]]]] = {}
    retired_names: dict[str, set[str]] = {}
    if isinstance(previous_skills, dict):
        for action in retired_actions:
            metadata = previous_skills.get(action.path)
            if not isinstance(metadata, dict) or not isinstance(
                metadata.get("files"),
                dict,
            ):
                continue
            entries = [
                (Path(relative), {"sha256": file_hash})
                for relative, file_hash in metadata["files"].items()
                if isinstance(relative, str) and isinstance(file_hash, str)
            ]
            root = _safe_relative(action.path)
            retired_entries[root] = entries
            workspace = _workspace_for(root)
            if workspace is not None:
                retired_names.setdefault(workspace, set()).add(root.name)

    changed_skill_roots = {
        _safe_relative(action.path)
        for action in actions
        if action.kind == "skill_tree" and action.action in {"add", "update"}
    }
    changed_skill_manifests = {
        _safe_relative(action.path)
        for action in actions
        if action.kind == "skill_manifest"
        and action.action in {"add", "update"}
    }

    for relative, entry in _managed_file_entries(manifest):
        skill_root = _skill_root_for(relative)
        if entry["kind"] == "skill_file" and skill_root is not None:
            grouped_skill_files.setdefault(skill_root, []).append(
                (relative, entry),
            )
            workspace = _workspace_for(relative)
            if workspace is not None:
                managed_skill_names.setdefault(workspace, set()).add(
                    skill_root.name,
                )

    with _file_write_lock(target / ".qwenpaw_restore.lock"):
        touched: list[Path] = []
        try:
            for action in actions:
                if action.action == "unchanged":
                    continue
                relative = _safe_relative(action.path)
                if action.kind in {"skill_tree", "skill_manifest"}:
                    continue
                if action.action == "retire_file":
                    if _retired_alarm_code_hash(target, relative) != (
                        action.target_hash
                    ):
                        raise ManagedSyncError(
                            "Retired alarm code changed after planning: "
                            f"{relative}"
                        )
                    destination = target / relative
                    _backup_file(destination, target, backup_root)
                    touched.append(destination)
                    destination.unlink()
                    continue
                source = _safe_child(seed, str(relative))
                destination = _safe_child(target, str(relative))
                _backup_file(destination, target, backup_root)
                touched.append(destination)
                if action.kind == "agent_config":
                    merged = _merge_agent_config(source, destination)
                    _write_json_atomic(destination, merged)
                elif _is_workspace_profile(relative, action.kind):
                    profile = _merge_profile_language(source, destination)
                    _write_bytes_atomic(destination, profile)
                else:
                    _copy_seed_file(source, destination)

            for skill_root, entries in grouped_skill_files.items():
                if skill_root not in changed_skill_roots:
                    continue
                destination = _safe_child(target, str(skill_root))
                _backup_managed_skill_files(
                    destination,
                    target,
                    backup_root,
                    skill_root,
                    entries,
                )
                _replace_skill_tree(seed, target, skill_root, entries)

            for skill_root, entries in retired_entries.items():
                destination = _safe_child(target, str(skill_root))
                _retire_skill_tree(
                    destination,
                    target,
                    backup_root,
                    entries,
                    touched,
                )

            for workspace in set(managed_skill_names) | set(retired_names):
                names = managed_skill_names.get(workspace, set())
                manifest_relative = (
                    Path("workspaces") / workspace / "skill.json"
                )
                if manifest_relative not in changed_skill_manifests:
                    continue
                source = seed / manifest_relative
                destination = target / manifest_relative
                if not source.is_file():
                    continue
                _backup_file(destination, target, backup_root)
                touched.append(destination)
                _write_skill_manifest(
                    destination,
                    _merge_skill_manifest(
                        source,
                        destination,
                        names,
                        retired_names.get(workspace),
                    ),
                )

            result.backup_path = (
                str(backup_root) if backup_root.exists() else None
            )
            result.report_path = str(selected_report)
            result.integrity = integrity.inspect_managed_skills(
                target, manifest
            )
            report = result.as_dict()
            _write_json_atomic(selected_report, report)
            _write_json_atomic(
                target / SYNC_DIR_NAME / "reports" / "latest.json",
                report,
            )
            _write_json_atomic(
                _state_path(target),
                _state_payload(manifest, actions),
            )
        except Exception:
            _restore_touched(touched, target, backup_root)
            raise

    return result


def plan_quarantine(
    seed: Path, target: Path, skills: list[str]
) -> dict[str, Any]:
    """Preview exact undeclared code; never remove data or managed files."""
    seed, target = seed.resolve(), target.resolve()
    if (
        not isinstance(skills, list)
        or not skills
        or not all(isinstance(skill, str) for skill in skills)
        or seed == target
        or not target.is_dir()
    ):
        raise ManagedSyncError(
            "Select managed skills with distinct seed/target"
        )
    manifest = _load_manifest(seed)
    entries = []
    inspections = []
    for skill in sorted(set(skills)):
        if skill not in manifest["managed_skills"]:
            raise ManagedSyncError(f"Skill is not declared: {skill}")
        result = integrity.inspect_skill(target, manifest, skill)
        inspections.append(result)
        for blocker in result["blockers"]:
            if blocker["code"] == "UNDECLARED_CODE":
                if _is_protected_skill_path(Path(blocker["path"])):
                    raise ManagedSyncError(
                        "Manual review required for code inside preserved data: "
                        + blocker["path"]
                    )
                path = target / blocker["path"]
                entries.append(
                    {
                        "path": blocker["path"],
                        "sha256": blocker["sha256"],
                        "mode": path.stat().st_mode & 0o777,
                    }
                )
            else:
                raise ManagedSyncError(
                    f"Repair managed files before quarantine: "
                    f"{blocker['code']} {blocker['path']}"
                )
    return {
        "schema": "qwenpaw-code-quarantine.v1",
        "seed": str(seed),
        "target": str(target),
        "manifest_sha256": _sha256(seed / SEED_MANIFEST_NAME),
        "seed_id": manifest["seed_id"],
        "skills": sorted(set(skills)),
        "files": entries,
        "integrity": inspections,
    }


def apply_quarantine(
    seed: Path, target: Path, plan: dict[str, Any], *, confirmed: bool
) -> dict[str, Any]:
    """Apply only an unchanged reviewed plan, with backup and rollback."""
    if not confirmed:
        raise ManagedSyncError(
            "Quarantine requires explicit --yes confirmation"
        )
    seed, target = seed.resolve(), target.resolve()
    with _file_write_lock(target / ".qwenpaw_restore.lock"):
        current = plan_quarantine(seed, target, plan.get("skills", []))
        if current != plan:
            raise ManagedSyncError(
                "Quarantine plan is stale or altered; preview again"
            )
        if not current["files"]:
            return {"status": "nothing_to_quarantine", "files": []}
        root = target / SYNC_DIR_NAME / "quarantine"
        for path in (target / SYNC_DIR_NAME, root):
            if path.is_symlink():
                raise ManagedSyncError(
                    "Quarantine directory must not be a symlink"
                )
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        backup = root / uuid4().hex
        backup.mkdir(mode=0o700)
        manifest_path = backup / "manifest.json"
        moved: list[str] = []
        report: dict[str, Any] = {
            "plan": current,
            "status": "in_progress",
            "moved": moved,
        }
        _write_json_atomic(manifest_path, report)
        manifest_path.chmod(0o600)
        try:
            for entry in current["files"]:
                source = target / entry["path"]
                _assert_no_symlinks(source.parent)
                if (
                    source.is_symlink()
                    or not source.is_file()
                    or _sha256(source) != entry["sha256"]
                ):
                    raise ManagedSyncError(
                        f"File changed during quarantine: {entry['path']}"
                    )
                destination = backup / "files" / entry["path"]
                destination.parent.mkdir(
                    parents=True, exist_ok=True, mode=0o700
                )
                os.rename(source, destination)
                moved.append(entry["path"])
                if _sha256(destination) != entry["sha256"]:
                    raise ManagedSyncError(
                        f"File changed while moving: {entry['path']}"
                    )
                _write_json_atomic(manifest_path, report)
            if (
                _sha256(seed / SEED_MANIFEST_NAME)
                != current["manifest_sha256"]
            ):
                raise ManagedSyncError(
                    "Seed manifest changed during quarantine"
                )
            for skill in current["skills"]:
                if not integrity.inspect_skill(
                    target, _load_manifest(seed), skill
                )["execution_ready"]:
                    raise ManagedSyncError(
                        f"Skill changed during quarantine: {skill}"
                    )
            status = integrity.inspect_managed_skills(
                target, _load_manifest(seed)
            )
            report.update(status="completed", integrity=status)
            _write_json_atomic(manifest_path, report)
        except Exception:
            for name in reversed(moved):
                original = target / name
                if original.exists() or original.is_symlink():
                    raise ManagedSyncError(
                        f"Rollback conflict at {name}; backup preserved at {backup}"
                    )
                os.rename(backup / "files" / name, original)
            report["status"] = "rolled_back"
            _write_json_atomic(manifest_path, report)
            raise
        return {
            "status": "completed",
            "backup_path": str(backup),
            "manifest_path": str(manifest_path),
            "files": moved,
            "integrity": status,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--report", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--plan-quarantine", type=Path)
    modes.add_argument("--quarantine-plan", type=Path)
    parser.add_argument("--skill", action="append", default=[])
    args = parser.parse_args()
    try:
        if args.plan_quarantine:
            if args.apply or args.yes:
                raise ManagedSyncError("Preview cannot use --apply or --yes")
            plan = plan_quarantine(args.seed, args.target, args.skill)
            plan_file = args.plan_quarantine.resolve()
            if (
                plan_file.suffix != ".json"
                or plan_file.is_relative_to(args.seed.resolve())
                or plan_file.is_relative_to(args.target.resolve())
            ):
                raise ManagedSyncError(
                    "Store JSON preview outside seed and live working directory"
                )
            plan_file.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(
                os.open(
                    plan_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                ),
                "w",
                encoding="utf-8",
            ) as handle:
                json.dump(plan, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        if args.quarantine_plan:
            if not args.apply or not args.yes:
                raise ManagedSyncError(
                    "Reviewed quarantine requires --apply --yes"
                )
            quarantine_result = apply_quarantine(
                args.seed,
                args.target,
                _read_json(args.quarantine_plan, {}),
                confirmed=True,
            )
            print(json.dumps(quarantine_result, ensure_ascii=False, indent=2))
            return 0
        result = sync_managed_seed(
            args.seed,
            args.target,
            apply=args.apply,
            report_path=args.report,
        )
    except (ManagedSyncError, OSError, ValueError) as exc:
        print(f"managed seed sync error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    if not result.integrity.get("execution_ready"):
        print(
            "Managed files synchronized/planned, but skills are NOT execution-ready. "
            "Review integrity blockers; use --plan-quarantine before any migration.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

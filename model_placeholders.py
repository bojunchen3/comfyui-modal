"""Local zero-byte placeholders for models stored on the Modal volume.

ComfyUI lists model names from local disk. For a cloud-only model, this module
creates an empty local file with the exact same name. A hidden manifest tracks
which empty files the plugin owns so cleanup never removes an unrelated local
file.

This module runs only inside the local ComfyUI process and is not shipped to
the Modal images.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

_MANIFEST_NAME: Final[str] = ".comfyui-modal-placeholders.json"
_LEGACY_PREFIX: Final[str] = "modal-"


@dataclass(frozen=True, slots=True)
class PlaceholderSyncResult:
    created: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return bool(self.created or self.removed)


def placeholder_name(filename: str) -> str:
    """Cloud placeholders use the exact remote filename."""
    return filename


def is_placeholder(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size == 0
    except OSError:
        return False


def local_reference(models_root: Path, folder: str, filename: str) -> str | None:
    """Return how a remote model is visible locally.

    ``"file"``: a non-empty local copy exists under the same name.
    ``"placeholder"``: an empty same-name file exists.
    ``None``: ComfyUI cannot see the model locally.
    """
    if not (_is_plain_name(folder) and _is_plain_name(filename)):
        return None
    path = models_root / folder / filename
    if _is_real_file(path):
        return "file"
    if is_placeholder(path):
        return "placeholder"
    return None


def create_placeholder(models_root: Path, folder: str, filename: str) -> Path | None:
    """Create an empty same-name file if no local file already occupies it.

    Returns the path when this plugin already owns or creates the placeholder.
    Existing files, including unrelated zero-byte files, are never overwritten
    or added to the ownership manifest.
    """
    if not (_is_plain_name(folder) and _is_plain_name(filename)):
        return None
    local_dir = models_root / folder
    dest = local_dir / filename
    key = _manifest_key(folder, filename)
    manifest = _read_manifest(models_root)

    if _is_real_file(dest):
        if key in manifest:
            manifest.remove(key)
            _write_manifest(models_root, manifest)
        return None
    if dest.exists():
        if key in manifest and is_placeholder(dest):
            return dest
        return None

    local_dir.mkdir(parents=True, exist_ok=True)
    try:
        with dest.open("xb"):
            pass
    except FileExistsError:
        return dest if key in manifest and is_placeholder(dest) else None

    manifest.add(key)
    _write_manifest(models_root, manifest)
    return dest


def remove_placeholder(models_root: Path, folder: str, filename: str) -> bool:
    """Remove only an empty placeholder recorded as plugin-owned."""
    if not (_is_plain_name(folder) and _is_plain_name(filename)):
        return False
    key = _manifest_key(folder, filename)
    manifest = _read_manifest(models_root)
    dest = models_root / folder / filename
    if key not in manifest:
        return False
    manifest.remove(key)
    if is_placeholder(dest):
        dest.unlink()
        _write_manifest(models_root, manifest)
        return True
    _write_manifest(models_root, manifest)
    return False


def sync_placeholders(
    models_root: Path,
    remote_models: Iterable[Mapping[str, object]],
    folders: Iterable[str] | None = None,
) -> PlaceholderSyncResult:
    """Make managed placeholders match a listing of remote models.

    ``remote_models`` items need ``folder`` and ``name`` keys. Missing
    placeholders are created. Stale managed placeholders are removed only
    inside ``folders``. Pass ``folders`` when the listing covers only some
    folders; ``None`` means the listing is complete.

    Empty legacy ``modal-<name>`` files are migrated to exact-name placeholders
    when the corresponding cloud model still exists, and stale legacy files
    are removed.
    """
    expected: set[tuple[str, str]] = set()
    for item in remote_models:
        folder = item.get("folder")
        name = item.get("name")
        if isinstance(folder, str) and isinstance(name, str):
            if _is_plain_name(folder) and _is_plain_name(name):
                expected.add((folder, name))

    if folders is None:
        scope = {p.name for p in _subdirectories(models_root)}
        scope.update(folder for folder, _ in expected)
    else:
        scope = {folder for folder in folders if _is_plain_name(folder)}

    created: list[str] = []
    manifest = _read_manifest(models_root)
    for folder, name in sorted(expected):
        key = _manifest_key(folder, name)
        was_managed = key in manifest and is_placeholder(models_root / folder / name)
        dest = create_placeholder(models_root, folder, name)
        manifest = _read_manifest(models_root)
        if dest is not None and not was_managed:
            created.append(f"{folder}/{name}")

    removed: list[str] = []
    # Remove only empty files created by the old, prefixed naming scheme.
    for folder in sorted(scope):
        local_dir = models_root / folder
        if not local_dir.is_dir():
            continue
        for path in sorted(local_dir.iterdir()):
            if not path.name.startswith(_LEGACY_PREFIX) or not is_placeholder(path):
                continue
            remote_name = path.name[len(_LEGACY_PREFIX):]
            if (folder, remote_name) in expected:
                dest = create_placeholder(models_root, folder, remote_name)
                if dest is not None and f"{folder}/{remote_name}" not in created:
                    created.append(f"{folder}/{remote_name}")
            path.unlink()
            removed.append(f"{folder}/{path.name}")

    original_manifest = _read_manifest(models_root)
    remaining_manifest = set(original_manifest)
    for key in sorted(original_manifest):
        folder, name = key.split("/", 1)
        if folder not in scope:
            continue
        path = models_root / folder / name
        if (folder, name) not in expected or _is_real_file(path) or not path.exists():
            remaining_manifest.discard(key)
            if is_placeholder(path):
                path.unlink()
                removed.append(f"{folder}/{name}")

    if remaining_manifest != original_manifest:
        _write_manifest(models_root, remaining_manifest)

    return PlaceholderSyncResult(created=tuple(created), removed=tuple(removed))


def collect_placeholder_names(models_root: Path) -> frozenset[str]:
    """Return legacy names whose same-name cloud model is locally available."""
    names: set[str] = set()
    managed = _read_manifest(models_root)
    # Old workflows saved the former placeholder name. Keep accepting those
    # references after the prefixed files have been migrated and removed.
    for key in managed:
        folder, filename = key.split("/", 1)
        if is_placeholder(models_root / folder / filename):
            names.add(f"{_LEGACY_PREFIX}{filename}")
    for local_dir in _subdirectories(models_root):
        try:
            entries = list(local_dir.iterdir())
        except OSError:
            continue
        for path in entries:
            if (
                path.name.startswith(_LEGACY_PREFIX)
                and _manifest_key(local_dir.name, path.name) not in managed
                and is_placeholder(path)
            ):
                names.add(path.name)
    return frozenset(names)


def strip_placeholder_prefixes(
    workflow: dict[str, object],
    placeholder_names: Iterable[str],
) -> dict[str, object]:
    """Rewrite only saved workflow references to still-existing legacy files."""
    names = frozenset(placeholder_names)
    prepared = copy.deepcopy(workflow)
    if not names:
        return prepared
    for node in prepared.values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for key, value in inputs.items():
            if isinstance(value, str) and value in names:
                inputs[key] = value[len(_LEGACY_PREFIX):]
    return prepared


def _manifest_key(folder: str, filename: str) -> str:
    return f"{folder}/{filename}"


def _read_manifest(models_root: Path) -> set[str]:
    try:
        data = json.loads((models_root / _MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {
        item for item in data
        if isinstance(item, str)
        and len(item.split("/")) == 2
        and all(_is_plain_name(part) for part in item.split("/"))
    }


def _write_manifest(models_root: Path, entries: set[str]) -> None:
    models_root.mkdir(parents=True, exist_ok=True)
    manifest_path = models_root / _MANIFEST_NAME
    temp_path = models_root / f"{_MANIFEST_NAME}.tmp"
    temp_path.write_text(json.dumps(sorted(entries), indent=2), encoding="utf-8")
    temp_path.replace(manifest_path)


def _is_plain_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value not in (".", "..")
        and "/" not in value
        and "\\" not in value
        and "\0" not in value
    )


def _is_real_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _subdirectories(root: Path) -> list[Path]:
    try:
        return [p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")]
    except OSError:
        return []

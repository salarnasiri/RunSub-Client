"""Project-scoped Compose bind rewrite (fail-closed).

Compose files often mount host paths outside the install root (SSH key dirs,
Docker config files, nested checkouts). RunSub services.json may only bind
paths under the declared project root. This helper remaps those sources via an
operator-supplied JSON map, or returns a clear blocker when unmapped.

Never returns a path that escapes ``project_dir``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


class BindRewriteError(ValueError):
    """Invalid operator bind map or remap target."""


def _expanduser(path) -> Path:
    """Expand ``~`` / ``~user``; unknown users become BindRewriteError (no traceback)."""
    try:
        return Path(path).expanduser()
    except RuntimeError as error:
        raise BindRewriteError(
            'bind map path %r could not expand home directory' % (path,),
        ) from error


def _norm(path) -> Path:
    return Path(os.path.normpath(str(_expanduser(path))))


def _resolve(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return path


def _under(path: Path, root: Path) -> bool:
    try:
        return _resolve(path).is_relative_to(root)
    except (OSError, ValueError, TypeError):
        return str(_resolve(path)).startswith(str(root) + os.sep) or str(_resolve(path)) == str(root)


def load_bind_map(path) -> dict:
    """Load a JSON object of host bind source → project-relative (or under-project) path.

    Keys: absolute or ``~``-prefixed host paths as they appear after Compose expansion.
    Values: paths relative to the project root, or absolute paths that stay under it.
    """
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise BindRewriteError('bind map must be a JSON object')
    out = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise BindRewriteError('bind map keys and values must be strings')
        if not key.strip() or not value.strip():
            raise BindRewriteError('bind map keys and values must be non-empty')
        out[key] = value
    return out


def normalize_bind_map(bind_map, project_dir) -> dict:
    """Return {resolved_host_abs: logical_abs_under_project} for lookup.

    Map values are **pre-resolve** (normpath) paths under the project root so
    symlink hops such as ``state/docker.sock → engine.sock`` remain visible for
    socket classification. Escape checks still follow symlinks via ``_under``.

    Raises BindRewriteError when a remap target escapes the project root.
    """
    project_root = _resolve(Path(project_dir))
    normalized = {}
    for key, value in (bind_map or {}).items():
        host = _resolve(_norm(key))
        target = _expanduser(value)
        if not target.is_absolute():
            target = project_root / target
        # Keep logical path identity; do not follow symlinks here.
        logical = Path(os.path.normpath(str(target)))
        if not _under(logical, project_root):
            raise BindRewriteError(
                'bind map target %r escapes project root %s' % (value, project_root),
            )
        normalized[str(host)] = str(logical)
        # Also index the operator's literal key (pre-resolve) for exact Compose strings.
        normalized[str(_norm(key))] = str(logical)
    return normalized


def lookup_bind_remap(source, project_dir, bind_map) -> str | None:
    """Return remapped absolute path under project, or None if no map entry matches."""
    if not bind_map:
        return None
    project_root = _resolve(Path(project_dir))
    normalized = bind_map if _looks_normalized(bind_map, project_root) else normalize_bind_map(
        bind_map, project_root,
    )
    candidates = []
    raw = str(source)
    candidates.append(raw)
    path = _norm(source)
    if not path.is_absolute():
        path = project_root / path
    candidates.append(str(path))
    candidates.append(str(_resolve(path)))
    for candidate in candidates:
        hit = normalized.get(candidate)
        if hit is not None:
            return hit
        hit = normalized.get(str(_norm(candidate)))
        if hit is not None:
            return hit
        hit = normalized.get(str(_resolve(_norm(candidate))))
        if hit is not None:
            return hit
    return None


def _looks_normalized(bind_map, project_root) -> bool:
    """Heuristic: already-normalized maps have absolute values under project."""
    if not bind_map:
        return True
    for value in bind_map.values():
        if not isinstance(value, str) or not Path(value).is_absolute():
            return False
        if not _under(Path(value), project_root):
            return False
    return True


def rewrite_bind_source(source, project_dir, bind_map=None):
    """Map a Compose bind source onto a project-scoped path.

    Returns ``(src, reason)``:
    - ``(abs_under_project, None)`` when in-tree or successfully remapped
    - ``(None, 'unmapped')`` when the source escapes the project and has no map entry
    - ``(None, 'map_escape')`` when a map entry's target escapes the project (should not
      happen after ``normalize_bind_map``; kept as a fail-closed guard)

    Fail-closed: never returns a host path outside ``project_dir``.
    Callers format blocker text (and scrub secrets) themselves.
    """
    project_root = _resolve(Path(project_dir))
    try:
        path = _expanduser(source)
    except BindRewriteError:
        return None, 'expand_error'
    if not path.is_absolute():
        path = project_root / path
    try:
        normalized = _norm(path)
    except BindRewriteError:
        return None, 'expand_error'
    fully = _resolve(normalized)

    if _under(fully, project_root) or _under(normalized, project_root):
        under = fully if _under(fully, project_root) else normalized
        return str(under), None

    try:
        remapped = lookup_bind_remap(source, project_root, bind_map)
    except BindRewriteError:
        return None, 'expand_error'
    if remapped is not None:
        # Keep the logical (pre-resolve) remap path so intermediate docker.sock
        # symlink hops stay classifiable; only use resolve for escape checks.
        remapped_path = Path(os.path.normpath(str(remapped)))
        if not _under(remapped_path, project_root):
            return None, 'map_escape'
        return str(remapped_path), None

    return None, 'unmapped'

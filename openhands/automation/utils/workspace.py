"""Guarded deletion of local-mode automation run directories.

Shared by the watchdog's retention purge (which removes an expired run root)
and terminal-state cleanup (which removes only the run's ``runner/`` folder),
so a recursive delete is guarded in exactly one place.
"""

from __future__ import annotations

import logging
import os
import shutil
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import UUID


logger = logging.getLogger("automation.workspace")


class DeleteOutcome(StrEnum):
    """Outcome of one bounded workspace deletion attempt."""

    DELETED = "deleted"
    MISSING = "missing"
    REFUSED = "refused"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class WorkspaceDeleteResult:
    outcome: DeleteOutcome
    bytes_freed: int


def is_link_or_junction(path: Path) -> bool:
    """Return whether path is a symlink or Windows directory junction."""
    return path.is_symlink() or path.is_junction()


def dir_size(path: Path) -> int:
    """Best-effort reclaimed-space estimate; may undercount on races."""
    total = 0
    with suppress(OSError):
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            # Unlike symlinks, os.walk descends Windows junctions even with
            # followlinks=False; prune them so external targets are not counted.
            dirnames[:] = [
                name
                for name in dirnames
                if not is_link_or_junction(Path(dirpath) / name)
            ]
            for filename in filenames:
                # Read the link itself rather than its target.
                with suppress(OSError):
                    total += (
                        (Path(dirpath) / filename).stat(follow_symlinks=False).st_size
                    )
    return total


def workspace_path(runs_root: Path, run_id: UUID) -> Path:
    """Build a run path from a typed UUID, never from raw path input."""
    return runs_root / str(run_id)


def runner_path(runs_root: Path, run_id: UUID) -> Path:
    """Build a run's ``runner/`` sibling path from a typed UUID."""
    return workspace_path(runs_root, run_id) / "runner"


def _delete_contained_dir(
    path: Path,
    *,
    expected_parent: Path,
    link_guards: tuple[Path, ...],
    label: str,
) -> WorkspaceDeleteResult:
    """Delete one directory after checking link/junction guards and containment."""
    for guarded in link_guards:
        if is_link_or_junction(guarded):
            logger.warning("Refusing linked %s path: %s", label, guarded)
            return WorkspaceDeleteResult(DeleteOutcome.REFUSED, 0)
    if not path.exists():
        return WorkspaceDeleteResult(DeleteOutcome.MISSING, 0)

    try:
        resolved_parent = expected_parent.resolve(strict=True)
        resolved_path = path.resolve(strict=True)
    except FileNotFoundError:
        return WorkspaceDeleteResult(DeleteOutcome.MISSING, 0)
    except OSError as exc:
        logger.warning("Failed to resolve %s %s: %s", label, path, exc)
        return WorkspaceDeleteResult(DeleteOutcome.ERROR, 0)

    if resolved_path.parent != resolved_parent or not resolved_path.is_dir():
        logger.warning("Refusing %s outside expected parent: %s", label, path)
        return WorkspaceDeleteResult(DeleteOutcome.REFUSED, 0)

    size = dir_size(path)
    try:
        shutil.rmtree(path)
        return WorkspaceDeleteResult(DeleteOutcome.DELETED, size)
    except FileNotFoundError:
        return WorkspaceDeleteResult(DeleteOutcome.MISSING, 0)
    except OSError as exc:
        logger.warning("Failed to delete %s %s: %s", label, path, exc)
        return WorkspaceDeleteResult(DeleteOutcome.ERROR, 0)


def delete_workspace(runs_root: Path, run_id: UUID) -> WorkspaceDeleteResult:
    """Delete one verified run directory without following root reparse points."""
    path = workspace_path(runs_root, run_id)
    return _delete_contained_dir(
        path,
        expected_parent=runs_root,
        link_guards=(runs_root, path),
        label="workspace",
    )


def delete_runner(runs_root: Path, run_id: UUID) -> WorkspaceDeleteResult:
    """Delete only one verified run's ``runner/`` directory.

    Refuses symlinks/junctions at ``runs_root``, the run directory, and
    ``runner/`` itself, and verifies ``runner/`` resolves directly under the
    run directory so sibling ``workspace/`` and external targets cannot be
    touched.
    """
    run_dir = workspace_path(runs_root, run_id)
    if is_link_or_junction(runs_root):
        logger.warning("Refusing linked workspace root: %s", runs_root)
        return WorkspaceDeleteResult(DeleteOutcome.REFUSED, 0)
    if is_link_or_junction(run_dir):
        logger.warning("Refusing linked run directory: %s", run_dir)
        return WorkspaceDeleteResult(DeleteOutcome.REFUSED, 0)
    if not run_dir.exists():
        return WorkspaceDeleteResult(DeleteOutcome.MISSING, 0)

    try:
        resolved_root = runs_root.resolve(strict=True)
        resolved_run_dir = run_dir.resolve(strict=True)
    except FileNotFoundError:
        return WorkspaceDeleteResult(DeleteOutcome.MISSING, 0)
    except OSError as exc:
        logger.warning("Failed to resolve run directory %s: %s", run_dir, exc)
        return WorkspaceDeleteResult(DeleteOutcome.ERROR, 0)

    if resolved_run_dir.parent != resolved_root or not resolved_run_dir.is_dir():
        logger.warning("Refusing run directory outside expected root: %s", run_dir)
        return WorkspaceDeleteResult(DeleteOutcome.REFUSED, 0)

    path = runner_path(runs_root, run_id)
    return _delete_contained_dir(
        path,
        expected_parent=run_dir,
        link_guards=(path,),
        label="runner directory",
    )

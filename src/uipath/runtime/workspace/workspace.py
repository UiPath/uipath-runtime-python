"""Disk workspace lifecycle helpers."""

import asyncio
import logging
import shutil
import tempfile
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)


class Workspace:
    """Owns a directory used by a runtime to persist files between executions."""

    def __init__(self, path: Path, *, cleanup: bool = True):
        """Initialize the workspace.

        Args:
            path: Workspace directory. A relative path is made absolute
                against the current directory, so a later change of directory
                does not move the workspace.
            cleanup: Whether dispose should remove the directory.
        """
        self.path = path.absolute()
        self.cleanup = cleanup

    @classmethod
    def create(
        cls,
        path: str | Path | None = None,
        *,
        prefix: str = "uipath-workspace-",
        cleanup: bool | None = None,
    ) -> "Workspace":
        """Create a workspace directory.

        ``cleanup`` defaults to True for an owned temp dir and False for a
        supplied path; pass ``cleanup=True`` for a temp path you want disposed.
        """
        if path is None:
            workspace_path = Path(tempfile.mkdtemp(prefix=prefix))
            should_cleanup = True if cleanup is None else cleanup
        else:
            workspace_path = Path(path)
            workspace_path.mkdir(parents=True, exist_ok=True)
            should_cleanup = False if cleanup is None else cleanup

        return cls(workspace_path, cleanup=should_cleanup)

    async def dispose(self) -> None:
        """Remove the workspace directory when configured to do so.

        The directory is first renamed to a hidden sibling, so its path is free
        at once and a new workspace created there can never be removed by this
        delete. A directory that is already gone needs nothing, and one that
        cannot be renamed is logged and left in place rather than deleted under
        a path a new workspace may take. The delete then runs on the default executor. A stop that
        arrives while it waits for a free thread does not drop it: the
        directory is still removed once a thread picks it up. A directory that
        cannot be removed is logged rather than raised, so a leftover local
        folder never replaces the run's own result or stop.
        """
        if not self.cleanup:
            return

        doomed = self._move_aside()
        if doomed is None:
            return
        loop = asyncio.get_running_loop()
        await asyncio.shield(loop.run_in_executor(None, _remove, doomed))

    def _move_aside(self) -> Path | None:
        aside = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.deleting")
        try:
            self.path.rename(aside)
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("Could not delete workspace folder %s: %s", self.path, exc)
            return None
        return aside


def _remove(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not delete workspace folder %s: %s", path, exc)

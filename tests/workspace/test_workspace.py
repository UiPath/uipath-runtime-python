import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import pytest

from uipath.runtime import Workspace


async def test_a_stop_keeps_a_delete_that_waits_for_a_free_thread(
    tmp_path: Path,
) -> None:
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait)
    workspace = Workspace.create(tmp_path / "workspace", cleanup=True)
    (workspace.path / "draft.md").write_text("draft")

    dispose = asyncio.create_task(workspace.dispose())
    try:
        await asyncio.sleep(0)
        dispose.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispose
    finally:
        release.set()
        await busy
        executor.shutdown(wait=True)

    assert not workspace.path.exists()


def _locked(path: Path) -> None:
    raise PermissionError(f"{path} is in use")


@pytest.fixture
def cleanup_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    workspace_logger = logging.getLogger("uipath.runtime.workspace.workspace")
    workspace_logger.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.WARNING)
    try:
        yield caplog
    finally:
        workspace_logger.removeHandler(caplog.handler)


async def test_a_folder_that_cannot_be_deleted_is_logged_not_raised(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_log: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "uipath.runtime.workspace.workspace.shutil", SimpleNamespace(rmtree=_locked)
    )
    workspace = Workspace.create(tmp_path / "workspace", cleanup=True)

    await workspace.dispose()

    assert "is in use" in cleanup_log.text
    assert str(tmp_path) in cleanup_log.text


async def test_a_delete_that_fails_after_a_stop_is_still_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_log: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "uipath.runtime.workspace.workspace.shutil", SimpleNamespace(rmtree=_locked)
    )
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait)
    workspace = Workspace.create(tmp_path / "workspace", cleanup=True)

    dispose = asyncio.create_task(workspace.dispose())
    try:
        await asyncio.sleep(0)
        dispose.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispose
    finally:
        release.set()
        await busy
        executor.shutdown(wait=True)

    assert "is in use" in cleanup_log.text
    assert str(tmp_path) in cleanup_log.text


async def test_a_relative_workspace_is_deleted_where_it_was_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    (second / "workspace").mkdir(parents=True)
    first.mkdir()
    monkeypatch.chdir(first)
    workspace = Workspace.create("workspace", cleanup=True)

    monkeypatch.chdir(second)
    await workspace.dispose()

    assert not (first / "workspace").exists()
    assert (second / "workspace").exists()


async def test_a_stopped_delete_never_removes_a_new_workspace_at_the_same_path(
    tmp_path: Path,
) -> None:
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait)
    old = Workspace.create(tmp_path / "workspace", cleanup=True)
    (old.path / "old.md").write_text("old")

    dispose = asyncio.create_task(old.dispose())
    try:
        await asyncio.sleep(0)
        dispose.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispose
        new = Workspace.create(tmp_path / "workspace", cleanup=True)
        (new.path / "draft.md").write_text("draft")
    finally:
        release.set()
        await busy
        executor.shutdown(wait=True)

    assert (new.path / "draft.md").read_text() == "draft"
    assert not (new.path / "old.md").exists()
    assert list(tmp_path.iterdir()) == [new.path]


async def test_a_folder_that_cannot_be_moved_aside_is_left_and_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_log: pytest.LogCaptureFixture,
) -> None:
    def refuse(self: Path, target: Path) -> Path:
        raise PermissionError(f"{self} is in use")

    workspace = Workspace.create(tmp_path / "workspace", cleanup=True)
    (workspace.path / "draft.md").write_text("draft")
    monkeypatch.setattr(Path, "rename", refuse)

    await workspace.dispose()

    assert (workspace.path / "draft.md").read_text() == "draft"
    assert f"{workspace.path} is in use" in cleanup_log.text


async def test_a_workspace_already_gone_never_removes_a_new_one_at_its_path(
    tmp_path: Path,
) -> None:
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait)
    old = Workspace.create(tmp_path / "workspace", cleanup=True)
    old.path.rmdir()

    try:
        await asyncio.wait_for(old.dispose(), 1)
        new = Workspace.create(tmp_path / "workspace", cleanup=True)
        (new.path / "draft.md").write_text("draft")
    finally:
        release.set()
        await busy
        executor.shutdown(wait=True)

    assert (new.path / "draft.md").read_text() == "draft"

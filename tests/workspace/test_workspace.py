import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
    await asyncio.sleep(0)
    dispose.cancel()
    with pytest.raises(asyncio.CancelledError):
        await dispose
    release.set()
    await busy
    executor.shutdown(wait=True)

    assert not workspace.path.exists()

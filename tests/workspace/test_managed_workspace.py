from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncGenerator

import pytest

from tests.workspace.test_workspace_hydration import (
    FakeAttachments,
    FakeJobs,
    MemoryStorage,
)
from uipath.runtime import (
    ManagedWorkspace,
    UiPathExecuteOptions,
    UiPathRuntimeResult,
    UiPathRuntimeStatus,
    UiPathStreamOptions,
    Workspace,
    WorkspaceHydrator,
    WorkspaceRegistryStore,
    get_workspace_path,
)
from uipath.runtime.events import (
    UiPathRuntimeConversationMetaEvent,
    UiPathRuntimeEvent,
)
from uipath.runtime.schema import UiPathRuntimeSchema

JOB_KEY = str(uuid.uuid4())


class FakeServices:
    def __init__(self) -> None:
        self.attachments = FakeAttachments()
        self.jobs = FakeJobs()
        self.built = 0

    def __call__(self) -> FakeServices:
        self.built += 1
        return self


class ReportRuntime:
    """Writes or reads ``report.md`` in the managed workspace."""

    def __init__(
        self,
        *,
        write: str | None = None,
        status: UiPathRuntimeStatus = UiPathRuntimeStatus.SUCCESSFUL,
    ) -> None:
        self.write = write
        self.status = status
        self.workspace_path: Path | None = None

    async def execute(
        self,
        input: dict[str, Any] | None = None,
        options: UiPathExecuteOptions | None = None,
    ) -> UiPathRuntimeResult:
        self.workspace_path = get_workspace_path()
        report = self.workspace_path / "report.md"
        if self.write is not None:
            report.write_text(self.write)
        content = report.read_text() if report.exists() else None
        return UiPathRuntimeResult(status=self.status, output={"report": content})

    async def stream(
        self,
        input: dict[str, Any] | None = None,
        options: UiPathStreamOptions | None = None,
    ) -> AsyncGenerator[UiPathRuntimeEvent, None]:
        yield await self.execute(input, options)

    async def get_schema(self) -> UiPathRuntimeSchema:
        raise NotImplementedError

    async def dispose(self) -> None:
        pass


def _managed(
    services: FakeServices,
    storage: MemoryStorage,
    workspace: Workspace | None = None,
) -> ManagedWorkspace:
    return ManagedWorkspace(
        services=services,
        job_key=JOB_KEY,
        workspace=workspace,
        registry_store=WorkspaceRegistryStore(storage, "runtime-1"),
    )


@pytest.mark.asyncio
async def test_files_written_before_a_suspend_are_back_after_resume() -> None:
    services, storage = FakeServices(), MemoryStorage()

    suspended = _managed(services, storage).wrap(
        ReportRuntime(write="draft", status=UiPathRuntimeStatus.SUSPENDED)
    )
    await suspended.execute()
    await suspended.dispose()
    resumed = _managed(services, storage).wrap(ReportRuntime())
    result = await resumed.execute()
    await resumed.dispose()

    assert result.output == {"report": "draft"}
    assert [job for job, _ in services.jobs.links] == [uuid.UUID(JOB_KEY)]


@pytest.mark.asyncio
async def test_suspend_uploads_through_the_callers_hydrator() -> None:
    services = FakeServices()

    def custom_hydrator(**kwargs: Any) -> WorkspaceHydrator:
        return WorkspaceHydrator(**kwargs, attachment_prefix="custom")

    managed = ManagedWorkspace(
        services=services,
        job_key=JOB_KEY,
        registry_store=WorkspaceRegistryStore(MemoryStorage(), "runtime-1"),
        hydrator_type=custom_hydrator,
    )
    runtime = managed.wrap(
        ReportRuntime(write="draft", status=UiPathRuntimeStatus.SUSPENDED)
    )
    await runtime.execute()
    await runtime.dispose()

    assert [name for name, _ in services.attachments.files.values()] == [
        "custom~1report.md"
    ]
    assert [job for job, _ in services.jobs.links] == [uuid.UUID(JOB_KEY)]


@pytest.mark.asyncio
async def test_services_are_built_only_when_the_run_starts() -> None:
    services = FakeServices()

    runtime = _managed(services, MemoryStorage()).wrap(ReportRuntime())
    built_before_run = services.built
    await runtime.execute()
    await runtime.execute()

    assert built_before_run == 0
    assert services.built == 1


@pytest.mark.asyncio
async def test_conversation_and_hydration_wrappers_share_one_hydrator() -> None:
    services = FakeServices()
    managed = _managed(services, MemoryStorage())

    runtime = managed.wrap_conversational(managed.wrap(ReportRuntime(write="notes")))
    events = [event async for event in runtime.stream({"messages": []})]

    snapshots = [
        event.payload
        for event in events
        if isinstance(event, UiPathRuntimeConversationMetaEvent)
    ]
    assert [f["path"] for f in snapshots[0]["workspaceFiles"]] == ["report.md"]
    assert services.built == 1
    assert services.attachments.uploads == 1


@pytest.mark.asyncio
async def test_creates_and_removes_its_own_workspace() -> None:
    runtime = _managed(FakeServices(), MemoryStorage())
    wrapped = runtime.wrap(ReportRuntime())

    assert runtime.workspace.path.exists()
    await wrapped.dispose()
    assert not runtime.workspace.path.exists()


@pytest.mark.asyncio
async def test_keeps_a_workspace_owned_by_the_caller(tmp_path: Path) -> None:
    owned = Workspace(tmp_path / "owned", cleanup=False)
    owned.path.mkdir()
    inner = ReportRuntime(write="draft")

    wrapped = _managed(FakeServices(), MemoryStorage(), workspace=owned).wrap(inner)
    await wrapped.execute()
    await wrapped.dispose()

    assert inner.workspace_path == owned.path
    assert (owned.path / "report.md").read_text() == "draft"


class StoppedWhileClosingRuntime(ReportRuntime):
    async def dispose(self) -> None:
        raise asyncio.CancelledError()


def _locked(path: Path) -> None:
    raise PermissionError(f"{path} is in use")


@pytest.mark.asyncio
async def test_a_stop_while_closing_survives_a_failed_workspace_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "uipath.runtime.workspace.workspace.shutil", SimpleNamespace(rmtree=_locked)
    )
    workspace = Workspace.create(tmp_path / "workspace", cleanup=True)
    wrapped = _managed(FakeServices(), MemoryStorage(), workspace=workspace).wrap(
        StoppedWhileClosingRuntime()
    )

    with pytest.raises(asyncio.CancelledError):
        await wrapped.dispose()


class ClosableAttachments(FakeAttachments):
    def __init__(self) -> None:
        super().__init__()
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


class ClosableJobs(FakeJobs):
    def __init__(self) -> None:
        super().__init__()
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


class ClosableServices(FakeServices):
    def __init__(self) -> None:
        super().__init__()
        self.closable_attachments = ClosableAttachments()
        self.closable_jobs = ClosableJobs()
        self.attachments = self.closable_attachments
        self.jobs = self.closable_jobs

    @property
    def closed(self) -> tuple[int, int]:
        return self.closable_attachments.closed, self.closable_jobs.closed


@pytest.mark.asyncio
async def test_disposing_closes_the_services_the_workspace_built() -> None:
    services = ClosableServices()
    wrapped = _managed(services, MemoryStorage()).wrap(
        ReportRuntime(write="draft", status=UiPathRuntimeStatus.SUSPENDED)
    )

    await wrapped.execute()
    await wrapped.dispose()

    assert services.built == 1
    assert services.closed == (1, 1)


class FreshJobsServices:
    """Builds a new jobs service on every read, as ``UiPath.jobs`` does."""

    def __init__(self) -> None:
        self.closable_attachments = ClosableAttachments()
        self.built_jobs: list[ClosableJobs] = []

    def __call__(self) -> FreshJobsServices:
        return self

    @property
    def attachments(self) -> ClosableAttachments:
        return self.closable_attachments

    @property
    def jobs(self) -> ClosableJobs:
        built = ClosableJobs()
        self.built_jobs.append(built)
        return built


@pytest.mark.asyncio
async def test_disposing_closes_the_jobs_service_the_hydrator_used() -> None:
    services = FreshJobsServices()
    wrapped = ManagedWorkspace(
        services=services,
        job_key=JOB_KEY,
        registry_store=WorkspaceRegistryStore(MemoryStorage(), "runtime-1"),
    ).wrap(ReportRuntime(write="draft", status=UiPathRuntimeStatus.SUSPENDED))

    await wrapped.execute()
    await wrapped.dispose()

    assert [jobs.closed for jobs in services.built_jobs] == [1]
    assert services.closable_attachments.closed == 1


@pytest.mark.asyncio
async def test_disposing_before_a_run_builds_no_services() -> None:
    services = ClosableServices()
    wrapped = _managed(services, MemoryStorage()).wrap(ReportRuntime())

    await wrapped.dispose()

    assert services.built == 0
    assert services.closed == (0, 0)


@pytest.mark.asyncio
async def test_services_are_closed_when_a_stop_lands_while_closing() -> None:
    services = ClosableServices()
    wrapped = _managed(services, MemoryStorage()).wrap(StoppedWhileClosingRuntime())
    await wrapped.execute()

    with pytest.raises(asyncio.CancelledError):
        await wrapped.dispose()

    assert services.closed == (1, 1)


def test_hydration_needs_a_registry_store() -> None:
    managed = ManagedWorkspace(services=FakeServices(), job_key=JOB_KEY)

    with pytest.raises(ValueError, match="registry store"):
        managed.wrap(ReportRuntime())

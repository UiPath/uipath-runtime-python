"""Shared wiring that persists a runtime's workspace through job attachments."""

from typing import Callable, Protocol, runtime_checkable

from uipath.core.workspace import AttachmentsProtocol, JobsProtocol

from uipath.runtime.base import UiPathRuntimeProtocol
from uipath.runtime.workspace.conversational import ConversationalWorkspaceRuntime
from uipath.runtime.workspace.hydration import HydrationPolicy, HydrationRuntime
from uipath.runtime.workspace.hydrator import WorkspaceHydrator
from uipath.runtime.workspace.registry_store import WorkspaceRegistryStore
from uipath.runtime.workspace.workspace import Workspace


class WorkspaceServicesProtocol(Protocol):
    """Platform services the workspace hydrator talks to."""

    @property
    def attachments(self) -> AttachmentsProtocol:
        """Uploads and downloads workspace files."""
        ...

    @property
    def jobs(self) -> JobsProtocol:
        """Links uploaded files to the current job."""
        ...


@runtime_checkable
class _Closable(Protocol):
    async def aclose(self) -> None: ...


class ManagedWorkspace:
    """Builds the workspace wrappers for one runtime.

    The wrappers returned by :meth:`wrap` and :meth:`wrap_conversational` share
    one workspace, one hydrator and one registry store. The platform services
    are created on first use: :meth:`wrap` defers them to the first run, while
    :meth:`wrap_conversational` needs them when it is called.
    """

    def __init__(
        self,
        *,
        services: Callable[[], WorkspaceServicesProtocol],
        job_key: str | None,
        folder_key: str | None = None,
        workspace: Workspace | None = None,
        registry_store: WorkspaceRegistryStore | None = None,
        hydrator_type: Callable[..., WorkspaceHydrator] = WorkspaceHydrator,
    ) -> None:
        """Initialize the managed workspace.

        Args:
            services: Returns the attachments and jobs services. They belong to
                the workspace: the runtime returned by :meth:`wrap` closes them
                when it is disposed, if they have an ``aclose`` method.
            job_key: Job that uploaded files are linked to, or ``None`` outside a job.
            folder_key: Orchestrator folder of the attachments.
            workspace: Folder owned by the caller. When omitted, a temporary
                folder is created; disposing the runtime returned by :meth:`wrap`
                removes it, so call :meth:`wrap` once per instance.
            registry_store: Where the uploaded files are recorded. Required by
                :meth:`wrap`; optional for :meth:`wrap_conversational`.
            hydrator_type: Builds the hydrator, called once with the keyword
                arguments of :class:`WorkspaceHydrator`. Pass a subclass or a
                function to change which files are persisted.
        """
        self.workspace = workspace if workspace is not None else Workspace.create()
        self.registry_store = registry_store
        self._services = services
        self._job_key = job_key
        self._folder_key = folder_key
        self._hydrator_type = hydrator_type
        self._hydrator: WorkspaceHydrator | None = None
        self._built_services: tuple[AttachmentsProtocol, JobsProtocol] | None = None

    def hydrator(self) -> WorkspaceHydrator:
        """Return the shared hydrator, creating the platform services on first use."""
        if self._hydrator is None:
            services = self._services()
            attachments, jobs = services.attachments, services.jobs
            self._built_services = (attachments, jobs)
            self._hydrator = self._hydrator_type(
                workspace_path=self.workspace.path,
                attachments=attachments,
                jobs=jobs,
                current_job_key=self._job_key,
                folder_key=self._folder_key,
            )
        return self._hydrator

    def wrap(
        self,
        runtime: UiPathRuntimeProtocol,
        *,
        policy: HydrationPolicy = HydrationPolicy.SUSPEND_ONLY,
    ) -> HydrationRuntime:
        """Restore the workspace before each run and persist it according to policy."""
        if self.registry_store is None:
            raise ValueError("Workspace hydration needs a registry store")
        return HydrationRuntime(
            runtime,
            workspace=self.workspace,
            hydrator_factory=self.hydrator,
            registry_store=self.registry_store,
            policy=policy,
            on_dispose=self._close_services,
        )

    async def _close_services(self) -> None:
        built, self._built_services = self._built_services, None
        if built is None:
            return
        attachments, jobs = built
        try:
            if isinstance(attachments, _Closable):
                await attachments.aclose()
        finally:
            if isinstance(jobs, _Closable):
                await jobs.aclose()

    def wrap_conversational(
        self, runtime: UiPathRuntimeProtocol
    ) -> ConversationalWorkspaceRuntime:
        """Carry the workspace from one conversation exchange to the next.

        The returned runtime never removes the workspace folder. Without a
        caller-owned ``workspace``, also call :meth:`wrap`, whose runtime removes it.
        """
        return ConversationalWorkspaceRuntime(
            runtime,
            hydrator=self.hydrator(),
            registry_store=self.registry_store,
        )

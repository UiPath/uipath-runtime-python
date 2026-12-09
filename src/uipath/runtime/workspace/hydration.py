"""Runtime wrapper for workspace hydration."""

from enum import Enum
from typing import Any, AsyncGenerator, Awaitable, Callable, overload

from uipath.runtime.base import (
    UiPathExecuteOptions,
    UiPathRuntimeProtocol,
    UiPathStreamOptions,
)
from uipath.runtime.debug.breakpoint import UiPathBreakpointResult
from uipath.runtime.events import UiPathRuntimeEvent
from uipath.runtime.result import UiPathRuntimeResult, UiPathRuntimeStatus
from uipath.runtime.schema import UiPathRuntimeSchema
from uipath.runtime.workspace.context import (
    _bind_workspace_execution,
    _create_workspace_execution,
    _revoke_workspace_execution,
    _workspace_execution,
)
from uipath.runtime.workspace.hydrator import WorkspaceHydrator
from uipath.runtime.workspace.registry_store import WorkspaceRegistryStore
from uipath.runtime.workspace.workspace import Workspace


class HydrationPolicy(str, Enum):
    """Controls when workspace changes are persisted."""

    SUSPEND_ONLY = "suspend_only"
    SUSPEND_OR_SUCCESS = "suspend_or_success"
    ALWAYS = "always"


class HydrationRuntime:
    """Wraps a runtime with hydrate-before and dehydrate-after behavior.

    A debugger pause is not a suspend: when a call that asked for breakpoints
    returns a breakpoint result, nothing is persisted under any policy, and the
    next call skips hydration so edits made before the pause are kept.
    """

    @overload
    def __init__(
        self,
        delegate: UiPathRuntimeProtocol,
        *,
        workspace: Workspace,
        hydrator: WorkspaceHydrator,
        registry_store: WorkspaceRegistryStore,
        hydrator_factory: None = None,
        policy: HydrationPolicy = HydrationPolicy.SUSPEND_ONLY,
        on_dispose: Callable[[], Awaitable[None]] | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self,
        delegate: UiPathRuntimeProtocol,
        *,
        workspace: Workspace,
        hydrator: None = None,
        registry_store: WorkspaceRegistryStore,
        hydrator_factory: Callable[[], WorkspaceHydrator],
        policy: HydrationPolicy = HydrationPolicy.SUSPEND_ONLY,
        on_dispose: Callable[[], Awaitable[None]] | None = None,
    ) -> None: ...

    def __init__(
        self,
        delegate: UiPathRuntimeProtocol,
        *,
        workspace: Workspace,
        hydrator: WorkspaceHydrator | None = None,
        registry_store: WorkspaceRegistryStore,
        hydrator_factory: Callable[[], WorkspaceHydrator] | None = None,
        policy: HydrationPolicy = HydrationPolicy.SUSPEND_ONLY,
        on_dispose: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Initialize the hydration wrapper."""
        if (hydrator is None) == (hydrator_factory is None):
            raise ValueError("Provide exactly one of hydrator or hydrator_factory")

        self.delegate = delegate
        self.workspace = workspace
        self.hydrator = hydrator
        self._hydrator_factory = hydrator_factory
        self.registry_store = registry_store
        self.policy = policy
        self._on_dispose = on_dispose
        self._paused_at_breakpoint = False

    def _get_hydrator(self) -> WorkspaceHydrator:
        if self.hydrator is None:
            if self._hydrator_factory is None:  # pragma: no cover - constructor guard
                raise RuntimeError("Hydrator is not configured")
            self.hydrator = self._hydrator_factory()
        return self.hydrator

    async def execute(
        self,
        input: dict[str, Any] | None = None,
        options: UiPathExecuteOptions | None = None,
    ) -> UiPathRuntimeResult:
        """Hydrate, execute, then persist files according to policy."""
        with _workspace_execution(self.workspace.path):
            await self._hydrate()
            try:
                result = await self.delegate.execute(input, options=options)
            except Exception:
                if self.policy == HydrationPolicy.ALWAYS:
                    await self._persist()
                raise
            await self._dehydrate(result, options)
            return result

    async def stream(
        self,
        input: dict[str, Any] | None = None,
        options: UiPathStreamOptions | None = None,
    ) -> AsyncGenerator[UiPathRuntimeEvent, None]:
        """Hydrate, stream delegate events, then persist files according to policy."""
        execution = _create_workspace_execution(self.workspace.path)
        delegate_stream: AsyncGenerator[UiPathRuntimeEvent, None] | None = None
        final_result: UiPathRuntimeResult | None = None
        hydrated = False

        try:
            with _bind_workspace_execution(execution):
                await self._hydrate()
                hydrated = True
                delegate_stream = self.delegate.stream(input, options=options)

                event = await anext(delegate_stream, None)
            while event is not None:
                if isinstance(event, UiPathRuntimeResult):
                    final_result = event
                else:
                    yield event
                with _bind_workspace_execution(execution):
                    event = await anext(delegate_stream, None)
        except Exception:
            if self.policy == HydrationPolicy.ALWAYS and hydrated:
                with _bind_workspace_execution(execution):
                    await self._persist()
            raise
        else:
            if final_result is not None:
                with _bind_workspace_execution(execution):
                    await self._dehydrate(final_result, options)
        finally:
            try:
                if delegate_stream is not None:
                    with _bind_workspace_execution(execution):
                        await delegate_stream.aclose()
            finally:
                _revoke_workspace_execution(execution)

        if final_result is not None:
            yield final_result

    async def get_schema(self) -> UiPathRuntimeSchema:
        """Passthrough schema from delegate runtime."""
        return await self.delegate.get_schema()

    async def dispose(self) -> None:
        """Dispose the delegate and the workspace, then run ``on_dispose``."""
        try:
            await self.delegate.dispose()
        finally:
            try:
                await self.workspace.dispose()
            finally:
                if self._on_dispose is not None:
                    await self._on_dispose()

    async def _hydrate(self) -> None:
        if self._paused_at_breakpoint:
            self._paused_at_breakpoint = False
            return
        registry = await self.registry_store.load()
        hydrated = await self._get_hydrator().hydrate_from_registry(registry)
        if hydrated != registry:
            await self.registry_store.save(hydrated)

    async def _dehydrate(
        self, result: UiPathRuntimeResult, options: UiPathExecuteOptions | None
    ) -> None:
        if (
            isinstance(result, UiPathBreakpointResult)
            and options is not None
            and options.breakpoints
        ):
            self._paused_at_breakpoint = True
            return
        if self._should_dehydrate(result):
            await self._persist()

    async def _persist(self) -> None:
        registry = await self.registry_store.load()
        dehydrated = await self._get_hydrator().dehydrate(registry)
        await self.registry_store.save(dehydrated)

    def _should_dehydrate(self, result: UiPathRuntimeResult) -> bool:
        if self.policy == HydrationPolicy.ALWAYS:
            return True
        if result.status == UiPathRuntimeStatus.SUSPENDED:
            return True
        return (
            self.policy == HydrationPolicy.SUSPEND_OR_SUCCESS
            and result.status == UiPathRuntimeStatus.SUCCESSFUL
        )

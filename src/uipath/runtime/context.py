"""Context information passed throughout the runtime execution."""

import asyncio
import json
import logging
import os
from functools import cached_property
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator
from uipath.core.errors import UiPathFaultedTriggerError
from uipath.core.tracing import UiPathTraceManager

from uipath.runtime.errors import (
    UiPathBaseRuntimeError,
    UiPathErrorCategory,
    UiPathErrorCode,
    UiPathErrorContract,
    UiPathRuntimeError,
)
from uipath.runtime.logging._interceptor import UiPathRuntimeLogsInterceptor
from uipath.runtime.output_sinks import ResultSink, get_log_handler, get_result_sink
from uipath.runtime.result import UiPathRuntimeResult, UiPathRuntimeStatus
from uipath.runtime.stop import StopRequestedProbe, get_stop_requested_probe

logger = logging.getLogger(__name__)

OUTPUT_ARGUMENTS_SUFFIX = ".args"

_EXECUTION_SOURCE_BY_COMMAND: dict[str, str] = {
    "run": "runtime",
    "debug": "playground",
    "dev": "playground",
    "eval": "eval",
}

# Set on the jobs that are started for an evaluation, which run the debug command.
_ENV_EVAL_JOB = "UIPATH_EVAL_JOB"


class UiPathRuntimeContext(BaseModel):
    """Context information passed throughout the runtime execution."""

    entrypoint: str | None = None
    input: str | None = None
    resume: bool = False
    command: str | None = None
    execution_source: str | None = Field(
        None, description="Execution source derived from the command."
    )
    job_id: str | None = None
    conversation_id: str | None = Field(
        None, description="Conversation identifier for CAS"
    )
    exchange_id: str | None = Field(None, description="Exchange identifier for CAS")
    message_id: str | None = Field(None, description="Message identifier for CAS")
    end_exchange: bool = Field(
        True,
        description="Whether to emit the exchange end event for CAS",
    )
    conversational_outputs_enabled: bool = Field(
        False, description="Whether conversational agent output-generation is enabled."
    )
    conversational_user_id: str | None = Field(
        None,
        description="Conversation owner id for CAS (a real cloud user id or a synthetic user id)",
    )
    conversational_run_as_me: bool = Field(
        False,
        description="Whether the conversational agent job is running with RunAsMe: true.",
    )
    voice_mode: Literal["session", "maestro_flow"] | None = Field(
        None, description="Voice job type for CAS"
    )
    mcp_server_id: str | None = None
    mcp_server_slug: str | None = None
    tenant_id: str | None = None
    org_id: str | None = None
    folder_key: str | None = None
    process_key: str | None = None
    parent_operation_id: str | None = None
    config_path: str = "uipath.json"
    runtime_dir: str | None = Field(
        "__uipath", description="Directory for runtime files"
    )
    result_file: str = Field(
        "output.json", description="Filename for the result output"
    )
    result_file_path: str | None = Field(
        None,
        description=(
            "Full path override for the result file. "
            "When specified, takes priority over runtime_dir + result_file. "
            "If not specified, path is constructed from runtime_dir and result_file."
        ),
    )
    split_output_arguments: bool = Field(
        False,
        description=(
            "Write the output arguments to their own file alongside the result file, "
            "and carry an 'outputArgumentsFilePath' pointer in the result file "
            "instead of the inline 'output' value."
        ),
    )
    state_file: str = Field("state.db", description="Filename for the state database")
    state_file_path: str | None = Field(
        None,
        description=(
            "Full path override for the state file. "
            "When specified, takes priority over runtime_dir + state_file. "
            "If not specified, path is constructed from runtime_dir and state_file."
        ),
    )
    input_file: str | None = Field(None, description="Full path to the input JSON file")
    output_file: str | None = Field(
        None, description="Full path to the output JSON file"
    )
    trace_file: str | None = Field(None, description="Full path to the trace file")
    logs_file: str | None = Field(
        "execution.log", description="Filename for the logs file"
    )
    logs_min_level: str | None = Field("INFO", description="Minimum log level")
    result: UiPathRuntimeResult | None = None
    trace_manager: UiPathTraceManager | None = None
    keep_state_file: bool = Field(
        False, description="Prevents deletion of state file before running."
    )
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="allow")

    # Snapshot of the result sink taken at __enter__ and reused at __exit__, so the same sink that was
    # installed when the context started is the one that receives the result — even if the registry is
    # changed in between or __exit__ runs on a different event loop.
    _result_sink: ResultSink | None = PrivateAttr(default=None)
    _stop_requested_probe: StopRequestedProbe | None = PrivateAttr(default=None)

    def _apply_execution_source(self) -> None:
        """Derive execution_source from the command, if not already set.

        Only assigns a mapped value, so the field stays unset (absent under
        ``model_dump(exclude_unset=True)``) for unmapped commands, and an
        explicitly-provided value is never overwritten.
        """
        if self.execution_source is None and self.command is not None:
            source = _EXECUTION_SOURCE_BY_COMMAND.get(self.command)
            if source is not None:
                self.execution_source = source

    @model_validator(mode="after")
    def _derive_execution_source(self) -> "UiPathRuntimeContext":
        """Derive execution_source on the constructor path (e.g. dev/init).

        ``with_defaults`` mutates ``command`` via ``setattr`` after construction,
        so it re-applies the derivation itself.
        """
        self._apply_execution_source()
        return self

    @property
    def is_eval(self) -> bool:
        """Whether this run is an evaluation, so nobody is there to answer it.

        The job marker counts only for a debug job without a conversation, so it can't
        change a deployed agent or a chat that has a user waiting.
        """
        if self.command == "eval":
            return True
        if self.command != "debug" or self.conversation_id or self.exchange_id:
            return False
        return os.environ.get(_ENV_EVAL_JOB) == "true"

    def get_input(self) -> dict[str, Any] | None:
        """Get parsed input data.

        Priority:
        1. If input_file is specified, read and parse from file
        2. Otherwise, parse the input string

        Returns:
            Parsed input dictionary

        Raises:
            UiPathRuntimeError: If JSON is invalid or file not found
        """
        if self.input_file:
            return self._read_input_from_file(self.input_file)

        return self._parse_input_string(self.input)

    def _read_input_from_file(self, file_path: str) -> dict[str, Any]:
        """Read and parse input from JSON file."""
        path = Path(file_path)

        # Validate file extension
        if path.suffix != ".json":
            raise UiPathRuntimeError(
                code=UiPathErrorCode.INVALID_INPUT_FILE_EXTENSION,
                title="Invalid Input File Extension",
                detail=f"The provided input file must be in JSON format. Got: {path.suffix}",
                category=UiPathErrorCategory.USER,
            )

        # Check if file exists
        if not path.exists():
            raise UiPathRuntimeError(
                code=UiPathErrorCode.MISSING_INPUT_FILE,
                title="Input File Not Found",
                detail=f"The input file does not exist: {file_path}",
                category=UiPathErrorCategory.USER,
            )

        try:
            with open(path) as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            raise UiPathRuntimeError(
                code=UiPathErrorCode.INPUT_INVALID_JSON,
                title="Invalid JSON in Input File",
                detail=f"The input file contains invalid JSON: {e}",
                category=UiPathErrorCategory.USER,
            ) from e
        except Exception as e:
            raise UiPathRuntimeError(
                code=UiPathErrorCode.INPUT_INVALID_JSON,
                title="Failed to Read Input File",
                detail=f"Error reading input file: {e}",
                category=UiPathErrorCategory.SYSTEM,
            ) from e

    def _parse_input_string(self, input_str: str | None) -> dict[str, Any] | None:
        """Parse input from JSON string."""
        if not input_str or input_str.strip() == "":
            return None

        try:
            parsed = json.loads(input_str)

            # Ensure we return a dict
            if not isinstance(parsed, dict):
                raise UiPathRuntimeError(
                    code=UiPathErrorCode.INPUT_INVALID_JSON,
                    title="Invalid Input Type",
                    detail=f"Input must be a JSON object, got: {type(parsed).__name__}",
                    category=UiPathErrorCategory.USER,
                )

            return parsed

        except json.JSONDecodeError as e:
            raise UiPathRuntimeError(
                code=UiPathErrorCode.INPUT_INVALID_JSON,
                title="Invalid JSON Input",
                detail=f"The input data is not valid JSON: {e}",
                category=UiPathErrorCategory.USER,
            ) from e

    def __enter__(self):
        """Enter method called when entering the 'async with' block.

        Initializes and prepares the runtime contextual environment.

        Returns:
            The runtime context instance
        """
        # Snapshot both caller-installed sinks now, at context start. The log handler is consumed here;
        # the result sink is stashed for __exit__ so the two are read at the same moment (same context).
        log_handler = get_log_handler()
        self._result_sink = get_result_sink()
        self._stop_requested_probe = get_stop_requested_probe()

        self.logs_interceptor = UiPathRuntimeLogsInterceptor(
            min_level=self.logs_min_level,
            dir=self.runtime_dir,
            file=self.logs_file,
            job_id=self.job_id,
            log_handler=log_handler,
        )
        self.logs_interceptor.setup()

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Async exit method called when exiting the 'async with' block.

        Cleans up resources and handles any exceptions.

        Always writes output file regardless of whether execution was successful,
        suspended, or encountered an error.
        """
        try:
            if self.result is None:
                self.result = UiPathRuntimeResult()

            if exc_type and exc_val and self._stopped_on_request(exc_val):
                self.result.status = UiPathRuntimeStatus.STOPPED
                self.result.error = None
            elif exc_type and exc_val:
                # Create error info from exception
                match exc_val:
                    case UiPathFaultedTriggerError():
                        error_info = UiPathRuntimeError.from_resume_trigger_error(
                            exc_val
                        ).error_info
                    case UiPathBaseRuntimeError():
                        error_info = exc_val.error_info
                    case _:
                        # Generic error
                        error_info = UiPathErrorContract(
                            code=f"ERROR_{exc_type.__name__}",
                            title=f"Runtime error: {exc_type.__name__}",
                            detail=str(exc_val),
                            category=UiPathErrorCategory.UNKNOWN,
                        )

                self.result.status = UiPathRuntimeStatus.FAULTED
                self.result.error = error_info

            content = self.result.to_dict()

            # Read, not popped: output_file needs the arguments even when the split
            # does not run, and popping to re-insert would move "output" after
            # "status" in the envelope
            output_payload = content.get("output", {})

            # Gated on job_id like the envelope write below: the pointer only has a
            # reader when there is a job, so without one there is nothing to point at it
            if self.split_output_arguments and self.job_id:
                output_arguments_path = self.resolved_output_arguments_file_path
                os.makedirs(os.path.dirname(output_arguments_path), exist_ok=True)
                with open(output_arguments_path, "w") as f:
                    json.dump(output_payload, f, default=str)
                content.pop("output", None)
                content["outputArgumentsFilePath"] = output_arguments_path

            # Always write output file at runtime, except for inner runtimes
            # Inner runtimes have execution_id
            if self.job_id:
                with open(self.resolved_result_file_path, "w") as f:
                    json.dump(content, f, indent=2, default=str)

            # Write the execution output to file if requested
            if self.output_file:
                with open(self.output_file, "w") as f:
                    json.dump(output_payload, f, default=str)

            # Best-effort side channel: a sink failure must NOT reach the catch-all below, which would
            # rewrite the already-good output.json as FAULTED. Reuse the __enter__ snapshot, not a fresh
            # read, so the sink is the one that was installed when the context started.
            result_sink = self._result_sink
            if result_sink is not None and self.result.status in (
                UiPathRuntimeStatus.SUCCESSFUL,
                UiPathRuntimeStatus.FAULTED,
                UiPathRuntimeStatus.STOPPED,
            ):
                try:
                    self._deliver_result(result_sink, output_payload)
                except Exception:
                    logger.exception("Failed to deliver result to sink")

            # Don't suppress exceptions
            return False

        except Exception as e:
            logger.error(f"Error during runtime shutdown: {str(e)}")

            # Create a fallback error result if we fail during cleanup
            if not isinstance(e, UiPathRuntimeError):
                error_info = UiPathErrorContract(
                    code="RUNTIME_SHUTDOWN_ERROR",
                    title="Runtime shutdown failed",
                    detail=f"Error: {str(e)}",
                    category=UiPathErrorCategory.SYSTEM,
                )
            else:
                error_info = e.error_info

            # Last-ditch effort to write error output
            try:
                error_result = UiPathRuntimeResult(
                    status=UiPathRuntimeStatus.FAULTED, error=error_info
                )
                error_result_content = error_result.to_dict()
                if self.job_id:
                    with open(self.resolved_result_file_path, "w") as f:
                        json.dump(error_result_content, f, indent=2, default=str)
            except Exception as write_error:
                logger.error(f"Failed to write error output file: {str(write_error)}")
                raise

            # Re-raise as RuntimeError if it's not already a UiPathRuntimeError
            if not isinstance(e, UiPathRuntimeError):
                raise RuntimeError(
                    error_info.code,
                    error_info.title,
                    error_info.detail,
                    error_info.category,
                ) from e
            raise
        finally:
            # Restore original logging
            if hasattr(self, "logs_interceptor"):
                self.logs_interceptor.teardown()

    def _stopped_on_request(self, exc: BaseException) -> bool:
        """Whether the run ended in a cancellation its host confirms it asked for."""
        probe = self._stop_requested_probe
        if probe is None or not _raised_by_a_cancellation(exc):
            return False
        try:
            return bool(probe())
        except Exception:
            logger.exception(
                "Stop-requested probe failed; the run is reported as faulted"
            )
            return False

    def _deliver_result(self, sink: ResultSink, output_payload: Any) -> None:
        """Spill the output arguments to a file, then hand the result + that path to the sink."""
        args_path = self.resolved_output_arguments_file_path
        # Avoid re-spilling if split_output_arguments already wrote this file.
        if not (self.split_output_arguments and self.job_id):
            os.makedirs(os.path.dirname(args_path), exist_ok=True)
            with open(args_path, "w") as f:
                json.dump(output_payload, f, default=str)
        sink(self.result, args_path)

    @cached_property
    def resolved_result_file_path(self) -> str:
        """Get the full path to the result file."""
        # If full path is explicitly specified, use that
        if self.result_file_path:
            return self.result_file_path
        # Otherwise, construct from runtime_dir and result_file
        if self.runtime_dir and self.result_file:
            os.makedirs(self.runtime_dir, exist_ok=True)
            return os.path.join(self.runtime_dir, self.result_file)
        return os.path.join("__uipath", "output.json")

    @cached_property
    def resolved_output_arguments_file_path(self) -> str:
        """Get the full path to the output arguments file.

        Derived from the result file, not configured: the host cannot put the two
        in different places, and inserting the suffix before the extension keeps
        them distinct whatever the result file is called.
        """
        result_path = Path(os.path.abspath(self.resolved_result_file_path))
        return str(
            result_path.with_name(
                f"{result_path.stem}{OUTPUT_ARGUMENTS_SUFFIX}{result_path.suffix}"
            )
        )

    @cached_property
    def resolved_state_file_path(self) -> str:
        """Get the full path to the state file."""
        # If full path is explicitly specified, use that
        if self.state_file_path:
            return self.state_file_path
        # Otherwise, construct from runtime_dir and state_file
        if self.runtime_dir and self.state_file:
            os.makedirs(self.runtime_dir, exist_ok=True)
            return os.path.join(self.runtime_dir, self.state_file)
        return os.path.join("__uipath", "state.db")

    @classmethod
    def with_defaults(
        cls, config_path: str | None = None, **kwargs
    ) -> "UiPathRuntimeContext":
        """Construct a context with defaults, reading env vars and config file."""
        resolved_config_path = config_path or os.environ.get(
            "UIPATH_CONFIG_PATH", "uipath.json"
        )

        base = cls.from_config(resolved_config_path)
        base.config_path = resolved_config_path

        bool_map = {"true": True, "false": False}
        tracing_enabled = os.environ.get("UIPATH_TRACING_ENABLED", True)
        if isinstance(tracing_enabled, str) and tracing_enabled.lower() in bool_map:
            tracing_enabled = bool_map[tracing_enabled.lower()]

        # Apply defaults from env
        base.job_id = os.environ.get("UIPATH_JOB_KEY")
        base.logs_min_level = os.environ.get("LOG_LEVEL", "INFO")
        base.org_id = os.environ.get("UIPATH_ORGANIZATION_ID")
        base.tenant_id = os.environ.get("UIPATH_TENANT_ID")
        base.process_key = os.environ.get("UIPATH_PROCESS_UUID")
        base.folder_key = os.environ.get("UIPATH_FOLDER_KEY")

        # Override with kwargs
        for k, v in kwargs.items():
            setattr(base, k, v)

        # setattr does not re-run the validator, so derive explicitly.
        base._apply_execution_source()

        return base

    @classmethod
    def from_config(
        cls, config_path: str | None = None, **kwargs
    ) -> "UiPathRuntimeContext":
        """Load configuration from uipath.json file."""
        path = config_path or "uipath.json"
        config: dict[str, Any] = {}

        if os.path.exists(path):
            with open(path, "r") as f:
                config = json.load(f)

        instance = cls()

        mapping = {
            "dir": "runtime_dir",
            "outputFile": "result_file",  # we need this to maintain back-compat with serverless runtime
            "splitOutputArguments": "split_output_arguments",
            "stateFile": "state_file",
            "logsFile": "logs_file",
        }

        fps_mappings = {
            "conversationalService.conversationId": "conversation_id",
            "conversationalService.exchangeId": "exchange_id",
            "conversationalService.messageId": "message_id",
            "conversationalService.endExchange": "end_exchange",
            "conversationalService.enableOutputs": "conversational_outputs_enabled",
            "conversationalService.conversationalUserId": "conversational_user_id",
            "conversationalService.runAsMe": "conversational_run_as_me",
            "mcpServer.id": "mcp_server_id",
            "mcpServer.slug": "mcp_server_slug",
            "voice.mode": "voice_mode",
        }

        attributes_set = set()

        runtime_config = config.get("runtime", {})
        fps_config = config.get("fpsProperties", {})

        if runtime_config or fps_config:
            # Handle runtime mapping
            for config_key, attr_name in mapping.items():
                if config_key in runtime_config and hasattr(instance, attr_name):
                    attributes_set.add(attr_name)
                    setattr(instance, attr_name, runtime_config[config_key])

            # Handle InternalArguments
            internal_arguments = runtime_config.get("internalArguments", {})
            if internal_arguments and isinstance(internal_arguments, dict):
                parent_operation_id = internal_arguments.get("parentOperationId")
                if parent_operation_id:
                    attributes_set.add("parent_operation_id")
                    instance.parent_operation_id = parent_operation_id

            # Handle fpsProperties mapping
            for config_key, attr_name in fps_mappings.items():
                if config_key in fps_config and hasattr(instance, attr_name):
                    attributes_set.add(attr_name)
                    setattr(instance, attr_name, fps_config[config_key])

        for _, attr_name in mapping.items():
            if attr_name in kwargs and hasattr(instance, attr_name):
                if attr_name not in attributes_set:
                    setattr(instance, attr_name, kwargs[attr_name])

        return instance


def _raised_by_a_cancellation(
    exc: BaseException, _seen: frozenset[int] = frozenset()
) -> bool:
    """Whether ``exc`` is a CancelledError, or was raised while handling one or because of one.

    An error the run raised on its own while the stop was on its way is still a failure.
    """
    if id(exc) in _seen:
        return False
    seen = _seen | {id(exc)}
    if isinstance(exc, asyncio.CancelledError):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return all(_raised_by_a_cancellation(e, seen) for e in exc.exceptions)
    return any(
        _raised_by_a_cancellation(e, seen)
        for e in (exc.__cause__, exc.__context__)
        if e is not None
    )

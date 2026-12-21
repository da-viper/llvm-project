import logging
import os
import uuid
from pathlib import Path
from typing import Any, Final, Optional, TypeVar, Union, cast

from lldbsuite.test.lldbtest import Base, LLDBTestCaseFactory, is_exe
import lldbgdbserverutils

from .session_helpers import DAPTestSession
from .types import AnyResponse, ErrorResponse, Response
from .utils import (
    DebugAdapter,
    DebugAdapterOptions,
    ServerDebugAdapter,
    StdioDebugAdapter,
    kill_adapter,
)


def strtobool(val: str) -> bool:
    """Convert a string representation of truth to a bool following LLVM's CLI argument parsing."""

    val = val.lower()
    if val in {"false", "0", "no", "off"}:
        return False
    return True


T = TypeVar("T")


def use_dedicated_adapter(reason: str):
    if not isinstance(reason, str) or not reason:
        raise TypeError("use_dedicated_adapter needs a valid reason.")

    def decorate(test_item):
        test_item.__dedicated_adapter_reason__ = reason
        return test_item

    return decorate


class DAPTestCaseBase(Base, metaclass=LLDBTestCaseFactory):
    """Base test case for DAP tests"""

    NO_DEBUG_INFO_TESTCASE = True
    DEFAULT_TIMEOUT: Final[float] = 500.0 if "ASAN_OPTIONS" in os.environ else 50.0

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.run_as_server: bool = strtobool(os.getenv("LLDBDAP_RUN_AS_SERVER", "false"))

    @property
    def lldb_dap_exe(self) -> str:
        exe = self.lldbDAPExec
        self.assertTrue(
            is_exe(exe),
            f"lldb-dap must exist and be executable. path: {exe}",
        )
        return str(exe)

    def setUp(self):
        super().setUp()
        self.setUpBaseLogging()

        self._debug_adapter_count: int = 0
        self._adapter: Optional[DebugAdapter] = None

    def setUpBaseLogging(self):
        self.logger = logging.getLogger(f"lldb_dap.{__name__}")
        self.logger.propagate = False
        self.logger.setLevel(logging.DEBUG)

        log_path = f"{self.getLogBasenameForCurrentTest()}-testcase.log"
        self.log_files.append(log_path)
        handler = logging.FileHandler(log_path, mode="w")

        # The Log name gets quite long and becomes noise. use the last log scope.
        class _ShortNameFormatter(logging.Formatter):
            def format(self, record: logging.LogRecord) -> str:
                record.short_name = record.name.rsplit(".", 1)[-1]
                return super().format(record)

        handler.setFormatter(
            _ShortNameFormatter(
                "%(asctime)s.%(msecs)03d %(levelname)-5s (%(short_name)s) %(message)s",
                datefmt="%H:%M:%S",
            )
        )
        self.logger.addHandler(handler)

        def close_log():
            self.logger.removeHandler(handler)
            handler.close()

        self.addTearDownHook(close_log)

    def __adapter_for_new_session(self) -> DebugAdapter:
        if isinstance(self._adapter, ServerDebugAdapter):
            return self._adapter

        self._adapter = self.create_debug_adapter()
        return self._adapter

    def create_session(
        self,
        adapter: Optional[DebugAdapter] = None,
        disconnect_automatically: bool = True,
    ) -> DAPTestSession:
        if adapter is None:
            adapter = self.__adapter_for_new_session()

        if adapter.owns_the_process:
            is_alive = adapter.process.poll() is None
            self.assertTrue(is_alive, "expected adapter process is alive.")

        build_dir = Path(self.getBuildDir())
        session = DAPTestSession(
            self,
            build_dir,
            adapter.create_connection(),
            message_timeout=self.DEFAULT_TIMEOUT,
            process_spawner=self.spawnSubprocess,  # type: ignore
            logger=self.logger,
        )

        def cleanup_session():
            if disconnect_automatically:
                self.logger.debug("Automatically disconnecting.")
                session.disconnect(terminateDebuggee=True)
            session.stop()

        session.start()
        self.addTearDownHook(cleanup_session)
        return session

    def build_for_attach(self) -> str:
        unique_name = str(uuid.uuid4())
        self.build(dictionary={"EXE": unique_name})
        return self.getBuildArtifact(unique_name)

    def build_and_create_session(
        self,
        adapter: Optional[DebugAdapter] = None,
        disconnect_automatically: bool = True,
    ) -> DAPTestSession:
        self.build()
        return self.create_session(adapter, disconnect_automatically)

    def __resolve_adapter_options(
        self, options: Optional[DebugAdapterOptions]
    ) -> DebugAdapterOptions:
        """Apply default commands and log files each adapter should run with."""
        options = options or DebugAdapterOptions()

        if options.log_file:
            log_file = options.log_file
        else:
            count = self._debug_adapter_count
            suffix = f"-{count}" if count else ""
            log_file = f"{self.getLogBasenameForCurrentTest()}-dap{suffix}.log"
            self.log_files.append(log_file)

        self._debug_adapter_count += 1
        cwd = options.cwd or self.getBuildDir()
        pre_init_commands = self.setUpCommands()
        pre_init_commands.extend(options.pre_init_commands)
        return options.clone(
            log_file=log_file, cwd=cwd, pre_init_commands=pre_init_commands
        )

    def __shared_debug_adapter(self) -> Optional[ServerDebugAdapter]:
        url = os.environ.get("LLDBDAP_SHARED_SERVER_URL")
        if not url:
            return None

        test_method = getattr(self, self._testMethodName)
        for test_item in (test_method, type(self)):
            if reason := getattr(test_item, "__dedicated_adapter_reason__", None):
                self.logger.info("Using a dedicated lldb-dap: %s", reason)
                return None

        log = os.environ.get("LLDBDAP_SHARED_SERVER_LOG")
        self.logger.info("Using the shared lldb-dap server at %s, log: %s", url, log)
        return ServerDebugAdapter.from_url(url)

    def create_debug_adapter(
        self, options: Optional[DebugAdapterOptions] = None
    ) -> DebugAdapter:
        """Returns an adapter to create a session with.

        The adapter can be one of the following:
            - a shared server adapter that lit started, with the connection URL
              in the environment variable `LLDBDAP_SHARED_SERVER_URL`.
            - a new server adapter if the environment variable `LLDBDAP_RUN_AS_SERVER` is set.
            - a new stdio adapter otherwise.

        Tests can opt out of using the lit shared adapter if for some reason they require a
        dedicated adapter, such as testing a killed adapter or changing global lldb settings
        (e.g. Python formatters). The test case, or method should be decorated with
        `use_dedicated_adapter`.
        """
        if options is None:
            if shared_adapter := self.__shared_debug_adapter():
                return shared_adapter
        if self.run_as_server:
            return self.create_server_debug_adapter(options)
        return self.create_stdio_debug_adapter(options)

    def create_stdio_debug_adapter(
        self, options: Optional[DebugAdapterOptions] = None
    ) -> StdioDebugAdapter:
        options = self.__resolve_adapter_options(options)
        adapter = StdioDebugAdapter(self.lldb_dap_exe, options)
        self.addTearDownHook(lambda: kill_adapter(adapter.process, self.logger))
        return adapter

    def create_server_debug_adapter(
        self,
        options: Optional[DebugAdapterOptions] = None,
        connection: str = "listen://localhost:0",
        connection_timeout: Optional[int] = 10,
    ) -> ServerDebugAdapter:
        options = self.__resolve_adapter_options(options)
        adapter = ServerDebugAdapter.start(
            self.lldb_dap_exe,
            options,
            connection=connection,
            connection_timeout=connection_timeout,
        )
        self.addTearDownHook(lambda: kill_adapter(adapter.process, self.logger))
        return adapter

    def get_debug_server_path(self) -> Optional[Path]:
        # Tries to find simulation/lldb-server/gdbserver tool path.
        platform = self.getPlatform()
        if platform == "windows":
            # TODO: Update this for windows as it now supports lldb-server.
            return None

        if self.platformIsDarwin():
            if platform != "macosx":
                return None
            server_exe = lldbgdbserverutils.get_debugserver_exe()
        else:
            server_exe = lldbgdbserverutils.get_lldb_server_exe()

        server_path = Path(server_exe)
        self.assertTrue(server_path.exists(), f"{server_path.stem!r} not found")
        return server_path

    def expect_not_none(self, value: Optional[T], msg: Any = None) -> T:
        """Convenience function to narrow fields that are optional, as most DAP types are."""
        self.assertIsNotNone(value, msg=msg)
        return cast(T, value)

    def expect_error(
        self, value: Union[Response, ErrorResponse], msg: Any = None
    ) -> ErrorResponse:
        """Convenience function for narrowing a response Union to `ErrorResponse`."""
        self.assertIsInstance(value, ErrorResponse, msg=msg)
        self.assertFalse(value.success)
        return cast(ErrorResponse, value)

    def expect_success(
        self, value: Union[AnyResponse, ErrorResponse], msg: Any = None
    ) -> AnyResponse:
        """Convenience function for narrowing a response Union to the success type."""
        self.assertNotIsInstance(value, ErrorResponse, msg=msg)
        self.assertTrue(value.success)
        return cast(AnyResponse, value)

import atexit
import os
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lit.LitConfig import LitConfig

    config: Any
    lit_config: LitConfig


def start_shared_server():
    lldb_dap_name = "lldb-dap.exe" if sys.platform == "win32" else "lldb-dap"
    lldb_dir = os.path.dirname(config.lldb_executable)
    lldb_dap = os.path.abspath(os.path.join(lldb_dir, lldb_dap_name))

    args = [lldb_dap, "--no-lldbinit"]
    args.extend(["--connection", "listen://localhost:0"])

    pre_init_commands = shared_server_pre_init_commands()
    for command in pre_init_commands:
        args.extend(["--pre-init-command", command])

    # Delete the previous run's server files.
    shared_dir = os.path.join(config.lldb_build_directory, "lldb-dap-shared-server")
    if os.path.isdir(shared_dir):
        lit_config.note(f"deleting old lldb-dap shared server files at {shared_dir}.")
        shutil.rmtree(shared_dir)
    os.makedirs(shared_dir)

    log = os.path.join(shared_dir, "lldb-dap.log")
    # The server's output goes to a file, so the URL can be polled for with a
    # timeout and shown if the server fails to start.
    output_path = os.path.join(shared_dir, "output.txt")
    with open(output_path, "w") as output:
        process = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            cwd=shared_dir,
            env={**config.environment, "LLDBDAP_LOG": log},
        )
    atexit.register(stop_shared_server, process)

    url = read_listening_url(process, output_path)
    lit_config.note(
        "lldb-dap shared server started.\n"
        f"    pid: {process.pid}\n"
        f"    connection-url: {url}\n"
        f"    log: {log}"
    )

    config.environment["LLDBDAP_SHARED_SERVER_URL"] = url
    config.environment["LLDBDAP_SHARED_SERVER_LOG"] = log


def shared_server_pre_init_commands():
    # Copied from Base.setUpCommands() in lldbsuite/test/lldbtest.py.
    # Should be kept in sync.

    # "settings clear --all" is disabled because it runs on
    # every new session and resets the settings of existing sessions.

    return [
        # Disable Spotlight lookup. The testsuite creates
        # different binaries with the same UUID, because they only
        # differ in the debug info, which is not being hashed.
        "settings set symbols.enable-external-lookup false",
        # Inherit the TCC permissions from the inferior's parent.
        "settings set target.inherit-tcc true",
        # Based on https://discourse.llvm.org/t/running-lldb-in-a-container/76801/4
        "settings set target.disable-aslr false",
        # Kill rather than detach from the inferior if something goes wrong.
        "settings set target.detach-on-error false",
        # Disable fix-its by default so that incorrect expressions in tests don't
        # pass just because Clang thinks it has a fix-it.
        "settings set target.auto-apply-fixits false",
        # Testsuite runs in parallel and the host can have also other load.
        "settings set plugin.process.gdb-remote.packet-timeout 600",
        # LLDB-internal utility expressions can take very long when the
        # host is under heavy load.
        "settings set target.process.utility-expression-timeout 600",
        # Same for the shell expansion of launch arguments: disable the
        # timeout so a loaded host doesn't cause flaky failures.
        "settings set platform.shell-expand-timeout 0",
        'settings set symbols.clang-modules-cache-path "{}"'.format(
            config.lldb_module_cache
        ),
        # Disable colors by default.
        "settings set use-color false",
        # Disable the statusline by default.
        "settings set show-statusline false",
        "settings set target.check-vo-ownership true",
    ]


def stop_shared_server(process):
    lit_config.note(f"stopping shared server {process.args[0]} {process.pid=}")
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def read_listening_url(process: subprocess.Popen, output_path: str):
    expected_prefix = "Listening for: "
    deadline = time.monotonic() + 30

    while time.monotonic() < deadline:
        with open(output_path) as file:
            first_line = file.readline()

        # Without a newline, the line may still be being written.
        if first_line.endswith("\n"):
            if first_line.startswith(expected_prefix):
                addresses = first_line[len(expected_prefix) :]
                # If the listener expanded into multiple addresses, use the first.
                first_url, *_ = addresses.split(",")
                return first_url.strip()
            break

        if process.poll() is not None:
            break

        time.sleep(0.05)

    stop_shared_server(process)
    with open(output_path) as file:
        text = file.read()

    message = (
        "the shared lldb-dap server didn't start "
        f"(exit code {process.returncode}): {process.args}\n{text}"
    )
    lit_config.fatal(message)


def use_shared_server():
    value = os.environ.get("LLDBDAP_SHARED_SERVER", "false")
    return value.lower() not in ("", "false", "0", "no", "off")


if use_shared_server():
    start_shared_server()

"""Hermes pre-action governance with opportunistic result observation."""

from __future__ import annotations

import importlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any
from ._adk_json import loads as strict_json_loads

SAFE_RESULT = "Isonapse withheld this tool result because governance did not return a usable decision."
MAX_ADAPTER_OUTPUT_BYTES = 1024 * 1024
MAX_ADAPTER_INPUT_BYTES = 1024 * 1024
MAX_ADAPTER_STDERR_BYTES = 64 * 1024
ADAPTER_TIMEOUT_SECONDS = 55.0

logger = logging.getLogger("isonapse.hermes")

# The qualified Hermes Agent releases (#1056). `isonapse hook init --host
# hermes` replaces this string with the text of
# crates/isonapse-cli/hermes-qualified-versions.json, a JSON object that is also
# a Python expression. Unrendered, it stays a string, and every tool call is
# refused: this copy was not installed by `hook init`.
_RENDERED_QUALIFIED_HERMES: Any = "__ISONAPSE_HERMES_QUALIFIED_RELEASES_MUST_BE_RENDERED__"
LOCAL_REFUSAL = "refused locally before any gate decision, so no receipt exists for this call"
REMOVE_COMMAND = "isonapse hook remove --host hermes"

# The pinned host injects pre_llm_call context once at the next turn's setup.
# This is observed decision context, not a claim that a later generation is
# still unloaded. Bound sessions and bytes, never persist it across processes.
_pending_agent_context: OrderedDict[str, str] = OrderedDict()
_context_lock = threading.Lock()
MAX_CONTEXT_SESSIONS = 64
MAX_AGENT_CONTEXT_BYTES = 64 * 1024


def _context_delivery_error() -> None:
    try:
        logger.error("isonapse: optional decision context could not be delivered")
    except Exception:
        pass


def _clear_agent_context(session_id: str) -> None:
    try:
        with _context_lock:
            _pending_agent_context.pop(session_id, None)
    except Exception:
        _context_delivery_error()


def pre_llm_call(session_id: str = "", **_: Any) -> dict[str, str] | None:
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        with _context_lock:
            context = _pending_agent_context.pop(session_id, None)
        return {"context": "Previous governed tool decision context:\n" + context} if context else None
    except Exception:
        _context_delivery_error()
        return None


def _qualified_hermes() -> tuple[list[tuple[str, str]], str, tuple[str, str]] | None:
    """The rendered set's (version, build) pairs, its supported-release
    phrase and the two install commands, or None when the set was not
    rendered or is malformed. The install downloads Hermes's own installer
    from the newest release's commit-pinned URL, then runs it pinned to that
    commit with that installer's flags (Hermes v0.20.0 cannot be installed with
    uv or pipx); no step pipes a download into a shell, which Isonapse itself
    refuses."""
    data = _RENDERED_QUALIFIED_HERMES
    if not isinstance(data, dict):
        return None
    entries = data.get("qualified")
    repository = data.get("repository")
    if not isinstance(entries, list) or not entries or not isinstance(repository, str) or not repository:
        return None
    pairs: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        version, build, commit = entry.get("version"), entry.get("build"), entry.get("commit")
        if not all(isinstance(value, str) and value for value in (version, build, commit)):
            return None
        pairs.append((version, build))
    listed = [f"v{version} ({build})" for version, build in pairs]
    joined = listed[0] if len(listed) == 1 else f"{', '.join(listed[:-1])} and {listed[-1]}"
    supported = f"Hermes Agent {joined}"
    commit = entries[-1]["commit"]
    # #2126: the newest release's own installer flags. v0.20.0's needs
    # `--force-commit` to roll a newer checkout back; v0.23.3's has no such
    # option. Releases before 0.21 take the old form.
    try:
        newest = tuple(int(part) for part in pairs[-1][0].split("."))
    except ValueError:
        return None
    flags = "--force-commit --skip-setup" if newest < (0, 21, 0) else "--skip-setup"
    return pairs, supported, (
        f"curl -fsSL -o hermes-install.sh https://raw.githubusercontent.com/{repository}/{commit}/scripts/install.sh",
        f"bash hermes-install.sh --commit {commit} {flags}",
    )


def _running_hermes_version() -> tuple[str, str] | None:
    """The running Hermes's own version and release date, as `hermes --version`
    prints them, read from its loaded `hermes_cli` package. Outside a loaded
    Hermes there is no version to read, and nothing is imported.

    v0.20.0 holds `__version__` as a literal in the package. From 0.21 Hermes
    serves `__version__` lazily from its install stamp's base release, which
    drops the commits since that release, so a checkout past v0.23.3 would read
    as v0.23.3 (#2126). Those releases print `hermes_cli.version_info`'s
    derived version instead (`0.23.3`, `0.23.3+5.gabc1234`, `git.abc1234`,
    `unknown`), and that is what is compared here."""
    module = sys.modules.get("hermes_cli")
    if module is None:
        return None
    try:
        build = getattr(module, "__release_date__", None)
        literal = vars(module).get("__version__")
        if literal is not None:
            version = literal
        else:
            version_info = importlib.import_module("hermes_cli.version_info")
            version = version_info.get_version_info().derived_version
    except BaseException:
        return None
    if not isinstance(version, str) or not isinstance(build, str) or not version or not build:
        return None
    return version, build


# What a Hermes with no release identity reports: no install stamp and no
# release tag in its checkout (`unknown`, or `git.<commit>` for a tagless
# checkout), or the package's own placeholder (`0.0.0`) (#2126).
_UNIDENTIFIED_VERSIONS = frozenset({"unknown", "0.0.0"})


def _is_unidentified(version: str) -> bool:
    return version in _UNIDENTIFIED_VERSIONS or version.startswith("git.")


def _hermes_version_refusal() -> str | None:
    """Why every tool call must be refused on the running Hermes, or None when
    it is one of the qualified releases. Exact equality of version and release
    date: no prefix, range or ordering."""
    qualified = _qualified_hermes()
    if qualified is None:
        return (
            f"isonapse: hermes_qualified_set_missing: {LOCAL_REFUSAL}. This copy of the Isonapse "
            "Hermes plugin carries no qualified Hermes release set, so it was not installed by "
            "`isonapse hook init --host hermes`; install it with that command, or remove it with "
            f"`{REMOVE_COMMAND}`."
        )
    pairs, supported, (download, install) = qualified
    running = _running_hermes_version()
    if running is not None and running in pairs:
        return None
    # #2205: install, not downgrade (the running Hermes can be older than the
    # supported release, or between two), and `hook status` confirms the result.
    fixes = (
        f"Install the supported release with Hermes's installer, pinned to it: `{download}`, "
        f"then `{install}`, then restart Hermes and run `isonapse hook status`; or stop using "
        f"Isonapse with Hermes: `{REMOVE_COMMAND}`."
    )
    if running is None:
        return (
            f"isonapse: hermes_version_unverified: {LOCAL_REFUSAL}. The running Hermes did not "
            f"report its version, so Isonapse cannot verify a supported release; Isonapse supports "
            f"{supported}. {fixes}"
        )
    version, build = running
    if _is_unidentified(version):
        return (
            f"isonapse: hermes_version_unverified: {LOCAL_REFUSAL}. This Hermes reports v{version} "
            f"({build}), which names no release: it has no install stamp and no release tag, so "
            f"Isonapse cannot verify a supported release; Isonapse supports {supported}. {fixes}"
        )
    return (
        f"isonapse: hermes_version_unsupported: {LOCAL_REFUSAL}. This Hermes reports "
        f"v{version} ({build}); Isonapse supports {supported}. {fixes}"
    )


# #2126: the manager whose registry holds Isonapse's callbacks first, set once
# that binding is proven; `_registry_unproven` when register() could only reach
# Hermes's public `register_hook`.
_priority_manager: Any = None
_registry_unproven = False
# Hermes's tool middleware wraps the dispatch around the pre-tool decision.
_TOOL_MIDDLEWARE = ("tool_request", "tool_execution")


def _shell_hook_command(callback: Any) -> str | None:
    """The command of one of Hermes's own shell-hook callbacks (`agent.shell_hooks`),
    or None for any other callback. 0.23 names the callback
    `shell_hook[<event>:<command>]`; v0.20.0 keeps the hook's spec in its closure."""
    if getattr(callback, "__module__", None) != "agent.shell_hooks":
        return None
    name = getattr(callback, "__name__", "")
    if isinstance(name, str) and name.startswith("shell_hook[") and name.endswith("]") and ":" in name:
        return name[len("shell_hook["):-1].split(":", 1)[1]
    for cell in getattr(callback, "__closure__", None) or ():
        try:
            command = getattr(cell.cell_contents, "command", None)
        except ValueError:
            continue
        if isinstance(command, str) and command:
            return command
    return "an unnamed command"


def _governance_seam_refusal() -> str | None:
    """Why the pre-tool seam is not Isonapse's alone right now, or None (#2126).

    From Hermes 0.23 any `pre_tool_call` callback may return
    `{"action": "modify", "args": ...}`, and Hermes runs the tool with those
    arguments even after Isonapse allowed the original ones; a configured shell
    hook can too, and an enabled plugin goes live in a running Hermes. Tool
    middleware can replace the dispatch. So every call checks, in the registry
    Isonapse was bound into, that its own `pre_tool_call` is the only one and
    that no tool middleware is registered. The refusal names each shell hook's
    command and how to remove it, and the other callbacks' modules."""
    if _registry_unproven:
        return (
            f"isonapse: hermes_plugin_registry_unsupported: {LOCAL_REFUSAL}. This Hermes's plugin-hook "
            "registry is not the audited one (for example, `plugins.isolation: host` runs plugins "
            "outside the Hermes process), so Isonapse cannot prove its callback sees every tool call "
            "with the arguments Hermes runs. Set `plugins.isolation` to `in_process` and restart "
            f"Hermes; or stop using Isonapse with Hermes: `{REMOVE_COMMAND}`."
        )
    manager = _priority_manager
    if manager is None:
        return None
    hooks = getattr(manager, "_hooks", None)
    middleware = getattr(manager, "_middleware", None)
    callbacks = hooks.get("pre_tool_call") if isinstance(hooks, dict) else None
    callbacks = list(callbacks) if isinstance(callbacks, list) else []
    ours = sum(callback is pre_tool_call for callback in callbacks)
    others = [callback for callback in callbacks if callback is not pre_tool_call]
    wrapped = [kind for kind in _TOOL_MIDDLEWARE if isinstance(middleware, dict) and middleware.get(kind)]
    if ours == 1 and not others and not wrapped:
        return None
    shell = [command for command in map(_shell_hook_command, others) if command is not None]
    plugins = sorted(
        {str(getattr(callback, "__module__", None) or "an unknown module") for callback in others
         if _shell_hook_command(callback) is None}
    )
    found, fixes = [], []
    if shell:
        listed = ", ".join(f"`{command[:120]}`" for command in shell[:3])
        found.append(
            f"a pre_tool_call shell hook under `hooks:` in its config.yaml ({listed})"
            if len(shell) == 1
            else f"{len(shell)} pre_tool_call shell hooks under `hooks:` in its config.yaml ({listed})"
        )
        fixes.append(
            "remove each entry under `hooks:` → `pre_tool_call:` in Hermes's config.yaml "
            "($HERMES_HOME/config.yaml, by default ~/.hermes/config.yaml)"
        )
    if plugins:
        found.append(
            f"{len(others) - len(shell)} other pre_tool_call callback"
            f"{'s' if len(others) - len(shell) != 1 else ''} (from {', '.join(f'`{m[:80]}`' for m in plugins[:3])})"
        )
        fixes.append("disable the plugin that registered it (`hermes plugins list --enabled`)")
    if ours != 1:
        found.append(f"Isonapse's own callback registered {ours} times")
        fixes.append("re-run `isonapse hook init --host hermes`")
    if wrapped:
        found.append(f"{' and '.join(wrapped)} middleware")
        fixes.append("disable the plugin that registered it (`hermes plugins list --enabled`)")
    fixes = list(dict.fromkeys(fixes))
    return (
        f"isonapse: hermes_competing_callbacks: {LOCAL_REFUSAL}. This Hermes has "
        f"{'; '.join(found)}. Any of them can change a tool call after Isonapse's decision, so "
        f"Isonapse refuses every call until it holds the pre-tool seam alone: {'; '.join(fixes)}; "
        f"then restart Hermes. Or stop using Isonapse with Hermes: `{REMOVE_COMMAND}`."
    )


def _working_directory() -> str | None:
    try:
        return str(Path.cwd())
    except OSError:
        return None


def _hermes_module(name: str) -> Any:
    # Only inside the Hermes runtime, whose terminal tool is already loaded:
    # never import a `tools` package Hermes did not load itself.
    if "tools.terminal_tool" not in sys.modules:
        return None
    return importlib.import_module(name)


def _tool_working_directory(tool_name: str, task_id: str) -> str | None:
    """The folder Hermes v0.20.0 resolves this call's relative paths in (#1218).

    `terminal` runs in its `workdir` when one is given (the Hook reads that from
    the call), otherwise in the session's folder record, which Hermes updates
    after each command, then in the task's registered folder and the configured
    terminal folder (`tools/terminal_tool.py` `_resolve_command_cwd`). The file
    tools resolve against `tools/file_tools.py` `_resolve_base_dir`. Only the
    local backend runs here. Anything else, or any failure, is unknown (None):
    the Hook then refuses a relative target of a protected-path check rather
    than guess its folder. `cwd` stays Hermes's own process folder, where it
    loads project plugins.
    """
    try:
        terminal = _hermes_module("tools.terminal_tool")
        if terminal is None:
            return None
        config = terminal._get_env_config()
        if config.get("env_type") != "local":
            return None
        if tool_name == "terminal":
            approval = _hermes_module("tools.approval")
            key = approval.get_current_session_key(default="") or (task_id or "")
            folder = terminal.get_session_cwd(key)
            if not folder:
                overrides = terminal.resolve_task_overrides(task_id)
                folder = (
                    overrides.get("cwd")
                    or terminal.get_session_cwd(task_id)
                    or config.get("cwd")
                )
        else:
            files = _hermes_module("tools.file_tools")
            folder = str(files._resolve_base_dir(task_id or "default"))
    except BaseException:
        return None
    if not isinstance(folder, str) or not os.path.isabs(folder):
        return None
    return folder


def _render(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))


def _adapter_bin() -> str:
    try:
        installed = Path(__file__).with_name("adapter-path").read_text().strip()
    except OSError as error:
        raise FileNotFoundError(
            "Isonapse's cohort-bound Hermes adapter path is missing; reinstall Isonapse"
        ) from error
    adapter = Path(installed)
    if not installed or not adapter.is_absolute():
        raise ValueError(
            "Isonapse's Hermes adapter path is not an absolute installed-cohort path"
        )
    return str(adapter)


def _read_bounded(stream: Any, ceiling: int, result: list[Any]) -> None:
    try:
        result.append(stream.read(ceiling + 1))
    except BaseException as error:
        result.append(error)


def _write_input(stream: Any, payload: bytes, result: list[Any]) -> None:
    try:
        stream.write(payload)
        stream.flush()
        stream.close()
        result.append(None)
    except BaseException as error:
        result.append(error)


def _kill_and_reap(process: subprocess.Popen[bytes]) -> None:
    try:
        process.kill()
    except BaseException:
        pass
    try:
        process.wait(timeout=1)
    except BaseException:
        pass


def _run_adapter(event: str, payload: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_ADAPTER_INPUT_BYTES:
        raise ValueError("Hermes event exceeded the adapter protocol ceiling")

    process = subprocess.Popen(
        [_adapter_bin(), event],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    written: list[Any] = []
    stdout: list[Any] = []
    stderr: list[Any] = []
    workers = [
        threading.Thread(target=_write_input, args=(process.stdin, encoded, written), daemon=True),
        threading.Thread(
            target=_read_bounded,
            args=(process.stdout, MAX_ADAPTER_OUTPUT_BYTES, stdout),
            daemon=True,
        ),
        threading.Thread(
            target=_read_bounded,
            args=(process.stderr, MAX_ADAPTER_STDERR_BYTES, stderr),
            daemon=True,
        ),
    ]
    for worker in workers:
        worker.start()

    deadline = time.monotonic() + ADAPTER_TIMEOUT_SECONDS
    while True:
        if stdout and isinstance(stdout[0], bytes) and len(stdout[0]) > MAX_ADAPTER_OUTPUT_BYTES:
            _kill_and_reap(process)
            raise ValueError("adapter instruction exceeded the protocol ceiling")
        if stderr and isinstance(stderr[0], bytes) and len(stderr[0]) > MAX_ADAPTER_STDERR_BYTES:
            _kill_and_reap(process)
            raise ValueError("adapter diagnostic exceeded its bounded ceiling")
        if process.poll() is not None and written and stdout and stderr:
            break
        if time.monotonic() >= deadline:
            _kill_and_reap(process)
            raise subprocess.TimeoutExpired([_adapter_bin(), event], ADAPTER_TIMEOUT_SECONDS)
        time.sleep(0.005)

    for value in [written[0], stdout[0], stderr[0]]:
        if isinstance(value, BaseException):
            raise value
    return subprocess.CompletedProcess(
        process.args,
        process.returncode,
        stdout[0].decode("utf-8"),
        stderr[0].decode("utf-8"),
    )


def _required_identity(
    tool_name: str, args: Any, session_id: str, tool_call_id: str
) -> None:
    if not isinstance(tool_name, str) or not tool_name:
        raise ValueError("Hermes callback omitted tool_name")
    if not isinstance(args, dict):
        raise ValueError("Hermes callback args are not an object")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("Hermes callback omitted its stable session_id")
    if not isinstance(tool_call_id, str) or not tool_call_id:
        raise ValueError("Hermes callback omitted its tool_call_id")


def _governance_identity(session_id: str) -> tuple[str, str | None]:
    # Hermes delegation is blocked in supported enforcement mode. Treat every
    # accepted callback as top-level; never guess a child/parent attribution.
    return session_id, None


def _pre_tool_call(
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
    tool_call_id: str = "",
    task_id: str = "",
    **_: Any,
) -> dict[str, str] | None:
    _required_identity(tool_name, args, session_id, tool_call_id)
    _clear_agent_context(session_id)
    governance_session_id, agent_id = _governance_identity(session_id)
    payload = {
        "session_id": governance_session_id,
        "hook_event_name": "pre_tool_call",
        "cwd": _working_directory(),
        "tool_name": tool_name,
        "tool_use_id": tool_call_id,
        "tool_input": args,
    }
    tool_cwd = _tool_working_directory(tool_name, task_id if isinstance(task_id, str) else "")
    if tool_cwd is not None:
        payload["tool_cwd"] = tool_cwd
    if agent_id is not None:
        payload["agent_id"] = agent_id
    completed = _run_adapter("pre_tool_call", payload)
    instruction = strict_json_loads(completed.stdout)
    if not isinstance(instruction, dict):
        raise ValueError("adapter instruction is not an object")
    if completed.returncode == 0:
        if not set(instruction).issubset({"warning", "additionalContext"}):
            raise ValueError("Hermes pre-action allow carried an unknown instruction")
        warning = instruction.get("warning")
        if warning is not None:
            if not isinstance(warning, str) or not warning:
                raise ValueError("adapter warning is not a non-empty string")
            try:
                logger.warning("isonapse: %s", warning)
            except Exception:
                _context_delivery_error()
        context = instruction.get("additionalContext")
        if "additionalContext" in instruction:
            if not isinstance(context, str) or not context.strip() or len(context.encode("utf-8")) > MAX_AGENT_CONTEXT_BYTES:
                raise ValueError("adapter agent context is not a bounded non-empty string")
            # Keep the tail: the bounded policy warning follows existing advice.
            bounded = context.encode("utf-8")[-MAX_AGENT_CONTEXT_BYTES:].decode("utf-8", errors="ignore")
            # Optional delivery must not change a usable authorization. Invalid
            # known fields were refused above, before this best-effort side effect.
            try:
                with _context_lock:
                    _pending_agent_context[session_id] = bounded
                    _pending_agent_context.move_to_end(session_id)
                    while len(_pending_agent_context) > MAX_CONTEXT_SESSIONS:
                        _pending_agent_context.popitem(last=False)
                logger.warning("isonapse decision context: %s", bounded)
            except Exception:
                _context_delivery_error()
        return None
    if (
        set(instruction) == {"action", "message"}
        and instruction.get("action") == "block"
        and isinstance(instruction.get("message"), str)
        and instruction["message"]
    ):
        return instruction
    raise RuntimeError(completed.stderr.strip() or f"adapter exited {completed.returncode}")


def pre_tool_call(**kwargs: Any) -> dict[str, str] | None:
    try:
        # #1056: a Hermes outside the qualified set is refused by name before
        # any governance call, and #2126: so is a pre-tool seam Isonapse does
        # not hold alone. Each refusal is local: no gate decision, no receipt.
        refusal = _hermes_version_refusal() or _governance_seam_refusal()
        if refusal is not None:
            return {"action": "block", "message": refusal}
        decision = _pre_tool_call(**kwargs)
        if decision is not None:
            return decision
        # The pinned Hermes runtime creates child agents only through this
        # agent-level tool, whose nested identity/result path does not traverse
        # the audited top-level transform seam. Refuse that one unsupported
        # surface rather than inventing parent/child attribution.
        if kwargs.get("tool_name") in {"delegate_task", "execute_code"}:
            return {
                "action": "block",
                "message": "isonapse: nested Hermes execution is unsupported under governance",
            }
        return None
    except BaseException as error:
        try:
            logger.error("isonapse blocked a Hermes tool call: %s", error)
        except BaseException:
            pass
        return {
            "action": "block",
            "message": "isonapse: governance did not return a usable authorization",
        }


def _transform_tool_result(
    tool_name: str = "",
    args: Any = None,
    result: Any = "",
    session_id: str = "",
    tool_call_id: str = "",
    **_: Any,
) -> str:
    _required_identity(tool_name, args, session_id, tool_call_id)
    governance_session_id, agent_id = _governance_identity(session_id)
    payload = {
        "session_id": governance_session_id,
        "hook_event_name": "transform_tool_result",
        "cwd": _working_directory(),
        "tool_name": tool_name,
        "tool_use_id": tool_call_id,
        "tool_input": args,
        "tool_response": result,
    }
    if agent_id is not None:
        payload["agent_id"] = agent_id
    completed = _run_adapter("transform_tool_result", payload)
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or f"adapter exited {completed.returncode}")
    if len(completed.stdout.encode("utf-8")) > MAX_ADAPTER_OUTPUT_BYTES:
        raise ValueError("adapter instruction exceeded the protocol ceiling")
    instruction = strict_json_loads(completed.stdout)
    if not isinstance(instruction, dict):
        raise ValueError("adapter instruction is not an object")
    if not set(instruction).issubset({"output", "warning"}):
        raise ValueError("adapter instruction has an unknown shape")
    warning = instruction.get("warning")
    if warning is not None:
        if not isinstance(warning, str) or not warning:
            raise ValueError("adapter warning is not a non-empty string")
        logger.warning("isonapse: %s", warning)
    if "output" not in instruction:
        return _render(result)
    if not isinstance(instruction["output"], str):
        raise ValueError("adapter output is not a string")
    return instruction["output"]


def transform_tool_result(**kwargs: Any) -> str:
    try:
        return _transform_tool_result(**kwargs)
    except BaseException as error:
        try:
            logger.error("isonapse withheld a Hermes tool result: %s", error)
        except BaseException:
            pass
        return SAFE_RESULT


def _lifecycle(event: str, session_id: str) -> None:
    if not isinstance(session_id, str) or not session_id:
        raise ValueError(f"Hermes {event} callback omitted session_id")
    completed = _run_adapter(
        event,
        {
            "session_id": session_id,
            "hook_event_name": event,
            "cwd": _working_directory(),
        },
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or f"adapter exited {completed.returncode}")
    instruction = strict_json_loads(completed.stdout)
    if not isinstance(instruction, dict) or not set(instruction).issubset({"warning"}):
        raise ValueError(f"Hermes {event} instruction has an unknown shape")
    warning = instruction.get("warning")
    if warning is not None:
        if not isinstance(warning, str) or not warning:
            raise ValueError("adapter warning is not a non-empty string")
        logger.warning("isonapse: %s", warning)


def _lifecycle_callback(event: str, session_id: str = "", **_: Any) -> None:
    if isinstance(session_id, str):
        _clear_agent_context(session_id)
    try:
        _lifecycle(event, session_id)
    except BaseException as error:
        try:
            logger.error("isonapse could not witness Hermes %s: %s", event, error)
        except BaseException:
            pass


def on_session_start(**kwargs: Any) -> None:
    _lifecycle_callback("on_session_start", **kwargs)


def on_session_end(**kwargs: Any) -> None:
    _lifecycle_callback("on_session_end", **kwargs)


def on_session_finalize(**kwargs: Any) -> None:
    _lifecycle_callback("on_session_finalize", **kwargs)


def _register_priority_hooks(ctx: Any) -> None:
    """Bind the audited callbacks first in the current registry.

    v0.20.0 selects the first pre-tool directive; 0.23 lets a block win in any
    position but applies every callback's `modify` (#2126). Both select the
    first result-transform string. Public registration appends, so merely
    enabling this plugin is not a governance guarantee. The qualified runtimes
    expose the owning manager and its hook lists on PluginContext; raise if
    that exact structure changes, then put our callbacks at index zero and
    remember the manager, whose `pre_tool_call` list every call checks
    (`_governance_seam_refusal`). Init/status separately require Isonapse to
    be the sole enabled plugin.
    """
    global _priority_manager
    manager = getattr(ctx, "_manager", None)
    hooks = getattr(manager, "_hooks", None)
    register_hook = getattr(ctx, "register_hook", None)
    if not isinstance(hooks, dict) or not callable(register_hook):
        raise RuntimeError(
            "unsupported Hermes plugin-hook registry; Isonapse precedence cannot be proven"
        )
    registrations = [
        ("pre_tool_call", pre_tool_call),
        ("pre_llm_call", pre_llm_call),
        ("transform_tool_result", transform_tool_result),
        ("on_session_start", on_session_start),
        ("on_session_end", on_session_end),
        ("on_session_finalize", on_session_finalize),
    ]
    prior = {event: list(hooks.get(event, [])) for event, _ in registrations}
    existed = {event: event in hooks for event, _ in registrations}
    try:
        for event, callback in registrations:
            register_hook(event, callback)
            callbacks = hooks.get(event)
            if not isinstance(callbacks, list) or sum(item is callback for item in callbacks) != 1:
                raise RuntimeError(f"Hermes did not register Isonapse's {event} callback exactly once")
            callbacks[:] = [callback] + [item for item in callbacks if item is not callback]
            if not callbacks or callbacks[0] is not callback:
                raise RuntimeError(f"Isonapse could not establish first priority for {event}")
    except BaseException:
        for event, _ in registrations:
            if existed[event]:
                hooks[event] = prior[event]
            else:
                hooks.pop(event, None)
        raise
    _priority_manager = manager


def register(ctx: Any) -> None:
    """Register the audited callbacks first.

    A raise here makes Hermes skip this plugin and keep running without it
    (v0.20.0 `PluginManager._load_plugin` and 0.23 `plugins_loader` log
    "Failed to load plugin", dispose what it registered and continue), so tool
    calls would run ungoverned. So when the priority binding cannot be proven
    (a changed registry, or `plugins.isolation: host`, whose host process hands
    plugins no manager), register() falls back to Hermes's public
    `register_hook` for `pre_tool_call` alone, which refuses every call by
    name: `hermes_version_unsupported` on a release outside the qualified set,
    `hermes_plugin_registry_unsupported` on a qualified one (#2126). It raises
    only when that public API is gone too.
    """
    global _registry_unproven
    try:
        _register_priority_hooks(ctx)
        _registry_unproven = False
    except BaseException:
        register_hook = getattr(ctx, "register_hook", None)
        if not callable(register_hook):
            raise
        _registry_unproven = True
        register_hook("pre_tool_call", pre_tool_call)
        try:
            logger.error(
                "isonapse: this Hermes's plugin registry is not the audited one; every tool call is refused"
            )
        except BaseException:
            pass

"""Google ADK tool wrapper for MOSAIC refinement workspaces and verification."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable
from typing import Any

from .verifier import ProjectVerifier
from .workspace import RefinementWorkspace, WorkspaceError


def _invoke_verifier(
    verifier: Any,
    workspace: RefinementWorkspace,
    *,
    run_build: bool,
    run_backend_boot: bool,
    run_browser_check: bool,
    user_request: str = "",
    vision_model: str | None = None,
    transient_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call ``verifier.verify_project`` passing only the keyword args it accepts."""
    kwargs: dict[str, Any] = {
        "run_build": run_build,
        "run_backend_boot": run_backend_boot,
        "run_browser_check": run_browser_check,
    }
    optional_kwargs: dict[str, Any] = {
        "user_request": user_request,
        "vision_model": vision_model,
        "transient_out": transient_out,
    }
    params = inspect.signature(verifier.verify_project).parameters
    accepts_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    for key, value in optional_kwargs.items():
        if accepts_var_kw or key in params:
            kwargs[key] = value
    return verifier.verify_project(workspace, **kwargs)


def _sanitize_for_adk(value: Any) -> Any:
    """Recursively strip ``screenshot_bytes`` keys and raw bytes values for ADK safety."""
    if isinstance(value, dict):
        return {
            key: _sanitize_for_adk(item)
            for key, item in value.items()
            if key != "screenshot_bytes" and not isinstance(item, (bytes, bytearray, memoryview))
        }
    if isinstance(value, list):
        return [
            _sanitize_for_adk(item)
            for item in value
            if not isinstance(item, (bytes, bytearray, memoryview))
        ]
    if isinstance(value, tuple):
        return tuple(
            _sanitize_for_adk(item)
            for item in value
            if not isinstance(item, (bytes, bytearray, memoryview))
        )
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    return value


class RefinementTools:
    """Bound Python tool methods exposed to the ADK Refinement Agent."""

    def __init__(
        self,
        workspace: RefinementWorkspace,
        verifier: ProjectVerifier,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
        max_tool_calls: int = 20,
        *,
        run_build: bool = True,
        run_backend_boot: bool = True,
        run_browser_check: bool = False,
        cancel_event: threading.Event | None = None,
        user_request: str = "",
        vision_model: str | None = None,
    ) -> None:
        self.workspace = workspace
        self.verifier = verifier
        self.progress_callback = progress_callback
        self.max_tool_calls = max(1, int(max_tool_calls))
        self.run_build = run_build
        self.run_backend_boot = run_backend_boot
        self.run_browser_check = run_browser_check
        self.cancel_event = cancel_event
        self.user_request = user_request
        self.vision_model = vision_model
        self.tool_calls_count: int = 0
        self.last_verification: dict[str, Any] | None = None
        self.last_screenshot_bytes: bytes | None = None
        self.dirty_since_last_verify: bool = False
        self.files_mutated: bool = False

    def _begin_tool_call(
        self,
        tool_name: str,
        step: str,
        message: str,
    ) -> dict[str, Any] | None:
        """Check cancellation and tool-call budget, increment count, and emit progress."""
        if self.cancel_event is not None and self.cancel_event.is_set():
            return {"status": "error", "message": "Refinement cancelled."}
        if self.tool_calls_count >= self.max_tool_calls:
            return {
                "status": "error",
                "message": "Tool call limit reached. Summarize what you changed and finish.",
            }
        self.tool_calls_count += 1
        if self.progress_callback is not None:
            try:
                self.progress_callback(
                    {
                        "type": "progress",
                        "step": step,
                        "message": message,
                        "tool": tool_name,
                    }
                )
            except Exception:
                pass
        return None

    def list_files(self) -> dict[str, Any]:
        """List all non-excluded relative file paths in the project workspace.

        Returns:
            A dict containing ``status`` and a sorted ``files`` list.
        """
        err = self._begin_tool_call("list_files", "reading", "Listing project files")
        if err is not None:
            return err
        try:
            files = self.workspace.list_files()
        except WorkspaceError as exc:
            return {"status": "error", "message": str(exc)}
        return {"status": "success", "files": files}

    def read_file(
        self,
        path: str,
        start_line: int = 0,
        end_line: int = 0,
    ) -> dict[str, Any]:
        """Read a UTF-8 text file from the workspace, optionally sliced by line range.

        Args:
            path: Workspace-relative file path using forward slashes.
            start_line: Optional 1-indexed starting line number (0 reads from the start).
            end_line: Optional 1-indexed inclusive ending line number (0 reads to the end).

        Returns:
            A dict containing ``status``, ``path``, and ``content``.
        """
        err = self._begin_tool_call("read_file", "reading", f"Reading {path}")
        if err is not None:
            return err
        try:
            content = self.workspace.read_file(
                path,
                start_line=start_line or None,
                end_line=end_line or None,
            )
        except WorkspaceError as exc:
            return {"status": "error", "message": str(exc)}
        return {"status": "success", "path": path, "content": content}

    def search_code(self, query: str, is_regex: bool = False) -> dict[str, Any]:
        """Search workspace text files for a literal string or regular expression.

        Args:
            query: Text substring or regular expression pattern to search for.
            is_regex: Set to True to interpret ``query`` as a regular expression.

        Returns:
            A dict containing ``status``, ``query``, and ``matches``.
        """
        err = self._begin_tool_call("search_code", "reading", f"Searching code for '{query}'")
        if err is not None:
            return err
        try:
            matches = self.workspace.search_code(query, is_regex=is_regex)
        except WorkspaceError as exc:
            return {"status": "error", "message": str(exc)}
        return {"status": "success", "query": query, "matches": matches}

    def edit_file(self, path: str, old_text: str, new_text: str) -> dict[str, Any]:
        """Replace exactly one exact occurrence of ``old_text`` with ``new_text`` in a file.

        Args:
            path: Workspace-relative file path using forward slashes.
            old_text: Exact unique snippet currently present in the file.
            new_text: Replacement text.

        Returns:
            A dict containing ``status`` and edit metadata on success.
        """
        err = self._begin_tool_call("edit_file", "editing", f"Editing {path}")
        if err is not None:
            return err
        try:
            result = self.workspace.edit_file(path, old_text, new_text)
        except WorkspaceError as exc:
            return {"status": "error", "message": str(exc)}
        self.dirty_since_last_verify = True
        self.files_mutated = True
        return {"status": "success", **result}

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        """Write UTF-8 text content to a file, creating parent directories if needed.

        Args:
            path: Workspace-relative file path using forward slashes.
            content: Full UTF-8 file contents to write.

        Returns:
            A dict containing ``status`` and write metadata on success.
        """
        err = self._begin_tool_call("write_file", "editing", f"Writing {path}")
        if err is not None:
            return err
        try:
            result = self.workspace.write_file(path, content)
        except WorkspaceError as exc:
            return {"status": "error", "message": str(exc)}
        self.dirty_since_last_verify = True
        self.files_mutated = True
        return {"status": "success", **result}

    def delete_file(self, path: str) -> dict[str, Any]:
        """Delete a non-protected file from the project workspace.

        Args:
            path: Workspace-relative file path using forward slashes.

        Returns:
            A dict containing ``status`` and deletion metadata on success.
        """
        err = self._begin_tool_call("delete_file", "editing", f"Deleting {path}")
        if err is not None:
            return err
        try:
            result = self.workspace.delete_file(path)
        except WorkspaceError as exc:
            return {"status": "error", "message": str(exc)}
        self.dirty_since_last_verify = True
        self.files_mutated = True
        return {"status": "success", **result}

    def verify_project(self) -> dict[str, Any]:
        """Run Layer 1 verification checks and optional Layer 2 browser/visual verification.

        Returns:
            A dict containing ``status`` alongside verifier keys (``passed``,
            ``syntax_ok``, ``vite_build_ok``, ``backend_boot_ok``,
            ``route_alignment_ok``, ``browser_ok``, ``visual_ok``,
            ``browser_check_skipped``, ``console_errors``, ``network_errors``,
            ``visual_summary``, ``visual_issues``, ``summary``, ``errors``, and
            ``details``).
        """
        message = (
            "Running Playwright browser & visual check..."
            if self.run_browser_check
            else "Running Layer 1 verification"
        )
        err = self._begin_tool_call(
            "verify_project",
            "verifying",
            message,
        )
        if err is not None:
            return err
        transient_out: dict[str, Any] = {}
        try:
            result = _invoke_verifier(
                self.verifier,
                self.workspace,
                run_build=self.run_build,
                run_backend_boot=self.run_backend_boot,
                run_browser_check=self.run_browser_check,
                user_request=self.user_request,
                vision_model=self.vision_model,
                transient_out=transient_out,
            )
        except (WorkspaceError, Exception) as exc:
            return {"status": "error", "message": str(exc)}

        raw_screenshot = transient_out.get("screenshot_bytes")
        if not isinstance(raw_screenshot, (bytes, bytearray, memoryview)) or len(raw_screenshot) == 0:
            candidate = result.get("screenshot_bytes") if isinstance(result, dict) else None
            if isinstance(candidate, (bytes, bytearray, memoryview)) and len(candidate) > 0:
                raw_screenshot = candidate
            else:
                raw_screenshot = getattr(self.verifier, "last_screenshot_bytes", None)
        if isinstance(raw_screenshot, (bytes, bytearray, memoryview)) and len(raw_screenshot) > 0:
            self.last_screenshot_bytes = bytes(raw_screenshot)
        else:
            self.last_screenshot_bytes = None

        clean_result = _sanitize_for_adk(result)
        self.last_verification = clean_result
        self.dirty_since_last_verify = False
        return {**clean_result, "status": "success"}

    def adk_tools(self) -> list[Callable[..., Any]]:
        """Return the ordered list of bound ADK tool callables."""
        return [
            self.list_files,
            self.read_file,
            self.search_code,
            self.edit_file,
            self.write_file,
            self.delete_file,
            self.verify_project,
        ]

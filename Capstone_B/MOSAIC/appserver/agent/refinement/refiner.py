"""Refinement orchestration service powered by a Google ADK agent."""

from __future__ import annotations

import ast
import io
import json
import queue
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any

from google.genai import types

from agent.memory import DBconnection
from agent.tool_helpers.execution_readiness import (
    execution_readiness_score,
    run_execution_readiness_checks,
)
from agent.tool_helpers.js_syntax import check_js_syntax
from config import CONFIG

from .tools import RefinementTools, _invoke_verifier, _sanitize_for_adk
from .verifier import ProjectVerifier
from .workspace import RefinementWorkspace, WorkspaceError

MAX_HISTORY_TURNS = 50
MAX_OPL_CHARS = 20000
_DONE_SENTINEL = object()


def compute_static_evaluation(
    zip_bytes: bytes,
    graph_coverage_score: float | None = None,
) -> dict[str, Any]:
    """Compute syntax, execution-readiness, and overall scores for a project ZIP.

    Preserves the supplied ``graph_coverage_score`` without calling Gemini.
    """
    files: dict[str, str] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            for name in zf.namelist():
                if name.endswith("/"):
                    continue
                normalized = name.replace("\\", "/").lstrip("/")
                try:
                    files[normalized] = zf.read(name).decode("utf-8")
                except UnicodeDecodeError:
                    files[normalized] = ""
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError):
        return {
            "overall_score": (
                round(0.5 * float(graph_coverage_score), 2)
                if graph_coverage_score is not None
                else 0.0
            ),
            "graph_coverage_score": graph_coverage_score,
            "syntax_score": 0.0,
            "exec_score": 0.0,
        }

    syntax_results: list[bool] = []
    for path, source in sorted(files.items()):
        suffix = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if suffix == "py":
            try:
                ast.parse(source, filename=path)
                compile(source, path, "exec")
                is_valid = True
            except Exception:
                is_valid = False
        elif suffix == "json":
            try:
                json.loads(source)
                is_valid = True
            except Exception:
                is_valid = False
        elif suffix in {"js", "jsx"}:
            is_valid = check_js_syntax(source, path=path)
        else:
            continue
        syntax_results.append(is_valid)

    syntax_score = (
        round((sum(syntax_results) / len(syntax_results)) * 100, 2)
        if syntax_results
        else 0.0
    )

    execution_checks = run_execution_readiness_checks(files)
    execution_summary = execution_readiness_score(execution_checks)
    exec_score = float(execution_summary["executable_score"])

    if graph_coverage_score is not None:
        overall_score = round(
            0.5 * float(graph_coverage_score) + 0.5 * ((syntax_score + exec_score) / 2.0),
            2,
        )
    else:
        overall_score = round((syntax_score + exec_score) / 2.0, 2)

    return {
        "overall_score": overall_score,
        "graph_coverage_score": graph_coverage_score,
        "syntax_score": syntax_score,
        "exec_score": exec_score,
    }


def _format_verification_for_payload(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize a verifier result dict into the Section 3.3 response shape."""
    if not isinstance(raw, dict):
        return {
            "passed": False,
            "syntax_ok": False,
            "vite_build_ok": False,
            "backend_boot_ok": False,
            "route_alignment_ok": False,
            "browser_ok": True,
            "visual_ok": True,
            "browser_check_skipped": True,
            "console_errors": [],
            "network_errors": [],
            "visual_summary": "",
            "visual_issues": [],
            "summary": "Verification was not run.",
            "errors": ["Verification result unavailable."],
        }

    raw_errors = raw.get("errors")
    errors = [str(item) for item in raw_errors] if isinstance(raw_errors, list) else []
    return {
        "passed": bool(raw.get("passed", False)),
        "syntax_ok": bool(raw.get("syntax_ok", False)),
        "vite_build_ok": bool(raw.get("vite_build_ok", False)),
        "backend_boot_ok": bool(raw.get("backend_boot_ok", False)),
        "route_alignment_ok": bool(raw.get("route_alignment_ok", False)),
        "browser_ok": bool(raw.get("browser_ok", True)),
        "visual_ok": bool(raw.get("visual_ok", True)),
        "browser_check_skipped": bool(raw.get("browser_check_skipped", True)),
        "console_errors": (
            [str(item) for item in raw.get("console_errors", [])]
            if isinstance(raw.get("console_errors"), list)
            else []
        ),
        "network_errors": (
            [str(item) for item in raw.get("network_errors", [])]
            if isinstance(raw.get("network_errors"), list)
            else []
        ),
        "visual_summary": str(raw.get("visual_summary") or ""),
        "visual_issues": (
            [str(item) for item in raw.get("visual_issues", [])]
            if isinstance(raw.get("visual_issues"), list)
            else []
        ),
        "summary": str(raw.get("summary") or ""),
        "errors": errors,
    }


def _normalize_zip_filename(file_name: str) -> str:
    """Normalize a project filename so it always ends with ``.zip``."""
    name = (file_name or "").strip() or "generated_project"
    if not name.lower().endswith(".zip"):
        if "." in name:
            stem = name.rsplit(".", 1)[0]
            name = f"{stem}.zip" if stem else f"{name}.zip"
        else:
            name = f"{name}.zip"
    return name


def _extract_event_text(event: Any) -> str:
    """Extract non-thought text content from an ADK runner event."""
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None)
    if not parts:
        return ""
    chunks: list[str] = []
    for part in parts:
        if bool(getattr(part, "thought", False)):
            continue
        text = getattr(part, "text", None)
        if isinstance(text, str):
            chunks.append(text)
    return "".join(chunks).strip()


def _build_system_instruction() -> str:
    """Return the system instruction for the ADK Refinement Agent."""
    return (
        "You are an expert full-stack software engineer refining a generated MOSAIC "
        "web application inside an isolated temporary workspace.\n\n"
        "Follow these rules strictly:\n"
        "1. Inspect relevant files first using `list_files`, `read_file`, and `search_code`.\n"
        "2. Make minimal, surgical edits using `edit_file`. Use `write_file` only for new "
        "files or small complete replacements. Never rewrite unrelated working files or "
        "alter features the user did not ask to change.\n"
        "3. The OPL specification provided in the prompt is read-only domain context. "
        "Never attempt to modify it.\n"
        "4. Maintain full API route alignment between `frontend/src/service.js` and "
        "`backend/app.py`.\n"
        "5. ALWAYS call `verify_project()` after making edits. If `passed` is `False`, "
        "inspect the returned error details (`syntax_errors`, `build_output_tail`, "
        "`boot_log_tail`, `missing_routes`) as well as any Layer 2 browser/visual "
        "failures (`browser_ok`, `visual_ok`, `console_errors`, `network_errors`, "
        "`visual_summary`, `visual_issues`, stray `:5000` hardcoded URLs, and "
        "CSS/layout typos such as invalid React inline style keys), fix the root "
        "cause, and re-run `verify_project()` before replying.\n"
        "6. Finish with a concise plain-English summary stating what changed, which "
        "files were modified, and the final verification status."
    )


def _build_user_prompt(
    user_message: str,
    file_list: list[str],
    opl_data: str,
    history: list[dict[str, Any]],
    max_history_turns: int,
) -> str:
    """Build the refinement prompt containing workspace files, OPL, history, and request."""
    files_section = "\n".join(f"- {path}" for path in file_list) if file_list else "(none)"

    opl_text = opl_data or ""
    if len(opl_text) > MAX_OPL_CHARS:
        opl_text = (
            opl_text[:MAX_OPL_CHARS]
            + f"\n... [OPL specification truncated at {MAX_OPL_CHARS} characters]"
        )
    if not opl_text.strip():
        opl_text = "(no OPL specification available)"

    active_history = [
        item
        for item in (history or [])
        if isinstance(item, dict)
        and item.get("event_type") == "refine"
        and not item.get("reverted", False)
    ]
    recent_turns = active_history[-max_history_turns:] if max_history_turns > 0 else []

    if recent_turns:
        history_lines: list[str] = []
        for item in recent_turns:
            iteration = item.get("iteration", "?")
            u_msg = str(item.get("user_message") or "").strip()
            a_msg = str(item.get("assistant_message") or "").strip()
            changed = item.get("changed_files") or []
            history_lines.append(
                f'- Turn {iteration}: User: "{u_msg}" | Summary: "{a_msg}" | Files: {changed}'
            )
        history_section = "\n".join(history_lines)
    else:
        history_section = "(no previous refinement turns)"

    return (
        "## Current Workspace Files\n"
        f"{files_section}\n\n"
        "## Read-Only OPL Specification (Domain Context)\n"
        f"{opl_text}\n\n"
        "## Recent Refinement History\n"
        f"{history_section}\n\n"
        "## User Refinement Request\n"
        f"{user_message.strip()}"
    )


def _default_runner_factory(
    app_name: str,
    model: str,
    instruction: str,
    adk_tools: list[Callable[..., Any]],
) -> Any:
    """Create a Google ADK Agent and Runner backed by an in-memory session service."""
    from google.adk.agents import Agent
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService

    agent = Agent(
        name=app_name,
        model=model,
        instruction=instruction,
        tools=adk_tools,
    )
    return Runner(
        app_name=app_name,
        agent=agent,
        session_service=InMemorySessionService(),
        auto_create_session=True,
    )


class RefinementService:
    """Orchestrates agentic refinement turns over stored MOSAIC project ZIPs."""

    def __init__(
        self,
        db: DBconnection,
        verifier: ProjectVerifier | None = None,
        *,
        model: str | None = None,
        vision_model: str | None = None,
        app_name: str | None = None,
        max_tool_calls: int = 20,
        max_history_turns: int = MAX_HISTORY_TURNS,
        runner_factory: Callable[..., Any] | None = None,
        run_build: bool = True,
        run_backend_boot: bool = True,
    ) -> None:
        self.db = db
        self.verifier = verifier or ProjectVerifier()
        self.model = model or CONFIG["gemini"]["model"]
        self.vision_model = vision_model or CONFIG["gemini"].get("vision_model") or self.model
        self.app_name = app_name or f"{CONFIG['gemini']['app_name']}_refiner"
        self.max_tool_calls = max(1, int(max_tool_calls))
        self.max_history_turns = max(0, int(max_history_turns))
        self.runner_factory = runner_factory or _default_runner_factory
        self.run_build = run_build
        self.run_backend_boot = run_backend_boot

    def refine_stream(
        self,
        opl_id: str,
        user_id: str,
        user_message: str,
        *,
        on_zip_saved: Callable[[bytes, str], str] | None = None,
        run_browser_check: bool = False,
        model: str | None = None,
        vision_model: str | None = None,
        on_screenshot_captured: Callable[[bytes], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Run one refinement turn and yield structured progress/done/error events."""
        start_time = time.monotonic()
        effective_model = model or self.model
        effective_vision_model = vision_model or self.vision_model

        cleaned_message = (user_message or "").strip()
        if not cleaned_message:
            yield {"type": "error", "message": "Refinement message must not be empty."}
            return

        res = self.db.get_opl_doc_for_refinement(opl_id, user_id)
        if not isinstance(res, dict) or res.get("status") != "success":
            message = (
                res.get("message", "Failed to load project.")
                if isinstance(res, dict)
                else "Failed to load project."
            )
            yield {"type": "error", "message": message}
            return

        doc = res.get("data") or {}
        raw_zip = doc.get("generated_code")
        if not raw_zip:
            yield {"type": "error", "message": "No generated code found for this project."}
            return

        zip_bytes = bytes(raw_zip) if isinstance(raw_zip, (bytes, bytearray, memoryview)) else raw_zip
        filename = _normalize_zip_filename(doc.get("file_name") or "")

        event_queue: queue.Queue[Any] = queue.Queue()
        cancel_event = threading.Event()
        result_holder: dict[str, Any] = {"final_text": "", "error": None}
        workspace: RefinementWorkspace | None = None
        worker: threading.Thread | None = None

        try:
            workspace = RefinementWorkspace(zip_bytes)
            tools = RefinementTools(
                workspace,
                self.verifier,
                progress_callback=event_queue.put,
                max_tool_calls=self.max_tool_calls,
                run_build=self.run_build,
                run_backend_boot=self.run_backend_boot,
                run_browser_check=run_browser_check,
                cancel_event=cancel_event,
                user_request=cleaned_message,
                vision_model=effective_vision_model,
            )

            system_instruction = _build_system_instruction()
            user_prompt = _build_user_prompt(
                cleaned_message,
                workspace.list_files(),
                doc.get("opl_data") or "",
                doc.get("refinement_history") or [],
                self.max_history_turns,
            )

            def _worker() -> None:
                final_text = ""
                last_text = ""
                try:
                    runner = self.runner_factory(
                        app_name=self.app_name,
                        model=effective_model,
                        instruction=system_instruction,
                        adk_tools=tools.adk_tools(),
                    )
                    session_id = str(uuid.uuid4())
                    runner.session_service.create_session_sync(
                        app_name=self.app_name,
                        user_id=user_id,
                        session_id=session_id,
                        state={"opl_id": opl_id},
                    )
                    new_message = types.Content(
                        role="user",
                        parts=[types.Part(text=user_prompt)],
                    )
                    for event in runner.run(
                        user_id=user_id,
                        session_id=session_id,
                        new_message=new_message,
                    ):
                        if cancel_event.is_set():
                            break
                        text = _extract_event_text(event)
                        is_final_fn = getattr(event, "is_final_response", None)
                        is_final = bool(is_final_fn()) if callable(is_final_fn) else False
                        if text:
                            last_text = text
                            if is_final:
                                final_text = text
                    result_holder["final_text"] = final_text or last_text
                except Exception as exc:
                    result_holder["error"] = exc
                finally:
                    event_queue.put(_DONE_SENTINEL)

            worker = threading.Thread(target=_worker, daemon=True)
            worker.start()

            while True:
                item = event_queue.get()
                if item is _DONE_SENTINEL:
                    break
                yield item

            worker.join(timeout=5.0)

            if result_holder["error"] is not None:
                yield {"type": "error", "message": f"Refinement failed: {result_holder['error']}"}
                return

            if tools.last_verification is None or tools.dirty_since_last_verify:
                verify_msg = (
                    "Running Playwright browser & visual check..."
                    if run_browser_check
                    else "Running Layer 1 verification"
                )
                yield {
                    "type": "progress",
                    "step": "verifying",
                    "message": verify_msg,
                    "tool": "verify_project",
                }
                transient_out: dict[str, Any] = {}
                try:
                    raw_verification = _invoke_verifier(
                        self.verifier,
                        workspace,
                        run_build=self.run_build,
                        run_backend_boot=self.run_backend_boot,
                        run_browser_check=run_browser_check,
                        user_request=cleaned_message,
                        vision_model=effective_vision_model,
                        transient_out=transient_out,
                    )
                    raw_screenshot = transient_out.get("screenshot_bytes")
                    if (
                        not isinstance(raw_screenshot, (bytes, bytearray, memoryview))
                        or len(raw_screenshot) == 0
                    ):
                        candidate = (
                            raw_verification.get("screenshot_bytes")
                            if isinstance(raw_verification, dict)
                            else None
                        )
                        if (
                            isinstance(candidate, (bytes, bytearray, memoryview))
                            and len(candidate) > 0
                        ):
                            raw_screenshot = candidate
                        else:
                            raw_screenshot = getattr(self.verifier, "last_screenshot_bytes", None)
                    if (
                        isinstance(raw_screenshot, (bytes, bytearray, memoryview))
                        and len(raw_screenshot) > 0
                    ):
                        tools.last_screenshot_bytes = bytes(raw_screenshot)
                    else:
                        tools.last_screenshot_bytes = None
                    tools.last_verification = _sanitize_for_adk(raw_verification)
                except WorkspaceError:
                    raise
                except Exception as exc:
                    tools.last_screenshot_bytes = None
                    tools.last_verification = {
                        "passed": False,
                        "syntax_ok": False,
                        "vite_build_ok": False,
                        "backend_boot_ok": False,
                        "route_alignment_ok": False,
                        "summary": f"Verification error: {exc}",
                        "errors": [str(exc)],
                    }
                tools.dirty_since_last_verify = False

            verification = _format_verification_for_payload(tools.last_verification)

            yield {
                "type": "progress",
                "step": "packaging",
                "message": "Packaging refined project",
                "tool": "repackage_zip",
            }

            changed_files, diff_summary = workspace.compute_diff_summary()
            new_zip_bytes = workspace.repackage_zip()

            existing_eval = doc.get("evaluation")
            graph_coverage_score = (
                existing_eval.get("graph_coverage_score")
                if isinstance(existing_eval, dict)
                else None
            )
            evaluation = compute_static_evaluation(
                new_zip_bytes,
                graph_coverage_score=graph_coverage_score,
            )

            duration_seconds = round(time.monotonic() - start_time, 2)
            assistant_message = result_holder["final_text"] or (
                f"Updated {', '.join(changed_files)}."
                if changed_files
                else "Completed review with no file changes."
            )

            history_entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "user_message": cleaned_message,
                "assistant_message": assistant_message,
                "changed_files": changed_files,
                "diff_summary": diff_summary,
                "verification": verification,
                "duration_seconds": duration_seconds,
                "tool_calls_count": tools.tool_calls_count,
            }

            save_res = self.db.save_refinement_iteration(
                opl_id,
                user_id,
                new_zip_bytes,
                history_entry,
                evaluation=evaluation,
                screenshot_bytes=tools.last_screenshot_bytes,
            )
            if not isinstance(save_res, dict) or save_res.get("status") != "success":
                save_msg = (
                    save_res.get("message", "Failed to save refinement.")
                    if isinstance(save_res, dict)
                    else "Failed to save refinement."
                )
                yield {"type": "error", "message": save_msg}
                return

            saved = save_res["data"]
            download_id = on_zip_saved(new_zip_bytes, filename) if on_zip_saved is not None else None

            if tools.last_screenshot_bytes and on_screenshot_captured is not None:
                on_screenshot_captured(tools.last_screenshot_bytes)

            done_payload = {
                "type": "done",
                "iteration": saved["iteration"],
                "active_iteration": saved["active_iteration"],
                "refinement_iterations": saved["refinement_iterations"],
                "revert_count": saved["revert_count"],
                "can_revert": saved["can_revert"],
                "assistant_message": assistant_message,
                "changed_files": changed_files,
                "diff_summary": diff_summary,
                "verification": verification,
                "duration_seconds": duration_seconds,
                "tool_calls_count": tools.tool_calls_count,
                "download_id": download_id,
                "filename": filename,
                "evaluation": saved["evaluation"],
                "has_screenshot": bool(saved.get("has_screenshot", False)),
            }
            yield done_payload
        except WorkspaceError as exc:
            yield {"type": "error", "message": f"Workspace error: {exc}"}
        finally:
            cancel_event.set()
            if worker is not None and worker.is_alive():
                worker.join(timeout=10.0)
            if workspace is not None:
                workspace.cleanup()

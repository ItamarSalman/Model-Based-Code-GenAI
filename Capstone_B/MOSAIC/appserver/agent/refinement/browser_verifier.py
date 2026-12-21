"""Layer 2 headless browser verifier and Gemini Vision auditor for MOSAIC apps."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from config import CONFIG

from .verifier import (
    _FLASK_RUNNER_CODE,
    _attach_dir_link,
    _parse_boot_ready_payload,
    _read_text_safe,
    _subprocess_env,
    _terminate_process_tree,
)
from .workspace import (
    RefinementWorkspace,
    WorkspaceError,
    _is_link_or_junction,
    _unlink_reparse_point,
)

logger = logging.getLogger(__name__)

_MISSING_BROWSER_MARKERS = (
    "executable doesn't exist",
    "playwright install",
    "browser executable",
    "looks like playwright test or playwright was just installed",
    "download new browsers",
)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*([\s\S]*?)\s*```$", re.IGNORECASE)
_LOG_TAIL_LIMIT = 1500
_ROOT_CHECK_JS = """() => {
  const root = document.getElementById('root');
  if (!root) return { exists: false, childCount: 0, textLen: 0 };
  return {
    exists: true,
    childCount: root.children.length,
    textLen: (root.innerText || '').trim().length,
  };
}"""


def _import_sync_playwright() -> Any | None:
    """Lazily import ``playwright.sync_api.sync_playwright``, or return ``None``."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    return sync_playwright


def _is_missing_browser_error(exc: Exception) -> bool:
    """Return True if *exc* indicates Playwright browser binaries are not installed."""
    message = str(exc).lower()
    return any(marker in message for marker in _MISSING_BROWSER_MARKERS)


def _truncate(text: str, limit: int) -> str:
    """Truncate *text* to at most *limit* characters."""
    s = str(text)
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    return s[:limit]


def _cap_list(items: list[str], max_items: int = 20, max_len: int = 500) -> list[str]:
    """Return at most *max_items* non-empty strings, each truncated to *max_len* chars."""
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        result.append(_truncate(text, max_len))
        if len(result) >= max_items:
            break
    return result


def _is_favicon_url(url: str) -> bool:
    """Return True if *url* path (ignoring query/fragment) ends with ``/favicon.ico``."""
    if not url:
        return False
    try:
        parsed_path = urllib.parse.urlsplit(url).path
    except ValueError:
        parsed_path = url.split("?", 1)[0].split("#", 1)[0]
    return parsed_path.lower().endswith("/favicon.ico")


def _reserve_free_port(exclude: set[int]) -> int:
    """Find an available localhost TCP port not in *exclude*."""
    last_port = 0
    for _ in range(25):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        last_port = port
        if port not in exclude:
            return port
    raise RuntimeError(f"Could not reserve a free port outside {sorted(exclude)} (last={last_port}).")


def _strip_json_fences(raw_text: str) -> str:
    """Remove surrounding markdown code fences from JSON text if present."""
    stripped = raw_text.strip()
    match = _CODE_FENCE_RE.match(stripped)
    if match:
        return match.group(1).strip()
    return stripped


def _coerce_bool(value: Any, default: bool) -> bool:
    """Parse a JSON boolean defensively."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no", ""):
            return False
    return default


def _skipped_result(summary: str) -> dict[str, Any]:
    """Build the standardized skipped browser verification result dict."""
    return {
        "browser_ok": True,
        "visual_ok": True,
        "browser_check_skipped": True,
        "dom_empty": False,
        "console_errors": [],
        "page_errors": [],
        "network_errors": [],
        "visual_summary": summary,
        "visual_issues": [],
        "screenshot_bytes": None,
    }


def _redact_secret(text: str, secret: str | None) -> str:
    """Replace any accidental occurrence of *secret* in log messages."""
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def inspect_screenshot_with_gemini(
    png_bytes: bytes,
    user_request: str = "",
    *,
    console_errors: list[str] | None = None,
    network_errors: list[str] | None = None,
    page_errors: list[str] | None = None,
    browser_ok: bool = True,
    vision_model: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Audit a rendered PNG screenshot with Gemini Vision.

    Never raises; returns a safe fallback dict when unavailable or on error.
    """
    fallback: dict[str, Any] = {
        "visual_ok": bool(browser_ok),
        "matches_user_request": True,
        "visual_summary": "Vision audit unavailable.",
        "visual_issues": [],
    }

    if not png_bytes:
        logger.warning("Skipping Gemini Vision audit: screenshot bytes are empty.")
        return fallback

    gemini_cfg = CONFIG.get("gemini", {}) if isinstance(CONFIG, dict) else {}
    model_name = vision_model or gemini_cfg.get("vision_model") or gemini_cfg.get("model") or "gemini-2.5-pro"
    key = api_key or gemini_cfg.get("api_key")
    if not key:
        logger.warning("Skipping Gemini Vision audit: GEMINI_API_KEY is not configured.")
        return fallback

    capped_console = _cap_list(console_errors or [], max_items=10, max_len=250)
    capped_network = _cap_list(network_errors or [], max_items=10, max_len=250)
    capped_page = _cap_list(page_errors or [], max_items=10, max_len=250)
    trimmed_request = _truncate(user_request.strip(), 1500)

    prompt_parts = [
        "You are inspecting a full-page desktop screenshot (1280x800 viewport) of a generated web app.",
        "Evaluate layout quality, rendering completeness (blank screens, broken components, unreadable text, severe clipping/overlap), and consistency with the user request if provided.",
        f"Runtime summary: browser_ok={bool(browser_ok)}, console_errors={json.dumps(capped_console)}, network_errors={json.dumps(capped_network)}, page_errors={json.dumps(capped_page)}.",
    ]
    if trimmed_request:
        prompt_parts.append(f"User request: {trimmed_request}")
    prompt_parts.append(
        'Respond with STRICT JSON only matching this exact schema: '
        '{"visual_ok": bool, "matches_user_request": bool, "rendered_summary": str, "visual_issues": list[str]}.'
    )
    prompt = "\n".join(prompt_parts)

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=key)
        response = client.models.generate_content(
            model=model_name,
            contents=[
                types.Part.from_bytes(data=bytes(png_bytes), mime_type="image/png"),
                prompt,
            ],
            config=types.GenerateContentConfig(
                temperature=0.1,
                response_mime_type="application/json",
            ),
        )
        raw_text = getattr(response, "text", None)
        if not isinstance(raw_text, str) or not raw_text.strip():
            logger.warning("Gemini Vision audit returned an empty response.")
            return fallback

        cleaned_text = _strip_json_fences(raw_text)
        parsed = json.loads(cleaned_text)
        if not isinstance(parsed, dict):
            logger.warning("Gemini Vision audit returned non-object JSON payload.")
            return fallback
    except Exception as exc:
        logger.warning(
            "Gemini Vision audit failed (%s): %s",
            type(exc).__name__,
            _truncate(_redact_secret(str(exc), key), 300),
        )
        return fallback

    visual_ok = _coerce_bool(parsed.get("visual_ok"), bool(browser_ok))
    matches_user_request = _coerce_bool(parsed.get("matches_user_request"), True)

    raw_summary = parsed.get("rendered_summary")
    if not isinstance(raw_summary, str) or not raw_summary.strip():
        raw_summary = parsed.get("visual_summary")
    visual_summary = _truncate(raw_summary.strip(), 1000) if isinstance(raw_summary, str) else ""

    raw_issues = parsed.get("visual_issues")
    visual_issues = (
        _cap_list([str(item) for item in raw_issues], max_items=10, max_len=300)
        if isinstance(raw_issues, list)
        else []
    )

    if trimmed_request and matches_user_request is False:
        visual_ok = False
        if not visual_issues:
            visual_issues.append("Rendered UI does not appear to match the user request.")

    return {
        "visual_ok": visual_ok,
        "matches_user_request": matches_user_request,
        "visual_summary": visual_summary,
        "visual_issues": visual_issues,
    }


def _has_running_event_loop() -> bool:
    """Return True when the current thread already has a running asyncio loop."""
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


class BrowserVerifier:
    """Boot a MOSAIC workspace on ephemeral ports and inspect it with headless Chromium."""

    def __init__(
        self,
        *,
        vision_model: str | None = None,
        boot_timeout: int = 30,
        page_timeout_ms: int = 25000,
    ) -> None:
        self.vision_model = vision_model
        self.boot_timeout = boot_timeout
        self.page_timeout_ms = page_timeout_ms

    def verify_in_browser(
        self,
        workspace: RefinementWorkspace,
        user_request: str = "",
        *,
        node_modules_cache: Path | None = None,
        venv_python: Path | None = None,
        timeout_seconds: int = 30,
        vision_model: str | None = None,
        run_vision_audit: bool = True,
    ) -> dict[str, Any]:
        """Run headless Chromium verification and optional Gemini Vision audit.

        When called from a thread with an active asyncio event loop (such as
        inside Google ADK tool execution), dispatch to a clean worker thread so
        Playwright's Sync API does not raise an asyncio-loop error.
        """
        if _has_running_event_loop():
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="mosaic-playwright"
            ) as executor:
                return executor.submit(
                    self._verify_in_browser_impl,
                    workspace,
                    user_request,
                    node_modules_cache=node_modules_cache,
                    venv_python=venv_python,
                    timeout_seconds=timeout_seconds,
                    vision_model=vision_model,
                    run_vision_audit=run_vision_audit,
                ).result()
        return self._verify_in_browser_impl(
            workspace,
            user_request,
            node_modules_cache=node_modules_cache,
            venv_python=venv_python,
            timeout_seconds=timeout_seconds,
            vision_model=vision_model,
            run_vision_audit=run_vision_audit,
        )

    def _verify_in_browser_impl(
        self,
        workspace: RefinementWorkspace,
        user_request: str = "",
        *,
        node_modules_cache: Path | None = None,
        venv_python: Path | None = None,
        timeout_seconds: int = 30,
        vision_model: str | None = None,
        run_vision_audit: bool = True,
    ) -> dict[str, Any]:
        """Execute headless Chromium verification on the current thread."""
        sync_playwright = _import_sync_playwright()
        if sync_playwright is None:
            return _skipped_result("Browser verification skipped: Playwright is not installed.")

        console_errors: list[str] = []
        page_errors: list[str] = []
        network_errors: list[str] = []

        if workspace.root is None or not workspace.root.exists():
            page_errors.append("Workspace directory does not exist.")
            return {
                "browser_ok": False,
                "visual_ok": False,
                "browser_check_skipped": False,
                "dom_empty": True,
                "console_errors": [],
                "page_errors": _cap_list(page_errors),
                "network_errors": [],
                "visual_summary": "",
                "visual_issues": [],
                "screenshot_bytes": None,
            }

        backend_dir = workspace.root / "backend"
        app_path = backend_dir / "app.py"
        frontend_dir = workspace.root / "frontend"
        pkg_path = frontend_dir / "package.json"

        missing_errors: list[str] = []
        if not app_path.is_file():
            missing_errors.append("backend/app.py is missing.")
        if not pkg_path.is_file():
            missing_errors.append("frontend/package.json is missing.")
        if missing_errors:
            return {
                "browser_ok": False,
                "visual_ok": False,
                "browser_check_skipped": False,
                "dom_empty": True,
                "console_errors": [],
                "page_errors": _cap_list(missing_errors),
                "network_errors": [],
                "visual_summary": "",
                "visual_issues": [],
                "screenshot_bytes": None,
            }

        effective_boot_timeout = timeout_seconds if timeout_seconds and timeout_seconds > 0 else self.boot_timeout
        py_exe = Path(venv_python) if venv_python is not None else Path(sys.executable)
        npx_cmd = "npx.cmd" if os.name == "nt" else "npx"
        env = _subprocess_env()
        nm_link = frontend_dir / "node_modules"
        link_created = False

        flask_log_file = tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix="_flask.log")
        flask_log = Path(flask_log_file.name)
        vite_log_file = tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix="_vite.log")
        vite_log = Path(vite_log_file.name)
        flask_log_file_closed = False
        vite_log_file_closed = False

        flask_proc: subprocess.Popen[bytes] | None = None
        vite_proc: subprocess.Popen[bytes] | None = None
        pw: Any | None = None
        browser: Any | None = None
        context: Any | None = None
        page: Any | None = None

        popen_common: dict[str, Any] = {}
        if os.name == "nt":
            popen_common["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_common["start_new_session"] = True

        try:
            # 1) Boot Flask backend on an ephemeral port.
            try:
                flask_proc = subprocess.Popen(
                    [str(py_exe), "-u", "-c", _FLASK_RUNNER_CODE, str(app_path)],
                    cwd=str(backend_dir),
                    stdout=flask_log_file,
                    stderr=subprocess.STDOUT,
                    env=env,
                    **popen_common,
                )
            except OSError as exc:
                network_errors.append(f"Backend server failed to start: {exc}")
                return {
                    "browser_ok": False,
                    "visual_ok": False,
                    "browser_check_skipped": False,
                    "dom_empty": True,
                    "console_errors": [],
                    "page_errors": [],
                    "network_errors": _cap_list(network_errors),
                    "visual_summary": "",
                    "visual_issues": [],
                    "screenshot_bytes": None,
                }
            finally:
                flask_log_file.close()
                flask_log_file_closed = True

            ready_payload: dict[str, Any] | None = None
            flask_deadline = time.monotonic() + effective_boot_timeout
            while time.monotonic() < flask_deadline:
                ready_payload = _parse_boot_ready_payload(_read_text_safe(flask_log))
                if ready_payload is not None:
                    break
                if flask_proc.poll() is not None:
                    ready_payload = _parse_boot_ready_payload(_read_text_safe(flask_log))
                    break
                time.sleep(0.15)

            if ready_payload is None:
                tail = _read_text_safe(flask_log)[-_LOG_TAIL_LIMIT:].strip()
                if flask_proc.poll() is not None:
                    msg = f"Backend server exited early (code {flask_proc.returncode}) before becoming ready."
                else:
                    msg = f"Backend server did not become ready within {effective_boot_timeout}s."
                if tail:
                    msg = f"{msg} Log tail: {tail}"
                network_errors.append(msg)
                return {
                    "browser_ok": False,
                    "visual_ok": False,
                    "browser_check_skipped": False,
                    "dom_empty": True,
                    "console_errors": [],
                    "page_errors": [],
                    "network_errors": _cap_list(network_errors),
                    "visual_summary": "",
                    "visual_issues": [],
                    "screenshot_bytes": None,
                }

            backend_port = int(ready_payload["port"])

            # 2) Attach node_modules cache (if provided) and reserve frontend port.
            if node_modules_cache is not None and not nm_link.exists() and not _is_link_or_junction(nm_link):
                try:
                    _attach_dir_link(nm_link, Path(node_modules_cache), env)
                    link_created = True
                    workspace.register_external_link(nm_link)
                except OSError as exc:
                    network_errors.append(f"Failed to attach node_modules cache: {exc}")
                    return {
                        "browser_ok": False,
                        "visual_ok": False,
                        "browser_check_skipped": False,
                        "dom_empty": True,
                        "console_errors": [],
                        "page_errors": [],
                        "network_errors": _cap_list(network_errors),
                        "visual_summary": "",
                        "visual_issues": [],
                        "screenshot_bytes": None,
                    }

            frontend_port = _reserve_free_port({backend_port, 5000})
            vite_env = env.copy()
            vite_env["VITE_API_URL"] = f"http://127.0.0.1:{backend_port}"

            # 3) Boot Vite directly (never `npm run dev` to avoid predev `npm install`).
            try:
                vite_proc = subprocess.Popen(
                    [
                        npx_cmd,
                        "vite",
                        "--port",
                        str(frontend_port),
                        "--strictPort",
                        "--host",
                        "127.0.0.1",
                    ],
                    cwd=str(frontend_dir),
                    stdout=vite_log_file,
                    stderr=subprocess.STDOUT,
                    env=vite_env,
                    **popen_common,
                )
            except OSError as exc:
                network_errors.append(f"Vite dev server failed to start: {exc}")
                return {
                    "browser_ok": False,
                    "visual_ok": False,
                    "browser_check_skipped": False,
                    "dom_empty": True,
                    "console_errors": [],
                    "page_errors": [],
                    "network_errors": _cap_list(network_errors),
                    "visual_summary": "",
                    "visual_issues": [],
                    "screenshot_bytes": None,
                }
            finally:
                vite_log_file.close()
                vite_log_file_closed = True

            frontend_url = f"http://127.0.0.1:{frontend_port}/"
            loopback_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            vite_ready = False
            vite_deadline = time.monotonic() + effective_boot_timeout
            while time.monotonic() < vite_deadline:
                if vite_proc.poll() is not None:
                    break
                try:
                    with loopback_opener.open(frontend_url, timeout=2) as resp:
                        if 200 <= int(resp.status) < 500:
                            vite_ready = True
                            break
                except urllib.error.HTTPError as exc:
                    with exc:
                        if 200 <= int(exc.code) < 500:
                            vite_ready = True
                            break
                except (urllib.error.URLError, TimeoutError, OSError):
                    pass
                time.sleep(0.15)

            if not vite_ready:
                tail = _read_text_safe(vite_log)[-_LOG_TAIL_LIMIT:].strip()
                if vite_proc.poll() is not None:
                    msg = f"Vite dev server exited early (code {vite_proc.returncode}) before becoming ready."
                else:
                    msg = f"Vite dev server did not become ready within {effective_boot_timeout}s."
                if tail:
                    msg = f"{msg} Log tail: {tail}"
                network_errors.append(msg)
                return {
                    "browser_ok": False,
                    "visual_ok": False,
                    "browser_check_skipped": False,
                    "dom_empty": True,
                    "console_errors": [],
                    "page_errors": [],
                    "network_errors": _cap_list(network_errors),
                    "visual_summary": "",
                    "visual_issues": [],
                    "screenshot_bytes": None,
                }

            # 4) Launch headless Chromium and inspect the rendered page.
            try:
                pw = sync_playwright().start()
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:
                if _is_missing_browser_error(exc):
                    return _skipped_result(
                        "Browser verification skipped: Playwright Chromium is not installed."
                    )
                page_errors.append(f"Failed to launch headless Chromium: {exc}")
                return {
                    "browser_ok": False,
                    "visual_ok": False,
                    "browser_check_skipped": False,
                    "dom_empty": True,
                    "console_errors": [],
                    "page_errors": _cap_list(page_errors),
                    "network_errors": [],
                    "visual_summary": "",
                    "visual_issues": [],
                    "screenshot_bytes": None,
                }

            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()

            blocked_stray_urls: set[str] = set()

            if backend_port != 5000:
                def _handle_stray_5000(route: Any) -> None:
                    req = route.request
                    url = str(getattr(req, "url", "") or "")
                    method = str(getattr(req, "method", "GET") or "GET")
                    blocked_stray_urls.add(url)
                    network_errors.append(
                        f"Stray request to port 5000 ({method} {url}): frontend ignored VITE_API_URL."
                    )
                    route.abort("blockedbyclient")

                page.route("http://localhost:5000/**", _handle_stray_5000)
                page.route("http://127.0.0.1:5000/**", _handle_stray_5000)

            def _on_console(msg: Any) -> None:
                if getattr(msg, "type", None) != "error":
                    return
                text = str(getattr(msg, "text", "") or "")
                location = getattr(msg, "location", None)
                loc_url = location.get("url", "") if isinstance(location, dict) else ""
                if loc_url and _is_favicon_url(loc_url):
                    return
                if "favicon.ico" in text.lower():
                    return
                if loc_url and loc_url in blocked_stray_urls:
                    return
                console_errors.append(text)

            def _on_pageerror(err: Any) -> None:
                page_errors.append(str(err))

            def _on_requestfailed(req: Any) -> None:
                url = str(getattr(req, "url", "") or "")
                if _is_favicon_url(url) or url in blocked_stray_urls:
                    return
                method = str(getattr(req, "method", "GET") or "GET")
                failure = getattr(req, "failure", None)
                if isinstance(failure, dict):
                    reason = failure.get("errorText") or str(failure)
                else:
                    reason = str(failure) if failure else "request failed"
                network_errors.append(f"{method} {url} failed: {reason}")

            def _on_response(resp: Any) -> None:
                status = int(getattr(resp, "status", 0) or 0)
                if status < 400:
                    return
                url = str(getattr(resp, "url", "") or "")
                if status == 404 and _is_favicon_url(url):
                    return
                req = getattr(resp, "request", None)
                method = str(getattr(req, "method", "GET") or "GET") if req is not None else "GET"
                network_errors.append(f"HTTP {status} {method} {url}")

            page.on("console", _on_console)
            page.on("pageerror", _on_pageerror)
            page.on("requestfailed", _on_requestfailed)
            page.on("response", _on_response)

            try:
                page.goto(frontend_url, wait_until="networkidle", timeout=self.page_timeout_ms)
            except Exception as exc:
                if "timeout" in str(exc).lower():
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=5000)
                        page.wait_for_timeout(1500)
                    except Exception as fallback_exc:
                        page_errors.append(f"Page load fallback failed: {fallback_exc}")
                else:
                    page_errors.append(f"Page navigation failed: {exc}")

            dom_empty = True
            try:
                info = page.evaluate(_ROOT_CHECK_JS)
                if isinstance(info, dict):
                    dom_empty = (not info.get("exists")) or (
                        int(info.get("childCount") or 0) == 0
                        and int(info.get("textLen") or 0) == 0
                    )
            except Exception as exc:
                page_errors.append(f"DOM evaluation failed: {exc}")
                dom_empty = True

            screenshot_bytes: bytes | None = None
            try:
                raw_shot = page.screenshot(full_page=True, type="png")
                screenshot_bytes = bytes(raw_shot) if raw_shot is not None else None
            except Exception as exc:
                page_errors.append(f"Screenshot capture failed: {exc}")

            capped_console = _cap_list(console_errors, max_items=20, max_len=500)
            capped_page = _cap_list(page_errors, max_items=20, max_len=500)
            capped_network = _cap_list(network_errors, max_items=20, max_len=500)

            browser_ok = (
                (not dom_empty)
                and (not capped_page)
                and (not capped_console)
                and (not capped_network)
            )

            if run_vision_audit and screenshot_bytes:
                audit = inspect_screenshot_with_gemini(
                    screenshot_bytes,
                    user_request=user_request,
                    console_errors=capped_console,
                    network_errors=capped_network,
                    page_errors=capped_page,
                    browser_ok=browser_ok,
                    vision_model=vision_model or self.vision_model,
                )
                visual_ok = bool(audit["visual_ok"])
                visual_summary = str(audit["visual_summary"])
                visual_issues = list(audit["visual_issues"])
            else:
                visual_ok = browser_ok
                visual_summary = ""
                visual_issues = []

            return {
                "browser_ok": browser_ok,
                "visual_ok": visual_ok,
                "browser_check_skipped": False,
                "dom_empty": dom_empty,
                "console_errors": capped_console,
                "page_errors": capped_page,
                "network_errors": capped_network,
                "visual_summary": visual_summary,
                "visual_issues": visual_issues,
                "screenshot_bytes": screenshot_bytes,
            }
        finally:
            if not flask_log_file_closed:
                try:
                    flask_log_file.close()
                except Exception:
                    pass
            if not vite_log_file_closed:
                try:
                    vite_log_file.close()
                except Exception:
                    pass

            for obj, method_name in (
                (page, "close"),
                (context, "close"),
                (browser, "close"),
                (pw, "stop"),
            ):
                if obj is not None:
                    try:
                        getattr(obj, method_name)()
                    except Exception:
                        pass

            for proc in (vite_proc, flask_proc):
                if proc is not None:
                    try:
                        _terminate_process_tree(proc)
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=10)
                    except (subprocess.TimeoutExpired, OSError):
                        pass

            if link_created or _is_link_or_junction(nm_link):
                if _is_link_or_junction(nm_link):
                    try:
                        _unlink_reparse_point(nm_link)
                    except (OSError, WorkspaceError):
                        pass
            try:
                workspace.unlink_external_links()
            except (OSError, WorkspaceError):
                pass

            for log_path in (flask_log, vite_log):
                try:
                    log_path.unlink(missing_ok=True)
                except OSError:
                    pass

"""Layer 1 deterministic verifier for refined MOSAIC applications."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from agent.tool_helpers.js_syntax import check_js_syntax

from .workspace import (
    RefinementWorkspace,
    WorkspaceError,
    _is_link_or_junction,
    _unlink_reparse_point,
)

_BOOT_READY_PREFIX = "__REFINE_BOOT_READY__:"
_LOG_TAIL_LIMIT = 2000

_DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / ".refine_cache"

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(lock_key: str) -> threading.Lock:
    """Return a stable per-key ``threading.Lock`` keyed by resolved lock path."""
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[lock_key] = lock
        return lock


@contextlib.contextmanager
def _cache_key_lock(cache_dir: Path, lock_name: str, *, timeout: float) -> Iterator[None]:
    """Serialize concurrent thread and process access to a single cache entry."""
    lock_path = cache_dir / ".locks" / f"{lock_name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_key = os.path.normcase(os.path.abspath(lock_path))
    t_lock = _get_thread_lock(lock_key)

    deadline = time.monotonic() + max(timeout, 0.0)
    remaining = max(deadline - time.monotonic(), 0.0)
    if not t_lock.acquire(timeout=remaining):
        raise TimeoutError(f"Timed out waiting for cache lock '{lock_name}' after {timeout:.1f}s.")

    fh = None
    file_locked = False
    try:
        fh = open(lock_path, "a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()

        while True:
            try:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                file_locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for file lock '{lock_name}' after {timeout:.1f}s."
                    )
                time.sleep(0.05)

        yield
    finally:
        if fh is not None:
            if file_locked:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass
        t_lock.release()


def _write_ready_marker(ready_marker: Path) -> None:
    """Atomically write the cache entry ``.ready`` marker file."""
    tmp_marker = ready_marker.with_suffix(".ready.tmp")
    tmp_marker.write_text("ok\n", encoding="utf-8")
    os.replace(tmp_marker, ready_marker)

_FLASK_RUNNER_CODE = r"""
import importlib.util
import json
import os
import sys

def _find_flask_app(mod, flask_cls):
    candidate = getattr(mod, "app", None)
    if isinstance(candidate, flask_cls):
        return candidate
    for val in vars(mod).values():
        if isinstance(val, flask_cls):
            return val
    factory = getattr(mod, "create_app", None)
    if callable(factory):
        created = factory()
        if isinstance(created, flask_cls):
            return created
    return None

def main():
    app_path = os.path.abspath(sys.argv[1])
    app_dir = os.path.dirname(app_path)
    sys.path.insert(0, app_dir)

    from flask import Flask
    from werkzeug.serving import make_server

    spec = importlib.util.spec_from_file_location("mosaic_verified_app", app_path)
    if spec is None or spec.loader is None:
        print("Failed to create import spec for backend app.", file=sys.stderr, flush=True)
        sys.exit(2)

    mod = importlib.util.module_from_spec(spec)
    sys.modules["mosaic_verified_app"] = mod
    spec.loader.exec_module(mod)

    flask_app = _find_flask_app(mod, Flask)
    if flask_app is None:
        print("Could not locate a Flask application instance in backend/app.py.", file=sys.stderr, flush=True)
        sys.exit(2)

    routes = []
    for rule in flask_app.url_map.iter_rules():
        if rule.endpoint == "static" or rule.rule.startswith("/static/"):
            continue
        methods = sorted(
            m for m in (rule.methods or set()) if m not in ("HEAD", "OPTIONS")
        )
        routes.append(
            {
                "rule": rule.rule,
                "methods": methods,
                "has_params": bool(rule.arguments),
            }
        )

    server = make_server("127.0.0.1", 0, flask_app, threaded=True)
    port = server.server_port
    print("__REFINE_BOOT_READY__:" + json.dumps({"port": port, "routes": routes}), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()

if __name__ == "__main__":
    main()
"""

# Matches JS comments while preserving single/double/template string literals.
_JS_TOKEN_RE = re.compile(
    r"""
    (?P<string>
        '(?:\\.|[^'\\])*'
        | "(?:\\.|[^"\\])*"
        | `(?:\\.|[^`\\])*`
    )
    | (?P<comment>
        //[^\n]*
        | /\*[\s\S]*?\*/
    )
    """,
    re.VERBOSE,
)

_HTTP_METHOD_CALL_RE = re.compile(
    r"""
    \.\s*(?P<method>get|post|put|delete|patch)\s*
    \(\s*(?P<quote>['"`])(?P<url>(?:\\.|(?!\2).)*?)\2
    (?P<after>\s*\+\s*[^'"`,)\s]+)?
    """,
    re.IGNORECASE | re.VERBOSE,
)

_FETCH_CALL_RE = re.compile(
    r"""
    \bfetch\s*\(\s*(?P<quote>['"`])(?P<url>(?:\\.|(?!\1).)*?)\1
    (?P<after>\s*\+\s*[^'"`,)\s]+)?
    """,
    re.VERBOSE,
)

_REQUEST_CALL_RE = re.compile(r"\.\s*request\s*\(\s*\{", re.IGNORECASE)

_OBJ_METHOD_RE = re.compile(
    r"""\bmethod\s*:\s*(?P<quote>['"`])(?P<method>GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\1""",
    re.IGNORECASE,
)

_OBJ_URL_RE = re.compile(
    r"""\burl\s*:\s*(?P<quote>['"`])(?P<url>(?:\\.|(?!\1).)*?)\1""",
    re.IGNORECASE,
)

_LEADING_BASE_EXPR_RE = re.compile(
    r"""^\$\{\s*(?:
        import\.meta\.env\.[A-Za-z_][A-Za-z0-9_]*
        | [A-Za-z_][A-Za-z0-9_]*(?:API|BASE|URL|ORIGIN|HOST|ENDPOINT|SERVER)[A-Za-z0-9_]*
        | (?:API|BASE|URL|ORIGIN|HOST|ENDPOINT|SERVER)[A-Za-z0-9_]*
    )\s*\}""",
    re.VERBOSE | re.IGNORECASE,
)

_HTTP_ORIGIN_RE = re.compile(r"^https?://(?P<host>[^/:?#]+)(?::\d+)?(?P<rest>/.*)?$", re.IGNORECASE)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "[::1]"})
_TEMPLATE_EXPR_RE = re.compile(r"\$\{[^}]*\}")
_FLASK_CONVERTER_RE = re.compile(r"<(?:[a-zA-Z_][a-zA-Z0-9_]*:)?[a-zA-Z_][a-zA-Z0-9_]*>")
_MULTI_SLASH_RE = re.compile(r"/{2,}")


def _coerce_output_tail(output: str | bytes | None, limit: int = _LOG_TAIL_LIMIT) -> str:
    """Safely convert subprocess stdout/stderr output into a bounded UTF-8 string tail."""
    if output is None:
        return ""
    if isinstance(output, bytes):
        text = output.decode("utf-8", errors="replace")
    else:
        text = str(output)
    return text[-limit:]


def _subprocess_env() -> dict[str, str]:
    """Build a subprocess environment dict enforcing UTF-8 Python I/O."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _strip_js_comments(source: str) -> str:
    """Remove JS ``//`` and ``/* ... */`` comments while preserving string literals."""

    def _repl(match: re.Match[str]) -> str:
        comment = match.group("comment")
        if comment is None:
            return match.group("string")
        return "\n" * comment.count("\n")

    return _JS_TOKEN_RE.sub(_repl, source)


def _extract_braced_block(text: str, open_brace_idx: int) -> str | None:
    """Return the substring from ``{`` at *open_brace_idx* through its matching ``}``."""
    if open_brace_idx < 0 or open_brace_idx >= len(text) or text[open_brace_idx] != "{":
        return None
    depth = 0
    in_quote: str | None = None
    escape = False
    for idx in range(open_brace_idx, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if in_quote is not None:
            if ch == "\\":
                escape = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx : idx + 1]
    return None


def _normalize_route_path(path: str) -> str | None:
    """Normalize a Flask route rule or JS request URL into a comparable path."""
    if not path:
        return None
    cleaned = path.strip()
    if not cleaned:
        return None

    # Strip known leading JS base-URL template expressions (e.g. ${API_URL}).
    cleaned = _LEADING_BASE_EXPR_RE.sub("", cleaned).strip()

    # Strip local HTTP origins; ignore remote third-party URLs.
    origin_match = _HTTP_ORIGIN_RE.match(cleaned)
    if origin_match:
        host = origin_match.group("host").lower()
        if host not in _LOCAL_HOSTS:
            return None
        cleaned = origin_match.group("rest") or "/"

    # Strip query string and URL fragment.
    cleaned = cleaned.split("?", 1)[0].split("#", 1)[0].strip()
    if not cleaned:
        return None

    # Replace JS template interpolations and Flask path converters.
    cleaned = _TEMPLATE_EXPR_RE.sub("<param>", cleaned)
    cleaned = _FLASK_CONVERTER_RE.sub("<param>", cleaned)

    if not cleaned.startswith("/"):
        return None

    cleaned = _MULTI_SLASH_RE.sub("/", cleaned)
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
        if not cleaned:
            cleaned = "/"
    return cleaned


def _extract_frontend_api_calls(service_js: str) -> list[tuple[str, str]]:
    """Extract sorted unique ``(METHOD, normalized_path)`` calls from frontend service JS."""
    stripped = _strip_js_comments(service_js)
    calls: set[tuple[str, str]] = set()

    for match in _HTTP_METHOD_CALL_RE.finditer(stripped):
        method = match.group("method").upper()
        raw_url = match.group("url")
        if match.group("after") and raw_url.endswith("/"):
            raw_url = raw_url + "<param>"
        norm_path = _normalize_route_path(raw_url)
        if norm_path is not None:
            calls.add((method, norm_path))

    for match in _FETCH_CALL_RE.finditer(stripped):
        raw_url = match.group("url")
        if match.group("after") and raw_url.endswith("/"):
            raw_url = raw_url + "<param>"
        norm_path = _normalize_route_path(raw_url)
        if norm_path is None:
            continue

        method = "GET"
        rest_start = match.end()
        tail_match = re.match(r"\s*,\s*\{", stripped[rest_start:])
        if tail_match:
            brace_idx = rest_start + tail_match.end() - 1
            opts_block = _extract_braced_block(stripped, brace_idx)
            if opts_block:
                method_match = _OBJ_METHOD_RE.search(opts_block)
                if method_match:
                    candidate = method_match.group("method").upper()
                    if candidate not in ("HEAD", "OPTIONS"):
                        method = candidate
        calls.add((method, norm_path))

    for match in _REQUEST_CALL_RE.finditer(stripped):
        brace_idx = match.end() - 1
        cfg_block = _extract_braced_block(stripped, brace_idx)
        if not cfg_block:
            continue
        url_match = _OBJ_URL_RE.search(cfg_block)
        if not url_match:
            continue
        norm_path = _normalize_route_path(url_match.group("url"))
        if norm_path is None:
            continue
        method = "GET"
        method_match = _OBJ_METHOD_RE.search(cfg_block)
        if method_match:
            candidate = method_match.group("method").upper()
            if candidate not in ("HEAD", "OPTIONS"):
                method = candidate
        calls.add((method, norm_path))

    return sorted(calls)


def _extract_static_backend_routes(app_py_source: str) -> list[dict[str, Any]]:
    """Statically parse Flask route decorators from ``backend/app.py`` as a fallback."""
    try:
        tree = ast.parse(app_py_source)
    except SyntaxError:
        return []

    routes: list[dict[str, Any]] = []
    shorthand_methods = {
        "get": "GET",
        "post": "POST",
        "put": "PUT",
        "delete": "DELETE",
        "patch": "PATCH",
    }

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            func = dec.func
            if not isinstance(func, ast.Attribute):
                continue

            attr = func.attr
            if attr != "route" and attr not in shorthand_methods:
                continue

            rule: str | None = None
            if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                rule = dec.args[0].value
            else:
                for kw in dec.keywords:
                    if kw.arg == "rule" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        rule = kw.value.value
                        break

            if rule is None:
                continue

            if attr in shorthand_methods:
                methods = [shorthand_methods[attr]]
            else:
                methods = ["GET"]
                for kw in dec.keywords:
                    if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                        parsed = [
                            elt.value.upper()
                            for elt in kw.value.elts
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                        ]
                        filtered = sorted({m for m in parsed if m not in ("HEAD", "OPTIONS")})
                        if filtered:
                            methods = filtered
                        break

            routes.append(
                {
                    "rule": rule,
                    "methods": methods,
                    "has_params": bool(_FLASK_CONVERTER_RE.search(rule)),
                }
            )

    return routes


def _has_install_dependencies_warning(tree: ast.AST) -> bool:
    """Return True if ``_install_dependencies(...)`` is called without being defined."""
    has_def = False
    has_call = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_install_dependencies":
            has_def = True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_install_dependencies":
            has_call = True
    return has_call and not has_def


def _requirements_has_packages(req_path: Path) -> bool:
    """Return True if *req_path* exists and contains at least one non-comment package line."""
    if not req_path.is_file():
        return False
    try:
        for line in req_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                return True
    except OSError:
        return False
    return False


def _attach_dir_link(target: Path, source: Path, env: dict[str, str]) -> None:
    """Create a directory junction (Windows) or symlink (POSIX) at *target* pointing to *source*."""
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(target), str(source)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
        )
        if proc.returncode != 0 or not _is_link_or_junction(target):
            detail = _coerce_output_tail(proc.stdout, limit=500).strip()
            raise OSError(f"mklink /J failed (exit {proc.returncode}): {detail}")
    else:
        os.symlink(str(source), str(target), target_is_directory=True)


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate *proc* and its child process tree cross-platform."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        except (subprocess.SubprocessError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            return
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass


def _run_with_tree_timeout(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int,
    env: dict[str, str],
) -> tuple[int, str, bool]:
    """Run *cmd* in its own process group and kill the full tree on timeout.

    Returns ``(returncode, output_tail, timed_out)``.
    """
    tmp_log = tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".log")
    log_path = Path(tmp_log.name)
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdout": tmp_log,
        "stderr": subprocess.STDOUT,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc: subprocess.Popen[bytes] | None = None
    timed_out = False
    try:
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        finally:
            tmp_log.close()

        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_tree(proc)
            try:
                proc.wait(timeout=10)
            except (subprocess.TimeoutExpired, OSError):
                pass
            rc = -1

        tail = _read_text_safe(log_path)[-_LOG_TAIL_LIMIT:]
        return (rc, tail, timed_out)
    finally:
        if proc is not None and proc.poll() is None:
            _terminate_process_tree(proc)
        try:
            log_path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_text_safe(path: Path) -> str:
    """Read UTF-8 text from *path*, returning an empty string on I/O errors."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _parse_boot_ready_payload(log_text: str) -> dict[str, Any] | None:
    """Return parsed JSON payload from ``__REFINE_BOOT_READY__:...`` if present."""
    for line in log_text.splitlines():
        if line.startswith(_BOOT_READY_PREFIX):
            raw_json = line[len(_BOOT_READY_PREFIX) :].strip()
            try:
                data = json.loads(raw_json)
            except json.JSONDecodeError:
                return None
            if isinstance(data, dict) and isinstance(data.get("port"), int):
                return data
    return None


class ProjectVerifier:
    """Run Layer 1 deterministic checks against a :class:`RefinementWorkspace`."""

    def __init__(
        self,
        cache_dir: Path | str | None = None,
        *,
        install_timeout: int = 300,
        build_timeout: int = 180,
        boot_timeout: int = 45,
        browser_verifier: Any | None = None,
        vision_model: str | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else _DEFAULT_CACHE_DIR
        self.install_timeout = install_timeout
        self.build_timeout = build_timeout
        self.boot_timeout = boot_timeout
        self.browser_verifier = browser_verifier
        self.vision_model = vision_model
        self.last_screenshot_bytes: bytes | None = None

    def verify_project(
        self,
        workspace: RefinementWorkspace,
        *,
        run_build: bool = True,
        run_backend_boot: bool = True,
        run_browser_check: bool = False,
        user_request: str = "",
        vision_model: str | None = None,
        transient_out: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute Layer 1 checks and optional Layer 2 browser/visual verification."""
        if workspace.root is None or not workspace.root.exists():
            raise WorkspaceError("Workspace directory does not exist")

        self.last_screenshot_bytes = None

        browser_check_skipped = True
        browser_ok = True
        visual_ok = True
        console_errors: list[str] = []
        network_errors: list[str] = []
        page_errors: list[str] = []
        dom_empty = False
        visual_summary = ""
        visual_issues: list[str] = []

        errors: list[str] = []
        details: dict[str, Any] = {
            "syntax_errors": [],
            "warnings": [],
            "backend_routes": [],
            "frontend_api_calls": [],
            "missing_routes": [],
            "probed_routes": [],
            "build_output_tail": "",
            "boot_log_tail": "",
            "node_cache_hit": None,
            "venv_cache_hit": None,
            "browser_check_skipped": True,
            "page_errors": page_errors,
            "dom_empty": dom_empty,
        }

        syntax_ok = self._check_syntax(workspace, errors, details)

        cached_nm: Path | None = None
        if run_build:
            cached_nm = self._ensure_node_modules_cache(workspace, errors, details)
            if cached_nm is None:
                vite_build_ok = False
            else:
                vite_build_ok = self._check_frontend_build(
                    workspace, errors, details, cached_nm=cached_nm
                )
        else:
            vite_build_ok = True
            details["node_cache_hit"] = None

        venv_python: Path | None = None
        live_routes: list[dict[str, Any]] | None = None
        if run_backend_boot:
            venv_python = self._ensure_venv_cache(workspace, errors, details)
            if venv_python is None:
                backend_boot_ok = False
                live_routes = None
            else:
                backend_boot_ok, live_routes = self._check_backend_boot(
                    workspace, errors, details, venv_python=venv_python
                )
        else:
            backend_boot_ok = True
            details["venv_cache_hit"] = None

        route_alignment_ok = self._check_route_alignment(workspace, live_routes, errors, details)

        layer1_passed = syntax_ok and vite_build_ok and backend_boot_ok and route_alignment_ok

        if run_browser_check and layer1_passed:
            if self.browser_verifier is None:
                from .browser_verifier import BrowserVerifier

                if cached_nm is None:
                    cached_nm = self._ensure_node_modules_cache(workspace, errors, details)
                if venv_python is None:
                    venv_python = self._ensure_venv_cache(workspace, errors, details)
                bv = BrowserVerifier(vision_model=self.vision_model)
            else:
                bv = self.browser_verifier

            browser_res = bv.verify_in_browser(
                workspace,
                user_request=user_request,
                node_modules_cache=cached_nm,
                venv_python=venv_python,
                vision_model=vision_model or self.vision_model,
            )

            screenshot_bytes = browser_res.get("screenshot_bytes")
            if isinstance(screenshot_bytes, (bytes, bytearray)) and screenshot_bytes:
                raw_png = bytes(screenshot_bytes)
                self.last_screenshot_bytes = raw_png
                if transient_out is not None:
                    transient_out["screenshot_bytes"] = raw_png

            browser_check_skipped = bool(browser_res.get("browser_check_skipped", False))
            browser_ok = bool(browser_res.get("browser_ok", True))
            visual_ok = bool(browser_res.get("visual_ok", True))
            dom_empty = bool(browser_res.get("dom_empty", False))
            console_errors = [str(x) for x in (browser_res.get("console_errors") or [])]
            page_errors = [str(x) for x in (browser_res.get("page_errors") or [])]
            network_errors = [str(x) for x in (browser_res.get("network_errors") or [])]
            visual_summary = str(browser_res.get("visual_summary") or "")
            visual_issues = [str(x) for x in (browser_res.get("visual_issues") or [])]

            details["browser_check_skipped"] = browser_check_skipped
            details["page_errors"] = page_errors
            details["dom_empty"] = dom_empty

            if not browser_check_skipped:
                if dom_empty:
                    errors.append("Browser check failed: #root rendered empty (blank screen).")
                for pe in page_errors:
                    errors.append(f"Browser page error: {pe}")
                for ce in console_errors:
                    errors.append(f"Browser console error: {ce}")
                for ne in network_errors:
                    errors.append(f"Browser network error: {ne}")
                if not visual_ok:
                    for vi in visual_issues:
                        errors.append(f"Visual issue: {vi}")
                    if not visual_issues:
                        errors.append("Visual verification reported an issue.")
                passed = layer1_passed and browser_ok and visual_ok
            else:
                passed = layer1_passed
                if visual_summary:
                    details["warnings"].append(visual_summary)
        else:
            passed = layer1_passed

        if passed:
            skipped: list[str] = []
            if not run_build:
                skipped.append("vite_build")
            if not run_backend_boot:
                skipped.append("backend_boot")
            if run_browser_check and not browser_check_skipped:
                if skipped:
                    summary = (
                        f"All Layer 1 and Layer 2 browser/visual checks passed "
                        f"(skipped: {', '.join(skipped)})."
                    )
                else:
                    summary = "All Layer 1 and Layer 2 browser/visual checks passed."
            else:
                if skipped:
                    summary = f"All Layer 1 checks passed (skipped: {', '.join(skipped)})."
                else:
                    summary = "All Layer 1 checks passed."
        else:
            failed_l1: list[str] = []
            if not syntax_ok:
                failed_l1.append("syntax")
            if not vite_build_ok:
                failed_l1.append("vite_build")
            if not backend_boot_ok:
                failed_l1.append("backend_boot")
            if not route_alignment_ok:
                failed_l1.append("route_alignment")
            failed_l2: list[str] = []
            if not browser_check_skipped:
                if not browser_ok:
                    failed_l2.append("browser")
                if not visual_ok:
                    failed_l2.append("visual")
            failed = failed_l1 + failed_l2
            if failed_l2:
                summary = f"Verification failed: {', '.join(failed)}."
            else:
                summary = f"Layer 1 verification failed: {', '.join(failed)}."

        return {
            "passed": passed,
            "syntax_ok": syntax_ok,
            "vite_build_ok": vite_build_ok,
            "backend_boot_ok": backend_boot_ok,
            "route_alignment_ok": route_alignment_ok,
            "browser_ok": browser_ok,
            "visual_ok": visual_ok,
            "browser_check_skipped": browser_check_skipped,
            "console_errors": console_errors,
            "network_errors": network_errors,
            "visual_summary": visual_summary,
            "visual_issues": visual_issues,
            "summary": summary,
            "errors": errors,
            "details": details,
        }

    def _check_syntax(
        self,
        workspace: RefinementWorkspace,
        errors: list[str],
        details: dict[str, Any],
    ) -> bool:
        syntax_errors: list[dict[str, str]] = details["syntax_errors"]
        warnings: list[str] = details["warnings"]

        for rel_path in workspace.list_files():
            suffix = Path(rel_path).suffix.lower()
            if suffix not in (".py", ".json", ".js", ".jsx", ".mjs"):
                continue

            try:
                src = workspace.read_file(rel_path)
            except WorkspaceError as exc:
                warnings.append(f"Skipped unreadable file {rel_path}: {exc}")
                continue

            if suffix == ".py":
                try:
                    tree = ast.parse(src, filename=rel_path)
                    compile(tree, rel_path, "exec")
                except (SyntaxError, ValueError, TypeError) as exc:
                    syntax_errors.append(
                        {"path": rel_path, "error": f"{type(exc).__name__}: {exc}"}
                    )
                    continue

                if rel_path == "backend/app.py" and _has_install_dependencies_warning(tree):
                    warnings.append(
                        "backend/app.py calls _install_dependencies(...) without defining it."
                    )

            elif suffix == ".json":
                try:
                    json.loads(src)
                except ValueError as exc:
                    syntax_errors.append(
                        {"path": rel_path, "error": f"{type(exc).__name__}: {exc}"}
                    )

            else:
                if not check_js_syntax(src, path=rel_path):
                    syntax_errors.append(
                        {"path": rel_path, "error": "JavaScript/JSX syntax check failed."}
                    )

        if syntax_errors:
            for item in syntax_errors:
                errors.append(f"Syntax error in {item['path']}: {item['error']}")
            return False
        return True

    def _ensure_node_modules_cache(
        self,
        workspace: RefinementWorkspace,
        errors: list[str],
        details: dict[str, Any],
    ) -> Path | None:
        assert workspace.root is not None
        frontend_dir = workspace.root / "frontend"
        pkg_path = frontend_dir / "package.json"
        if not pkg_path.is_file():
            errors.append("Frontend build failed: frontend/package.json is missing.")
            details["node_cache_hit"] = None
            return None

        lock_path = frontend_dir / "package-lock.json"
        hasher = hashlib.sha256()
        hasher.update(pkg_path.read_bytes())
        if lock_path.is_file():
            hasher.update(b"\x00")
            hasher.update(lock_path.read_bytes())
        key = hasher.hexdigest()[:16]

        cache_entry = self.cache_dir / "node_cache" / key
        ready_marker = cache_entry / ".ready"
        cached_nm = cache_entry / "node_modules"
        npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
        env = _subprocess_env()

        if cached_nm.is_dir() and ready_marker.is_file():
            details["node_cache_hit"] = True
            return cached_nm

        lock_timeout = max(self.install_timeout, 30)
        try:
            with _cache_key_lock(self.cache_dir, f"node_{key}", timeout=lock_timeout):
                if cached_nm.is_dir() and ready_marker.is_file():
                    details["node_cache_hit"] = True
                    return cached_nm

                details["node_cache_hit"] = False
                shutil.rmtree(cache_entry, ignore_errors=True)
                cache_entry.mkdir(parents=True, exist_ok=True)
                shutil.copy2(pkg_path, cache_entry / "package.json")
                if lock_path.is_file():
                    shutil.copy2(lock_path, cache_entry / "package-lock.json")

                try:
                    install_rc, install_tail, install_timed_out = _run_with_tree_timeout(
                        [npm_cmd, "install", "--no-audit", "--no-fund"],
                        cwd=cache_entry,
                        timeout=self.install_timeout,
                        env=env,
                    )
                except OSError as exc:
                    details["build_output_tail"] = str(exc)[-_LOG_TAIL_LIMIT:]
                    errors.append(f"Frontend npm install failed to execute: {exc}")
                    shutil.rmtree(cache_entry, ignore_errors=True)
                    return None

                if install_timed_out:
                    details["build_output_tail"] = install_tail
                    errors.append(
                        f"Frontend npm install timed out after {self.install_timeout}s."
                    )
                    shutil.rmtree(cache_entry, ignore_errors=True)
                    return None

                if install_rc != 0 or not cached_nm.is_dir():
                    details["build_output_tail"] = install_tail
                    errors.append(
                        f"Frontend npm install failed with exit code {install_rc}."
                    )
                    shutil.rmtree(cache_entry, ignore_errors=True)
                    return None

                _write_ready_marker(ready_marker)
                return cached_nm
        except TimeoutError as exc:
            details["node_cache_hit"] = False
            errors.append(f"Frontend build cache lock failed: {exc}")
            return None

    def _ensure_venv_cache(
        self,
        workspace: RefinementWorkspace,
        errors: list[str],
        details: dict[str, Any],
    ) -> Path | None:
        assert workspace.root is not None
        backend_dir = workspace.root / "backend"
        app_path = backend_dir / "app.py"
        if not app_path.is_file():
            errors.append("Backend boot failed: backend/app.py is missing.")
            details["venv_cache_hit"] = None
            return None

        req_path = backend_dir / "requirements.txt"
        hasher = hashlib.sha256()
        hasher.update(req_path.read_bytes() if req_path.is_file() else b"")
        key = hasher.hexdigest()[:16]

        cache_entry = self.cache_dir / "venv_cache" / key
        ready_marker = cache_entry / ".ready"
        if os.name == "nt":
            venv_python = cache_entry / "Scripts" / "python.exe"
        else:
            venv_python = cache_entry / "bin" / "python"
        env = _subprocess_env()

        if venv_python.is_file() and ready_marker.is_file():
            details["venv_cache_hit"] = True
            return venv_python

        lock_timeout = max(self.install_timeout, 30)
        try:
            with _cache_key_lock(self.cache_dir, f"venv_{key}", timeout=lock_timeout):
                if venv_python.is_file() and ready_marker.is_file():
                    details["venv_cache_hit"] = True
                    return venv_python

                details["venv_cache_hit"] = False
                shutil.rmtree(cache_entry, ignore_errors=True)
                cache_entry.parent.mkdir(parents=True, exist_ok=True)

                try:
                    venv_proc = subprocess.run(
                        [sys.executable, "-m", "venv", str(cache_entry)],
                        timeout=self.install_timeout,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=env,
                    )
                except subprocess.TimeoutExpired as exc:
                    details["boot_log_tail"] = _coerce_output_tail(exc.stdout)
                    errors.append(
                        f"Backend venv creation timed out after {self.install_timeout}s."
                    )
                    shutil.rmtree(cache_entry, ignore_errors=True)
                    return None
                except OSError as exc:
                    details["boot_log_tail"] = str(exc)[-_LOG_TAIL_LIMIT:]
                    errors.append(f"Backend venv creation failed: {exc}")
                    shutil.rmtree(cache_entry, ignore_errors=True)
                    return None

                if venv_proc.returncode != 0 or not venv_python.is_file():
                    details["boot_log_tail"] = _coerce_output_tail(venv_proc.stdout)
                    errors.append(
                        f"Backend venv creation failed with exit code {venv_proc.returncode}."
                    )
                    shutil.rmtree(cache_entry, ignore_errors=True)
                    return None

                if _requirements_has_packages(req_path):
                    try:
                        pip_proc = subprocess.run(
                            [str(venv_python), "-m", "pip", "install", "-r", str(req_path)],
                            cwd=str(backend_dir),
                            timeout=self.install_timeout,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            env=env,
                        )
                    except subprocess.TimeoutExpired as exc:
                        details["boot_log_tail"] = _coerce_output_tail(exc.stdout)
                        errors.append(
                            f"Backend pip install timed out after {self.install_timeout}s."
                        )
                        shutil.rmtree(cache_entry, ignore_errors=True)
                        return None
                    except OSError as exc:
                        details["boot_log_tail"] = str(exc)[-_LOG_TAIL_LIMIT:]
                        errors.append(f"Backend pip install failed to execute: {exc}")
                        shutil.rmtree(cache_entry, ignore_errors=True)
                        return None

                    if pip_proc.returncode != 0:
                        details["boot_log_tail"] = _coerce_output_tail(pip_proc.stdout)
                        errors.append(
                            f"Backend pip install failed with exit code {pip_proc.returncode}."
                        )
                        shutil.rmtree(cache_entry, ignore_errors=True)
                        return None

                _write_ready_marker(ready_marker)
                return venv_python
        except TimeoutError as exc:
            details["venv_cache_hit"] = False
            errors.append(f"Backend cache lock failed: {exc}")
            return None

    def _check_frontend_build(
        self,
        workspace: RefinementWorkspace,
        errors: list[str],
        details: dict[str, Any],
        *,
        cached_nm: Path | None = None,
    ) -> bool:
        assert workspace.root is not None
        frontend_dir = workspace.root / "frontend"
        if cached_nm is None:
            cached_nm = self._ensure_node_modules_cache(workspace, errors, details)
            if cached_nm is None:
                return False

        npx_cmd = "npx.cmd" if os.name == "nt" else "npx"
        env = _subprocess_env()

        nm_link = frontend_dir / "node_modules"
        if _is_link_or_junction(nm_link):
            _unlink_reparse_point(nm_link)
        elif nm_link.exists():
            errors.append(
                "Frontend build failed: frontend/node_modules already exists as a real directory."
            )
            return False

        link_created = False
        try:
            _attach_dir_link(nm_link, cached_nm, env)
            link_created = True
            workspace.register_external_link(nm_link)

            try:
                build_rc, build_tail, build_timed_out = _run_with_tree_timeout(
                    [npx_cmd, "vite", "build"],
                    cwd=frontend_dir,
                    timeout=self.build_timeout,
                    env=env,
                )
            except OSError as exc:
                details["build_output_tail"] = str(exc)[-_LOG_TAIL_LIMIT:]
                errors.append(f"Frontend Vite build failed to execute: {exc}")
                return False

            details["build_output_tail"] = build_tail
            if build_timed_out:
                errors.append(f"Frontend Vite build timed out after {self.build_timeout}s.")
                return False
            if build_rc != 0:
                errors.append(
                    f"Frontend Vite build failed with exit code {build_rc}."
                )
                return False
            return True
        except OSError as exc:
            details["build_output_tail"] = str(exc)[-_LOG_TAIL_LIMIT:]
            errors.append(f"Frontend build failed while attaching node_modules cache: {exc}")
            return False
        finally:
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

            dist_dir = frontend_dir / "dist"
            if dist_dir.exists() and dist_dir.is_dir() and not _is_link_or_junction(dist_dir):
                shutil.rmtree(dist_dir, ignore_errors=True)

    def _check_backend_boot(
        self,
        workspace: RefinementWorkspace,
        errors: list[str],
        details: dict[str, Any],
        *,
        venv_python: Path | None = None,
    ) -> tuple[bool, list[dict[str, Any]] | None]:
        assert workspace.root is not None
        backend_dir = workspace.root / "backend"
        app_path = backend_dir / "app.py"
        if venv_python is None:
            venv_python = self._ensure_venv_cache(workspace, errors, details)
            if venv_python is None:
                return (False, None)
        elif not app_path.is_file():
            errors.append("Backend boot failed: backend/app.py is missing.")
            return (False, None)

        env = _subprocess_env()

        tmp_log = tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".log")
        log_path = Path(tmp_log.name)
        proc: subprocess.Popen[bytes] | None = None
        ready_payload: dict[str, Any] | None = None
        live_routes: list[dict[str, Any]] | None = None

        popen_kwargs: dict[str, Any] = {
            "cwd": str(backend_dir),
            "stdout": tmp_log,
            "stderr": subprocess.STDOUT,
            "env": env,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        try:
            try:
                proc = subprocess.Popen(
                    [str(venv_python), "-u", "-c", _FLASK_RUNNER_CODE, str(app_path)],
                    **popen_kwargs,
                )
            except OSError as exc:
                errors.append(f"Backend server failed to start: {exc}")
                return (False, None)
            finally:
                tmp_log.close()

            deadline = time.monotonic() + self.boot_timeout
            while time.monotonic() < deadline:
                log_text = _read_text_safe(log_path)
                ready_payload = _parse_boot_ready_payload(log_text)
                if ready_payload is not None:
                    break
                if proc.poll() is not None:
                    log_text = _read_text_safe(log_path)
                    ready_payload = _parse_boot_ready_payload(log_text)
                    break
                time.sleep(0.15)

            if ready_payload is None:
                if proc.poll() is not None:
                    errors.append(
                        f"Backend server exited early (exit code {proc.returncode}) before becoming ready."
                    )
                else:
                    errors.append(
                        f"Backend server failed to become ready within {self.boot_timeout}s."
                    )
                return (False, None)

            port = int(ready_payload["port"])
            raw_routes = ready_payload.get("routes")
            live_routes = raw_routes if isinstance(raw_routes, list) else []

            probe_targets = sorted(
                {
                    str(r["rule"])
                    for r in live_routes
                    if isinstance(r, dict)
                    and not r.get("has_params")
                    and "GET" in (r.get("methods") or [])
                    and str(r.get("rule", "")).startswith("/api/")
                }
            )
            if not probe_targets:
                probe_targets = ["/"]

            probe_failed = False
            probed_routes: list[dict[str, Any]] = details["probed_routes"]
            loopback_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for route in probe_targets:
                url = f"http://127.0.0.1:{port}{route}"
                status: int | None = None
                err_msg: str | None = None
                try:
                    with loopback_opener.open(url, timeout=5) as resp:
                        status = int(resp.status)
                except urllib.error.HTTPError as exc:
                    with exc:
                        status = int(exc.code)
                        if status >= 500:
                            err_msg = f"HTTP {status}"
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    err_msg = str(exc)

                probed_routes.append({"route": route, "status": status, "error": err_msg})
                if status is None or status >= 500:
                    probe_failed = True
                    errors.append(
                        f"Backend probe failed for GET {route}: "
                        f"{err_msg or f'HTTP {status}'}"
                    )

            return (not probe_failed, live_routes)
        finally:
            if proc is not None:
                _terminate_process_tree(proc)
                try:
                    proc.wait(timeout=10)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            details["boot_log_tail"] = _read_text_safe(log_path)[-_LOG_TAIL_LIMIT:]
            try:
                log_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _check_route_alignment(
        self,
        workspace: RefinementWorkspace,
        live_routes: list[dict[str, Any]] | None,
        errors: list[str],
        details: dict[str, Any],
    ) -> bool:
        if live_routes is not None:
            raw_backend_routes = live_routes
        else:
            try:
                app_src = workspace.read_file("backend/app.py")
            except WorkspaceError:
                app_src = ""
            raw_backend_routes = _extract_static_backend_routes(app_src)

        backend_route_set: set[tuple[str, str]] = set()
        for entry in raw_backend_routes:
            if not isinstance(entry, dict):
                continue
            rule = entry.get("rule")
            if not isinstance(rule, str):
                continue
            norm_path = _normalize_route_path(rule)
            if norm_path is None:
                continue
            methods = entry.get("methods") or ["GET"]
            for method in methods:
                m = str(method).upper()
                if m in ("HEAD", "OPTIONS"):
                    continue
                backend_route_set.add((m, norm_path))

        try:
            service_js = workspace.read_file("frontend/src/service.js")
        except WorkspaceError:
            service_js = ""

        frontend_call_set = set(_extract_frontend_api_calls(service_js))
        missing_routes = sorted(
            f"{method} {path}"
            for method, path in frontend_call_set
            if (method, path) not in backend_route_set
        )

        details["backend_routes"] = sorted(f"{method} {path}" for method, path in backend_route_set)
        details["frontend_api_calls"] = sorted(
            f"{method} {path}" for method, path in frontend_call_set
        )
        details["missing_routes"] = missing_routes

        if missing_routes:
            errors.append(
                f"Route alignment failed; missing backend routes: {', '.join(missing_routes)}"
            )
            return False
        return True

"""Offline unit and live Playwright integration tests for Layer 2 BrowserVerifier."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from bson import ObjectId

APPSERVER_ROOT = Path(__file__).resolve().parent.parent
if str(APPSERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(APPSERVER_ROOT))

from agent.memory import DBconnection  # noqa: E402
from agent.refinement.browser_verifier import (  # noqa: E402
    BrowserVerifier,
    inspect_screenshot_with_gemini,
)
from agent.refinement.refiner import RefinementService  # noqa: E402
from agent.refinement.tools import RefinementTools  # noqa: E402
from agent.refinement.verifier import ProjectVerifier  # noqa: E402
from agent.refinement.workspace import RefinementWorkspace, _is_link_or_junction  # noqa: E402
from config import CONFIG  # noqa: E402

REPO_ROOT = APPSERVER_ROOT.parents[2]
ADHD_ZIP = REPO_ROOT / "_eval" / "baseline" / "ADHDdealing" / "ADHDdealing.zip"
ROBOT_ZIP = REPO_ROOT / "_eval" / "baseline" / "Robot" / "Robot.zip"
TEST_COLL_NAME = "test_opl_docs_browser"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

EXPECTED_DONE_KEYS = frozenset(
    {
        "type",
        "iteration",
        "active_iteration",
        "refinement_iterations",
        "revert_count",
        "can_revert",
        "assistant_message",
        "changed_files",
        "diff_summary",
        "verification",
        "duration_seconds",
        "tool_calls_count",
        "download_id",
        "filename",
        "evaluation",
        "has_screenshot",
    }
)


def _make_zip(files: dict[str, str | bytes]) -> bytes:
    """Create an in-memory ZIP archive from relative path mappings."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, data)
    return buf.getvalue()


def _minimal_project_files() -> dict[str, str]:
    """Return a minimal valid MOSAIC full-stack project file mapping."""
    return {
        "backend/app.py": (
            "from flask import Flask, jsonify\n"
            "from flask_cors import CORS\n\n"
            "app = Flask(__name__)\n"
            "CORS(app)\n\n"
            '@app.route("/api/health", methods=["GET"])\n'
            "def health():\n"
            '    return jsonify({"status": "ok"})\n'
        ),
        "backend/requirements.txt": "flask\nflask-cors\n",
        "frontend/package.json": json.dumps(
            {
                "name": "minimal-mosaic-app",
                "private": True,
                "version": "1.0.0",
                "type": "module",
                "scripts": {"dev": "vite", "build": "vite build"},
                "dependencies": {
                    "react": "^18.2.0",
                    "react-dom": "^18.2.0",
                    "axios": "^1.6.0",
                },
                "devDependencies": {
                    "vite": "^5.0.0",
                    "@vitejs/plugin-react": "^4.2.0",
                },
            },
            indent=2,
        )
        + "\n",
        "frontend/index.html": (
            "<!doctype html>\n"
            '<html lang="en">\n'
            '  <head><meta charset="UTF-8" /><title>App</title></head>\n'
            '  <body><div id="root"></div><script type="module" src="/src/main.jsx"></script></body>\n'
            "</html>\n"
        ),
        "frontend/vite.config.js": (
            "import { defineConfig } from 'vite';\n"
            "import react from '@vitejs/plugin-react';\n\n"
            "export default defineConfig({ plugins: [react()] });\n"
        ),
        "frontend/src/main.jsx": (
            "import React from 'react';\n"
            "import ReactDOM from 'react-dom/client';\n"
            "import App from './App.jsx';\n\n"
            "ReactDOM.createRoot(document.getElementById('root')).render(<App />);\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n\n"
            "export default function App() {\n"
            "  return <div>Hello MOSAIC</div>;\n"
            "}\n"
        ),
        "frontend/src/service.js": (
            "import axios from 'axios';\n\n"
            "const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:5000';\n"
            "const api = axios.create({ baseURL: API_URL });\n\n"
            "export const getHealth = () => api.get('/api/health');\n"
        ),
    }


def _chromium_available() -> bool:
    """Return True if playwright.sync_api imports and Chromium executable exists."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
            return bool(exe) and Path(exe).is_file()
    except Exception:
        return False


def _snapshot_test_processes() -> set[int]:
    """Return PIDs of Playwright Chromium, Vite Node, or MOSAIC Flask runner processes."""
    if os.name != "nt":
        return set()
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                (
                    "Get-CimInstance Win32_Process | "
                    "Select-Object ProcessId,Name,CommandLine | "
                    "ConvertTo-Json -Compress"
                ),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return set()
        raw = json.loads(proc.stdout)
        entries = raw if isinstance(raw, list) else [raw]
    except Exception:
        return set()

    pids: set[int] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("Name") or "").lower()
        cmd = str(entry.get("CommandLine") or "").lower()
        pid = entry.get("ProcessId")
        if not isinstance(pid, int):
            continue
        if name in ("chrome.exe", "chromium.exe", "chrome-headless-shell.exe") and (
            "ms-playwright" in cmd or "--headless" in cmd
        ):
            pids.add(pid)
        elif name == "node.exe" and "vite" in cmd:
            pids.add(pid)
        elif name in ("python.exe", "pythonw.exe") and "mosaic_verified_app" in cmd:
            pids.add(pid)
    return pids


class _FakeCollection:
    """Minimal in-memory MongoDB-like collection for RefinementService unit tests."""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = copy.deepcopy(doc)

    def find_one(
        self,
        query: dict[str, Any],
        projection: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if query.get("_id") != self._doc["_id"] or query.get("user_id") != self._doc["user_id"]:
            return None
        if projection is None:
            return copy.deepcopy(self._doc)
        inclusion_keys = [k for k, v in projection.items() if k != "_id" and v]
        if inclusion_keys:
            out: dict[str, Any] = {}
            if projection.get("_id", 1) != 0:
                out["_id"] = copy.deepcopy(self._doc["_id"])
            for key in inclusion_keys:
                if key in self._doc:
                    out[key] = copy.deepcopy(self._doc[key])
            return out
        out = copy.deepcopy(self._doc)
        for key, val in projection.items():
            if not val:
                out.pop(key, None)
        return out

    def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> Any:
        if query.get("_id") != self._doc["_id"] or query.get("user_id") != self._doc["user_id"]:
            return SimpleNamespace(matched_count=0, modified_count=0)
        for key, val in update.get("$set", {}).items():
            self._doc[key] = copy.deepcopy(val)
        for key, val in update.get("$inc", {}).items():
            self._doc[key] = (self._doc.get(key) or 0) + val
        for key, val in update.get("$push", {}).items():
            items = self._doc.setdefault(key, [])
            if isinstance(val, dict) and "$each" in val:
                items.extend(copy.deepcopy(x) for x in val["$each"])
            else:
                items.append(copy.deepcopy(val))
        return SimpleNamespace(matched_count=1, modified_count=1)


class _FakeDatabase:
    def __init__(self, collection: _FakeCollection) -> None:
        self._collection = collection

    def get_collection(self, _name: str) -> _FakeCollection:
        return self._collection


class _FakeSessionService:
    def create_session_sync(self, **_kwargs: Any) -> Any:
        return SimpleNamespace(id="fake-session")


class _FakeRunner:
    def __init__(
        self,
        tools_by_name: dict[str, Callable[..., Any]],
        script: Callable[[dict[str, Callable[..., Any]]], list[Any]],
    ) -> None:
        self.session_service = _FakeSessionService()
        self._tools_by_name = tools_by_name
        self._script = script

    def run(self, **_kwargs: Any) -> list[Any]:
        return self._script(self._tools_by_name)


class _FakeHTTPResponse:
    status = 200

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None


class _FakeOpener:
    def open(self, _url: str, timeout: int = 2) -> _FakeHTTPResponse:
        del timeout
        return _FakeHTTPResponse()


class _FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: int | None = None) -> int:
        del timeout
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class TestBrowserVerifierOffline(unittest.TestCase):
    """Fast offline unit tests for BrowserVerifier, Gemini Vision audit, and wiring."""

    def test_skips_gracefully_when_playwright_unavailable(self) -> None:
        with mock.patch(
            "agent.refinement.browser_verifier._import_sync_playwright",
            return_value=None,
        ):
            with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
                res = BrowserVerifier().verify_in_browser(ws, user_request="Check UI")
                self.assertTrue(res["browser_check_skipped"])
                self.assertTrue(res["browser_ok"])
                self.assertTrue(res["visual_ok"])
                self.assertFalse(res["dom_empty"])
                self.assertEqual(res["console_errors"], [])
                self.assertEqual(res["page_errors"], [])
                self.assertEqual(res["network_errors"], [])
                self.assertIsNone(res["screenshot_bytes"])
                self.assertTrue(res["visual_summary"])

                verifier = ProjectVerifier(browser_verifier=BrowserVerifier())
                pv_res = verifier.verify_project(
                    ws,
                    run_build=False,
                    run_backend_boot=False,
                    run_browser_check=True,
                )
                self.assertTrue(pv_res["passed"])
                self.assertTrue(pv_res["browser_check_skipped"])
                self.assertTrue(pv_res["details"]["browser_check_skipped"])
                self.assertIn(res["visual_summary"], pv_res["details"]["warnings"])

    def test_skips_gracefully_when_chromium_executable_missing(self) -> None:
        fake_procs: list[_FakeProc] = []

        def fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProc:
            proc = _FakeProc(pid=90000 + len(fake_procs))
            fake_procs.append(proc)
            return proc

        fake_pw = mock.MagicMock()
        fake_pw.chromium.launch.side_effect = RuntimeError(
            "Executable doesn't exist at C:\\ms-playwright\\chromium\\chrome.exe"
        )
        fake_sync_pw = mock.MagicMock()
        fake_sync_pw.return_value.start.return_value = fake_pw

        with (
            mock.patch(
                "agent.refinement.browser_verifier._import_sync_playwright",
                return_value=fake_sync_pw,
            ),
            mock.patch(
                "agent.refinement.browser_verifier.subprocess.Popen",
                side_effect=fake_popen,
            ),
            mock.patch(
                "agent.refinement.browser_verifier._parse_boot_ready_payload",
                return_value={"port": 54321, "routes": []},
            ),
            mock.patch(
                "agent.refinement.browser_verifier._reserve_free_port",
                return_value=54322,
            ),
            mock.patch(
                "agent.refinement.browser_verifier.urllib.request.build_opener",
                return_value=_FakeOpener(),
            ),
            mock.patch(
                "agent.refinement.browser_verifier._terminate_process_tree"
            ) as mock_terminate,
        ):
            with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
                res = BrowserVerifier().verify_in_browser(ws, user_request="Check UI")

        self.assertTrue(res["browser_check_skipped"])
        self.assertTrue(res["browser_ok"])
        self.assertTrue(res["visual_ok"])
        self.assertIsNone(res["screenshot_bytes"])
        self.assertEqual(len(fake_procs), 2)
        self.assertEqual(mock_terminate.call_count, 2)
        fake_pw.stop.assert_called_once()

    def test_inspect_screenshot_with_gemini_parses_json_and_uses_model_override(self) -> None:
        fake_png = PNG_MAGIC + b"sample-png-payload"
        mock_response = SimpleNamespace(
            text=json.dumps(
                {
                    "visual_ok": True,
                    "matches_user_request": True,
                    "rendered_summary": "Soft blue page rendered.",
                    "visual_issues": [],
                }
            )
        )
        mock_client = mock.MagicMock()
        mock_client.models.generate_content.return_value = mock_response

        with mock.patch("google.genai.Client", return_value=mock_client) as mock_client_cls:
            audit = inspect_screenshot_with_gemini(
                fake_png,
                "Make background soft blue",
                vision_model="custom-vision-model",
                api_key="test-key",
            )

        mock_client_cls.assert_called_once_with(api_key="test-key")
        call_kwargs = mock_client.models.generate_content.call_args.kwargs
        self.assertEqual(call_kwargs["model"], "custom-vision-model")
        self.assertTrue(audit["visual_ok"])
        self.assertTrue(audit["matches_user_request"])
        self.assertEqual(audit["visual_summary"], "Soft blue page rendered.")
        self.assertEqual(audit["visual_issues"], [])

    def test_inspect_screenshot_flags_mismatch_with_user_request(self) -> None:
        fake_png = PNG_MAGIC + b"sample-png-payload"
        mock_response = SimpleNamespace(
            text=json.dumps(
                {
                    "visual_ok": True,
                    "matches_user_request": False,
                    "rendered_summary": "Still white.",
                    "visual_issues": [],
                }
            )
        )
        mock_client = mock.MagicMock()
        mock_client.models.generate_content.return_value = mock_response

        with mock.patch("google.genai.Client", return_value=mock_client):
            audit = inspect_screenshot_with_gemini(
                fake_png,
                "Make background soft blue",
                api_key="test-key",
            )

        self.assertFalse(audit["visual_ok"])
        self.assertFalse(audit["matches_user_request"])
        self.assertTrue(audit["visual_issues"])

    def test_inspect_screenshot_degrades_gracefully_on_api_error_and_bad_json(self) -> None:
        fake_png = PNG_MAGIC + b"sample-png-payload"

        # 1) API error preserves browser_ok and never raises.
        err_client = mock.MagicMock()
        err_client.models.generate_content.side_effect = RuntimeError("quota exceeded")
        with mock.patch("google.genai.Client", return_value=err_client):
            audit_true = inspect_screenshot_with_gemini(
                fake_png, "Check", browser_ok=True, api_key="test-key"
            )
            audit_false = inspect_screenshot_with_gemini(
                fake_png, "Check", browser_ok=False, api_key="test-key"
            )
        self.assertTrue(audit_true["visual_ok"])
        self.assertEqual(audit_true["visual_summary"], "Vision audit unavailable.")
        self.assertEqual(audit_true["visual_issues"], [])
        self.assertFalse(audit_false["visual_ok"])
        self.assertEqual(audit_false["visual_summary"], "Vision audit unavailable.")
        self.assertEqual(audit_false["visual_issues"], [])

        # 2) Malformed JSON falls back safely.
        bad_json_client = mock.MagicMock()
        bad_json_client.models.generate_content.return_value = SimpleNamespace(text="not json {")
        with mock.patch("google.genai.Client", return_value=bad_json_client):
            audit_bad = inspect_screenshot_with_gemini(
                fake_png, "Check", browser_ok=True, api_key="test-key"
            )
        self.assertTrue(audit_bad["visual_ok"])
        self.assertEqual(audit_bad["visual_summary"], "Vision audit unavailable.")
        self.assertEqual(audit_bad["visual_issues"], [])

        # 3) Missing API key skips Client instantiation entirely.
        with (
            mock.patch.dict(CONFIG["gemini"], {"api_key": None}),
            mock.patch("google.genai.Client") as mock_client_cls,
        ):
            audit_no_key = inspect_screenshot_with_gemini(
                fake_png, "Check", browser_ok=True, api_key=None
            )
        mock_client_cls.assert_not_called()
        self.assertTrue(audit_no_key["visual_ok"])
        self.assertEqual(audit_no_key["visual_summary"], "Vision audit unavailable.")
        self.assertEqual(audit_no_key["visual_issues"], [])

    def test_adk_tool_and_refiner_never_leak_png_bytes_and_forward_model_overrides(self) -> None:
        fake_png = PNG_MAGIC + b"X" * 200
        bv_calls: list[dict[str, Any]] = []

        class FakeBrowserVerifier:
            def verify_in_browser(self, workspace: RefinementWorkspace, **kwargs: Any) -> dict[str, Any]:
                bv_calls.append({"root": workspace.root, **kwargs})
                return {
                    "browser_ok": True,
                    "visual_ok": True,
                    "browser_check_skipped": False,
                    "dom_empty": False,
                    "console_errors": [],
                    "page_errors": [],
                    "network_errors": [],
                    "visual_summary": "Rendered cleanly.",
                    "visual_issues": [],
                    "screenshot_bytes": fake_png,
                }

        # Part 1: Verify RefinementTools keeps screenshot out-of-band and ADK-safe.
        verifier = ProjectVerifier(browser_verifier=FakeBrowserVerifier())
        with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
            tools = RefinementTools(
                ws,
                verifier,
                run_build=False,
                run_backend_boot=False,
                run_browser_check=True,
                user_request="Make background soft blue",
                vision_model="custom-vision-model",
            )
            tool_result = tools.verify_project()
            self.assertEqual(tool_result["status"], "success")
            self.assertEqual(tools.last_screenshot_bytes, fake_png)
            self.assertNotIn("screenshot_bytes", tool_result)
            assert tools.last_verification is not None
            self.assertNotIn("screenshot_bytes", tools.last_verification)
            serialized_tool = json.dumps(tool_result)
            self.assertNotIn("PNG", serialized_tool)
            self.assertNotIn("iVBOR", serialized_tool)
            self.assertNotIn("screenshot_bytes", serialized_tool)

        # Part 2: Verify RefinementService forwards model/vision_model and screenshot callback.
        bv_calls.clear()
        opl_id = str(ObjectId())
        user_id = "user-bv-test"
        fake_coll = _FakeCollection(
            {
                "_id": ObjectId(opl_id),
                "user_id": user_id,
                "file_name": "demo.opl",
                "opl_data": "App shows greeting.\n",
                "generated_code": _make_zip(_minimal_project_files()),
                "graph_coverage_score": 80.0,
                "syntax_score": 100.0,
                "exec_score": 100.0,
                "overall_score": 90.0,
            }
        )
        fake_db = DBconnection(db=_FakeDatabase(fake_coll))
        captured_models: list[str] = []
        captured_screenshots: list[bytes] = []

        def runner_factory(
            *,
            app_name: str,
            model: str,
            instruction: str,
            adk_tools: list[Callable[..., Any]],
        ) -> _FakeRunner:
            del app_name, instruction
            captured_models.append(model)
            by_name = {fn.__name__: fn for fn in adk_tools}

            def script(t: dict[str, Callable[..., Any]]) -> list[Any]:
                t["verify_project"]()
                return [
                    SimpleNamespace(
                        content=SimpleNamespace(
                            parts=[SimpleNamespace(text="Checked UI.", thought=False)]
                        ),
                        is_final_response=lambda: True,
                    )
                ]

            return _FakeRunner(by_name, script)

        service = RefinementService(
            fake_db,
            verifier=ProjectVerifier(browser_verifier=FakeBrowserVerifier()),
            runner_factory=runner_factory,
            run_build=False,
            run_backend_boot=False,
        )

        with mock.patch.dict(CONFIG["database"], {"opl_collection": TEST_COLL_NAME}):
            events = list(
                service.refine_stream(
                    opl_id,
                    user_id,
                    "Make background soft blue",
                    run_browser_check=True,
                    model="custom-code-model",
                    vision_model="custom-vision-model",
                    on_screenshot_captured=captured_screenshots.append,
                )
            )

        self.assertEqual(captured_models, ["custom-code-model"])
        self.assertTrue(bv_calls)
        self.assertEqual(bv_calls[-1]["vision_model"], "custom-vision-model")
        self.assertEqual(bv_calls[-1]["user_request"], "Make background soft blue")
        self.assertEqual(captured_screenshots, [fake_png])

        done_events = [e for e in events if e.get("type") == "done"]
        self.assertEqual(len(done_events), 1)
        done = done_events[0]
        self.assertEqual(set(done.keys()), EXPECTED_DONE_KEYS)
        self.assertNotIn("screenshot_bytes", done)
        self.assertIs(done["has_screenshot"], True)
        stored_shots = fake_coll._doc.get("refinement_screenshots")
        self.assertIsInstance(stored_shots, list)
        self.assertEqual(len(stored_shots), 1)
        self.assertEqual(stored_shots[0]["iteration"], 1)
        self.assertEqual(stored_shots[0]["png_bytes"], fake_png)
        self.assertIn("created_at", stored_shots[0])
        serialized_done = json.dumps(done)
        self.assertNotIn("PNG", serialized_done)
        self.assertNotIn("iVBOR", serialized_done)
        self.assertNotIn("screenshot_bytes", serialized_done)

    def test_verify_in_browser_offloads_to_worker_thread_inside_asyncio_loop(self) -> None:
        observed: dict[str, Any] = {}
        fake_procs: list[_FakeProc] = []

        def fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProc:
            proc = _FakeProc(pid=91000 + len(fake_procs))
            fake_procs.append(proc)
            return proc

        fake_pw = mock.MagicMock()

        def fake_start(*_args: Any, **_kwargs: Any) -> Any:
            observed["worker_tid"] = threading.get_ident()
            try:
                asyncio.get_running_loop()
                observed["has_loop"] = True
            except RuntimeError:
                observed["has_loop"] = False
            raise RuntimeError("Executable doesn't exist at C:\\ms-playwright\\chromium\\chrome.exe")

        fake_pw.chromium.launch.side_effect = fake_start
        fake_sync_pw = mock.MagicMock()
        fake_sync_pw.return_value.start.return_value = fake_pw

        async def _run_inside_loop() -> dict[str, Any]:
            observed["caller_tid"] = threading.get_ident()
            with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
                return BrowserVerifier().verify_in_browser(ws, user_request="Check UI")

        with (
            mock.patch(
                "agent.refinement.browser_verifier._import_sync_playwright",
                return_value=fake_sync_pw,
            ),
            mock.patch(
                "agent.refinement.browser_verifier.subprocess.Popen",
                side_effect=fake_popen,
            ),
            mock.patch(
                "agent.refinement.browser_verifier._parse_boot_ready_payload",
                return_value={"port": 54321, "routes": []},
            ),
            mock.patch(
                "agent.refinement.browser_verifier._reserve_free_port",
                return_value=54322,
            ),
            mock.patch(
                "agent.refinement.browser_verifier.urllib.request.build_opener",
                return_value=_FakeOpener(),
            ),
            mock.patch("agent.refinement.browser_verifier._terminate_process_tree"),
        ):
            res = asyncio.run(_run_inside_loop())

        self.assertTrue(res["browser_check_skipped"])
        self.assertIs(observed.get("has_loop"), False)
        self.assertNotEqual(observed.get("worker_tid"), observed.get("caller_tid"))

    def test_config_vision_model_defaults_to_gemini_model(self) -> None:
        self.assertIn("vision_model", CONFIG["gemini"])
        vision_model = CONFIG["gemini"]["vision_model"]
        self.assertIsInstance(vision_model, str)
        self.assertTrue(vision_model.strip())


def _mock_vision_audit(
    _png_bytes: bytes,
    _user_request: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    return {
        "visual_ok": bool(kwargs.get("browser_ok", True)),
        "matches_user_request": True,
        "visual_summary": "Mock vision audit OK.",
        "visual_issues": [],
    }


class TestBrowserVerifierLive(unittest.TestCase):
    """Live headless Chromium integration tests (Gemini Vision mocked offline)."""

    def setUp(self) -> None:
        patcher = mock.patch(
            "agent.refinement.browser_verifier.inspect_screenshot_with_gemini",
            side_effect=_mock_vision_audit,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_no_orphan_processes(self, before_pids: set[int]) -> None:
        time.sleep(0.25)
        after_pids = _snapshot_test_processes()
        leaked = sorted(after_pids - before_pids)
        self.assertEqual(leaked, [], f"Detected leaked test processes: {leaked}")

    @unittest.skipUnless(
        _chromium_available() and ADHD_ZIP.is_file(),
        "Playwright Chromium or ADHDdealing.zip not available",
    )
    def test_adhddealing_baseline_passes_in_browser(self) -> None:
        before_pids = _snapshot_test_processes()
        verifier = ProjectVerifier()
        with RefinementWorkspace(ADHD_ZIP.read_bytes()) as ws:
            assert ws.root is not None
            res = verifier.verify_project(ws, run_browser_check=True, user_request="Check UI")
            nm_link = ws.root / "frontend" / "node_modules"
            self.assertFalse(nm_link.exists() or _is_link_or_junction(nm_link))

        self.assertFalse(res["browser_check_skipped"])
        self.assertTrue(res["browser_ok"], f"Errors: {res['errors']}")
        self.assertTrue(res["visual_ok"])
        self.assertTrue(res["passed"], f"Errors: {res['errors']}")
        self.assertEqual(res["console_errors"], [])
        self.assertEqual(res["network_errors"], [])
        self.assertEqual(res["details"]["page_errors"], [])
        self.assertIs(res["details"]["dom_empty"], False)
        self.assertIsNotNone(verifier.last_screenshot_bytes)
        assert verifier.last_screenshot_bytes is not None
        self.assertTrue(verifier.last_screenshot_bytes.startswith(PNG_MAGIC))
        self._assert_no_orphan_processes(before_pids)

    @unittest.skipUnless(
        _chromium_available() and ROBOT_ZIP.is_file(),
        "Playwright Chromium or Robot.zip not available",
    )
    def test_robot_baseline_passes_in_browser(self) -> None:
        before_pids = _snapshot_test_processes()
        verifier = ProjectVerifier()
        with RefinementWorkspace(ROBOT_ZIP.read_bytes()) as ws:
            assert ws.root is not None
            res = verifier.verify_project(ws, run_browser_check=True, user_request="Check UI")
            nm_link = ws.root / "frontend" / "node_modules"
            self.assertFalse(nm_link.exists() or _is_link_or_junction(nm_link))

        self.assertFalse(res["browser_check_skipped"])
        self.assertTrue(res["browser_ok"], f"Errors: {res['errors']}")
        self.assertTrue(res["visual_ok"])
        self.assertTrue(res["passed"], f"Errors: {res['errors']}")
        self.assertEqual(res["console_errors"], [])
        self.assertEqual(res["network_errors"], [])
        self.assertEqual(res["details"]["page_errors"], [])
        self.assertIs(res["details"]["dom_empty"], False)
        self.assertIsNotNone(verifier.last_screenshot_bytes)
        assert verifier.last_screenshot_bytes is not None
        self.assertTrue(verifier.last_screenshot_bytes.startswith(PNG_MAGIC))
        self._assert_no_orphan_processes(before_pids)

    @unittest.skipUnless(
        _chromium_available() and ADHD_ZIP.is_file(),
        "Playwright Chromium or ADHDdealing.zip not available",
    )
    def test_injected_react_render_crash_caught(self) -> None:
        before_pids = _snapshot_test_processes()
        verifier = ProjectVerifier()
        with RefinementWorkspace(ADHD_ZIP.read_bytes()) as ws:
            assert ws.root is not None
            ws.edit_file(
                "frontend/src/App.jsx",
                "export default function App() {",
                "export default function App() {\n  throw new Error('boom');\n",
            )
            res = verifier.verify_project(ws, run_browser_check=True, user_request="Check crash")
            nm_link = ws.root / "frontend" / "node_modules"
            self.assertFalse(nm_link.exists() or _is_link_or_junction(nm_link))

        self.assertFalse(res["passed"])
        self.assertFalse(res["browser_ok"])
        self.assertIs(res["details"]["dom_empty"], True)
        self.assertTrue(
            any("boom" in err for err in res["details"]["page_errors"]),
            f"Expected 'boom' in page_errors, got: {res['details']['page_errors']}",
        )
        self._assert_no_orphan_processes(before_pids)

    @unittest.skipUnless(
        _chromium_available() and ADHD_ZIP.is_file(),
        "Playwright Chromium or ADHDdealing.zip not available",
    )
    def test_injected_500_network_error_caught(self) -> None:
        before_pids = _snapshot_test_processes()
        verifier = ProjectVerifier()
        with RefinementWorkspace(ADHD_ZIP.read_bytes()) as ws:
            assert ws.root is not None
            ws.edit_file(
                "backend/app.py",
                'return jsonify({"children": DATASTORE["children"]})',
                'return jsonify({"error": "injected failure"}), 500',
            )
            errors: list[str] = []
            details: dict[str, Any] = {}
            cached_nm = verifier._ensure_node_modules_cache(ws, errors, details)
            venv_python = verifier._ensure_venv_cache(ws, errors, details)
            self.assertIsNotNone(cached_nm, f"Node cache unavailable: {errors}")
            self.assertIsNotNone(venv_python, f"Venv cache unavailable: {errors}")

            res = BrowserVerifier().verify_in_browser(
                ws,
                user_request="Check API failure",
                node_modules_cache=cached_nm,
                venv_python=venv_python,
            )
            nm_link = ws.root / "frontend" / "node_modules"
            self.assertFalse(nm_link.exists() or _is_link_or_junction(nm_link))

        self.assertFalse(res["browser_check_skipped"])
        self.assertFalse(res["browser_ok"])
        self.assertTrue(
            any("500" in err for err in res["network_errors"]),
            f"Expected '500' in network_errors, got: {res['network_errors']}",
        )
        self._assert_no_orphan_processes(before_pids)

    @unittest.skipUnless(
        _chromium_available() and ADHD_ZIP.is_file(),
        "Playwright Chromium or ADHDdealing.zip not available",
    )
    def test_stray_port_5000_request_detected_and_blocked(self) -> None:
        before_pids = _snapshot_test_processes()
        verifier = ProjectVerifier()
        with RefinementWorkspace(ADHD_ZIP.read_bytes()) as ws:
            assert ws.root is not None
            ws.edit_file(
                "frontend/src/service.js",
                "import.meta.env.VITE_API_URL || 'http://localhost:5000'",
                "'http://localhost:5000'",
            )
            res = verifier.verify_project(ws, run_browser_check=True, user_request="Check URL")
            nm_link = ws.root / "frontend" / "node_modules"
            self.assertFalse(nm_link.exists() or _is_link_or_junction(nm_link))

        self.assertFalse(res["browser_check_skipped"])
        self.assertFalse(res["browser_ok"])
        self.assertTrue(
            any("5000" in err for err in res["network_errors"]),
            f"Expected '5000' in network_errors, got: {res['network_errors']}",
        )
        self._assert_no_orphan_processes(before_pids)


if __name__ == "__main__":
    unittest.main()

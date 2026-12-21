"""Unit and baseline integration tests for refinement workspace and Layer 1 verifier."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

APPSERVER_ROOT = Path(__file__).resolve().parent.parent
if str(APPSERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(APPSERVER_ROOT))

from agent.refinement.verifier import ProjectVerifier, _cache_key_lock  # noqa: E402
from agent.refinement.workspace import (  # noqa: E402
    PROTECTED_FILES,
    RefinementWorkspace,
    WorkspaceError,
    _is_link_or_junction,
)

REPO_ROOT = APPSERVER_ROOT.parents[2]
ADHD_ZIP = REPO_ROOT / "_eval" / "baseline" / "ADHDdealing" / "ADHDdealing.zip"
ROBOT_ZIP = REPO_ROOT / "_eval" / "baseline" / "Robot" / "Robot.zip"
DEFAULT_CACHE_DIR = APPSERVER_ROOT / ".refine_cache"


def _make_zip(
    files: dict[str, str | bytes],
    *,
    extra_infos: list[tuple[zipfile.ZipInfo, bytes]] | None = None,
) -> bytes:
    """Create an in-memory ZIP archive from relative path mappings."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, data)
        if extra_infos:
            for info, data in extra_infos:
                zf.writestr(info, data)
    return buf.getvalue()


def _minimal_project_files(
    *,
    app_py: str | None = None,
    requirements_txt: str = "flask\nflask-cors\n",
    package_json: str | None = None,
    app_jsx: str | None = None,
    service_js: str | None = None,
    extra_files: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a minimal valid MOSAIC full-stack project file mapping."""
    files: dict[str, str] = {
        "backend/app.py": app_py
        if app_py is not None
        else (
            "from flask import Flask, jsonify\n\n"
            "app = Flask(__name__)\n\n"
            '@app.route("/api/health", methods=["GET"])\n'
            "def health():\n"
            '    return jsonify({"status": "ok"})\n'
        ),
        "backend/requirements.txt": requirements_txt,
        "frontend/package.json": package_json
        if package_json is not None
        else json.dumps(
            {
                "name": "minimal-mosaic-app",
                "private": True,
                "version": "1.0.0",
                "type": "module",
                "scripts": {"dev": "vite", "build": "vite build"},
                "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
            },
            indent=2,
        )
        + "\n",
        "frontend/index.html": (
            "<!doctype html>\n"
            '<html lang="en">\n'
            "  <head><meta charset=\"UTF-8\" /><title>App</title></head>\n"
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
        "frontend/src/App.jsx": app_jsx
        if app_jsx is not None
        else (
            "import React from 'react';\n\n"
            "export default function App() {\n"
            "  return <div>Hello MOSAIC</div>;\n"
            "}\n"
        ),
        "frontend/src/service.js": service_js
        if service_js is not None
        else (
            "import axios from 'axios';\n\n"
            "const api = axios.create({ baseURL: 'http://localhost:5000' });\n\n"
            "export const getHealth = () => api.get('/api/health');\n"
        ),
    }
    if extra_files:
        files.update(extra_files)
    return files


def _offline_flask_stub_files() -> dict[str, str]:
    """Return tiny pure-stdlib Flask/Werkzeug stubs for offline boot tests."""
    return {
        "backend/flask.py": "class Flask:\n    def __init__(self, name):\n        self.name = name\n",
        "backend/werkzeug/__init__.py": "",
        "backend/werkzeug/serving.py": (
            "def make_server(host, port, app, threaded=True):\n"
            "    raise RuntimeError('stub server should not be reached')\n"
        ),
    }


def _create_dir_link(link_path: Path, target_dir: Path) -> None:
    """Create a real NTFS directory junction on Windows or symlink on POSIX."""
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0 or not _is_link_or_junction(link_path):
            raise OSError(f"mklink /J failed (exit {proc.returncode}): {proc.stdout}")
    else:
        os.symlink(str(target_dir), str(link_path), target_is_directory=True)


def _assert_cache_has_ready_markers(test_case: unittest.TestCase, cache_dir: Path) -> None:
    """Assert cache directory contains .ready markers for both node and venv caches."""
    test_case.assertTrue(cache_dir.is_dir(), f"Expected cache directory to exist: {cache_dir}")
    node_markers = list((cache_dir / "node_cache").glob("*/.ready"))
    venv_markers = list((cache_dir / "venv_cache").glob("*/.ready"))
    test_case.assertTrue(node_markers, "Expected at least one node_cache .ready marker")
    test_case.assertTrue(venv_markers, "Expected at least one venv_cache .ready marker")


class TestRefinementWorkspace(unittest.TestCase):
    """Offline tests for ZIP extraction safety, file operations, diffing, and cleanup."""

    def test_zip_slip_parent_traversal_posix(self) -> None:
        raw = _make_zip({"../evil.txt": "nope"})
        with self.assertRaises(WorkspaceError):
            RefinementWorkspace(raw)

    def test_zip_slip_parent_traversal_windows(self) -> None:
        for bad_name in (r"..\evil.txt", r"a/..\..\evil.txt"):
            with self.subTest(entry=bad_name):
                raw = _make_zip({bad_name: "nope"})
                with self.assertRaises(WorkspaceError):
                    RefinementWorkspace(raw)

    def test_zip_slip_absolute_and_drive_letter(self) -> None:
        for bad_name in (
            "/abs/path.txt",
            r"\abs\path.txt",
            r"C:\evil.txt",
            "C:evil.txt",
            "foo:stream.txt",
        ):
            with self.subTest(entry=bad_name):
                raw = _make_zip({bad_name: "nope"})
                with self.assertRaises(WorkspaceError):
                    RefinementWorkspace(raw)

    def test_zip_symlink_entry_rejected(self) -> None:
        info = zipfile.ZipInfo("frontend/link.txt")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        raw = _make_zip(
            _minimal_project_files(),
            extra_infos=[(info, b"/etc/passwd")],
        )
        with self.assertRaises(WorkspaceError):
            RefinementWorkspace(raw)

    def test_invalid_zip_bytes_rejected(self) -> None:
        with self.assertRaises(WorkspaceError):
            RefinementWorkspace(b"this is definitely not a zip archive")

    def test_single_top_level_wrapper_unwrapped(self) -> None:
        wrapped_files = {
            f"my_app/{rel}": content for rel, content in _minimal_project_files().items()
        }
        wrapped_files["__MACOSX/my_app/._README.md"] = "appledouble"
        wrapped_files["__MACOSX/.DS_Store"] = "noise"
        wrapped_files["my_app/.DS_Store"] = "noise"
        wrapped_files["my_app/frontend/.DS_Store"] = "noise"

        raw = _make_zip(wrapped_files)
        with RefinementWorkspace(raw) as ws:
            listed = ws.list_files()
            self.assertIn("frontend/package.json", listed)
            self.assertIn("backend/app.py", listed)
            self.assertFalse(any(p.startswith("my_app/") for p in listed))
            self.assertFalse(any("__MACOSX" in p for p in listed))
            self.assertFalse(any(p.endswith(".DS_Store") for p in listed))

    def test_list_read_and_line_ranges(self) -> None:
        files = _minimal_project_files(
            extra_files={
                "frontend/node_modules/pkg/index.js": "module.exports = {};\n",
                "frontend/dist/bundle.js": "console.log('built');\n",
                "backend/__pycache__/app.cpython-312.pyc": "fake",
                "backend/helper.pyc": "fake",
                ".venv/bin/python": "fake",
                "backend/notes.txt": "line1\nline2\nline3\nline4\nline5\n",
            }
        )
        with RefinementWorkspace(_make_zip(files)) as ws:
            listed = ws.list_files()
            self.assertEqual(listed, sorted(listed))
            self.assertIn("backend/notes.txt", listed)
            for excluded in (
                "frontend/node_modules/pkg/index.js",
                "frontend/dist/bundle.js",
                "backend/__pycache__/app.cpython-312.pyc",
                "backend/helper.pyc",
                ".venv/bin/python",
            ):
                self.assertNotIn(excluded, listed)

            self.assertEqual(
                ws.read_file("backend/notes.txt"),
                "line1\nline2\nline3\nline4\nline5\n",
            )
            self.assertEqual(ws.read_file("backend/notes.txt", 2, 4), "line2\nline3\nline4")
            self.assertEqual(
                ws.read_file("backend/notes.txt", 0, None),
                "line1\nline2\nline3\nline4\nline5\n",
            )
            self.assertEqual(ws.read_file("backend/notes.txt", 3, 0), "line3\nline4\nline5")

            with self.assertRaises(WorkspaceError):
                ws.read_file("backend/does_not_exist.txt")
            with self.assertRaises(WorkspaceError):
                ws.read_file("backend/notes.txt", 4, 2)
            with self.assertRaises(WorkspaceError):
                ws.read_file("backend/notes.txt", -1, 2)
            with self.assertRaises(WorkspaceError):
                ws.read_file("../x")

    def test_search_code_plain_regex_and_cap(self) -> None:
        files = _minimal_project_files(
            extra_files={
                "backend/extra.py": (
                    "ITEM_1 = 'alpha'\n"
                    "ITEM_2 = 'alpha'\n"
                    "ITEM_3 = 'beta'\n"
                    "ITEM_4 = 'alpha'\n"
                )
            }
        )
        with RefinementWorkspace(_make_zip(files)) as ws:
            plain = ws.search_code("alpha")
            self.assertEqual(len(plain), 3)
            self.assertEqual(plain[0]["path"], "backend/extra.py")
            self.assertEqual(plain[0]["line"], 1)
            self.assertIn("alpha", plain[0]["text"])

            regex = ws.search_code(r"ITEM_[23]\s*=", is_regex=True)
            self.assertEqual([r["line"] for r in regex], [2, 3])

            capped = ws.search_code("alpha", max_results=2)
            self.assertEqual(len(capped), 2)

            with self.assertRaises(WorkspaceError):
                ws.search_code("")
            with self.assertRaises(WorkspaceError):
                ws.search_code("[unclosed", is_regex=True)

    def test_edit_file_unique_zero_and_multiple_matches(self) -> None:
        files = _minimal_project_files(
            extra_files={
                "backend/sample.py": "x = 1\ny = 2\nz = 1\n",
            }
        )
        with RefinementWorkspace(_make_zip(files)) as ws:
            meta = ws.edit_file("backend/sample.py", "y = 2", "y = 20\nw = 30")
            self.assertEqual(meta["path"], "backend/sample.py")
            self.assertEqual(meta["occurrences_replaced"], 1)
            self.assertEqual(meta["lines_before"], 3)
            self.assertEqual(meta["lines_after"], 4)
            self.assertIn("y = 20\nw = 30", ws.read_file("backend/sample.py"))

            with self.assertRaises(WorkspaceError):
                ws.edit_file("backend/sample.py", "not present", "replacement")
            with self.assertRaises(WorkspaceError):
                ws.edit_file("backend/sample.py", "= 1", "= 9")
            with self.assertRaises(WorkspaceError):
                ws.edit_file("backend/sample.py", "", "replacement")

    def test_write_file_create_update_and_guards(self) -> None:
        with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
            created = ws.write_file("frontend/src/components/Badge.jsx", "export const Badge = () => null;\n")
            self.assertTrue(created["created"])
            self.assertEqual(created["path"], "frontend/src/components/Badge.jsx")
            self.assertGreater(created["bytes_written"], 0)

            updated = ws.write_file("frontend/src/components/Badge.jsx", "export const Badge = () => 'ok';\n")
            self.assertFalse(updated["created"])
            self.assertEqual(
                ws.read_file("frontend/src/components/Badge.jsx"),
                "export const Badge = () => 'ok';\n",
            )

            with self.assertRaises(WorkspaceError):
                ws.write_file("../escape.txt", "nope")
            with self.assertRaises(WorkspaceError):
                ws.write_file("node_modules/pkg/index.js", "nope")

    def test_delete_file_protects_all_core_files(self) -> None:
        files = _minimal_project_files(
            extra_files={"frontend/src/Helper.jsx": "export const Helper = () => null;\n"}
        )
        with RefinementWorkspace(_make_zip(files)) as ws:
            assert ws.root is not None
            for protected in sorted(PROTECTED_FILES):
                with self.subTest(protected=protected):
                    self.assertTrue((ws.root / protected).is_file())
                    with self.assertRaises(WorkspaceError):
                        ws.delete_file(protected)
                    self.assertTrue((ws.root / protected).is_file())

            result = ws.delete_file("frontend/src/Helper.jsx")
            self.assertEqual(result, {"path": "frontend/src/Helper.jsx", "deleted": True})
            self.assertFalse((ws.root / "frontend/src/Helper.jsx").exists())

    def test_compute_diff_summary_exact_counts(self) -> None:
        files = _minimal_project_files(
            extra_files={
                "backend/mod.txt": "alpha\nbeta\ngamma\n",
                "backend/remove_me.txt": "gone1\ngone2\n",
            }
        )
        with RefinementWorkspace(_make_zip(files)) as ws:
            ws.edit_file("backend/mod.txt", "beta", "BETA_1\nBETA_2")
            ws.write_file("backend/added.txt", "new1\nnew2\nnew3\n")
            ws.delete_file("backend/remove_me.txt")

            changed, summary = ws.compute_diff_summary()
            self.assertEqual(
                changed,
                ["backend/added.txt", "backend/mod.txt", "backend/remove_me.txt"],
            )
            self.assertEqual(
                summary,
                {
                    "files_modified": 1,
                    "files_added": 1,
                    "files_deleted": 1,
                    "lines_added": 5,
                    "lines_removed": 3,
                },
            )

    def test_repackage_zip_excludes_artifacts_and_keeps_edits(self) -> None:
        files = _minimal_project_files(
            extra_files={"frontend/.env": "VITE_API_URL=http://localhost:5000\n"}
        )
        with RefinementWorkspace(_make_zip(files)) as ws:
            assert ws.root is not None
            for fake_rel, content in (
                ("node_modules/x/index.js", "fake"),
                ("dist/bundle.js", "fake"),
                (".venv/bin/python", "fake"),
                ("backend/__pycache__/a.pyc", "fake"),
            ):
                target = ws.root / fake_rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

            ws.edit_file("frontend/src/App.jsx", "Hello MOSAIC", "Hello Refined MOSAIC")
            packed = ws.repackage_zip()

        with zipfile.ZipFile(io.BytesIO(packed), "r") as zf:
            names = set(zf.namelist())
            for excluded in (
                "node_modules/x/index.js",
                "dist/bundle.js",
                ".venv/bin/python",
                "backend/__pycache__/a.pyc",
            ):
                self.assertNotIn(excluded, names)

            self.assertIn("frontend/.env", names)
            self.assertEqual(
                zf.read("frontend/.env").decode("utf-8"),
                "VITE_API_URL=http://localhost:5000\n",
            )
            self.assertIn("Hello Refined MOSAIC", zf.read("frontend/src/App.jsx").decode("utf-8"))

    def test_cleanup_unlinks_junction_without_harming_cache(self) -> None:
        ext_cache = Path(tempfile.mkdtemp(prefix="mosaic_test_ext_cache_"))
        try:
            sentinel = ext_cache / "sentinel.txt"
            sentinel.write_text("do-not-delete", encoding="utf-8")

            ws = RefinementWorkspace(_make_zip(_minimal_project_files()))
            assert ws.root is not None
            ws_root = ws.root

            registered_link = ws_root / "frontend" / "node_modules"
            extra_link = ws_root / "extra_link"
            _create_dir_link(registered_link, ext_cache)
            ws.register_external_link(registered_link)
            _create_dir_link(extra_link, ext_cache)

            self.assertTrue(_is_link_or_junction(registered_link))
            self.assertTrue(_is_link_or_junction(extra_link))

            ws.cleanup()
            self.assertFalse(ws_root.exists())
            self.assertTrue(ext_cache.is_dir())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-delete")

            # Calling cleanup() a second time must be idempotent.
            ws.cleanup()
            self.assertTrue(sentinel.is_file())
        finally:
            shutil.rmtree(ext_cache, ignore_errors=True)

    def test_zip_unc_null_byte_and_entry_limit_rejected(self) -> None:
        for bad_name in ("\\\\server\\share\\evil.txt", "//server/share/evil.txt"):
            info = zipfile.ZipInfo(bad_name)
            data = _make_zip({}, extra_infos=[(info, b"x")])
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(WorkspaceError):
                    RefinementWorkspace(data)

        # Python's zipfile truncates filenames at '\x00' on both write and read,
        # so test _validate_zip_entry directly plus the workspace path guard.
        from agent.refinement.workspace import _validate_zip_entry

        null_info = zipfile.ZipInfo("placeholder")
        null_info.filename = "a\x00b.txt"
        with self.assertRaises(WorkspaceError):
            _validate_zip_entry(null_info)

        with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
            with self.assertRaises(WorkspaceError):
                ws.read_file("a\x00b.txt")

        too_many = {f"src/f{i}.txt": "x" for i in range(501)}
        with self.assertRaises(WorkspaceError):
            RefinementWorkspace(_make_zip(too_many))

    @unittest.skipUnless(os.name == "nt", "Windows NTFS case-insensitivity guard test")
    def test_windows_case_insensitive_protected_and_excluded_guards(self) -> None:
        with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
            with self.assertRaises(WorkspaceError):
                ws.delete_file("BACKEND/APP.PY")
            with self.assertRaises(WorkspaceError):
                ws.delete_file("frontend/src/app.jsx")
            with self.assertRaises(WorkspaceError):
                ws.write_file("NODE_MODULES/pkg/index.js", "bad")
            assert ws.root is not None
            self.assertTrue((ws.root / "backend" / "app.py").is_file())


class TestProjectVerifierOffline(unittest.TestCase):
    """Fast offline Layer 1 verifier tests using minimal synthetic projects."""

    def test_valid_minimal_project_passes_static_checks(self) -> None:
        verifier = ProjectVerifier()
        with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=False)
        self.assertTrue(res["passed"])
        self.assertTrue(res["syntax_ok"])
        self.assertTrue(res["vite_build_ok"])
        self.assertTrue(res["backend_boot_ok"])
        self.assertTrue(res["route_alignment_ok"])
        self.assertTrue(res["details"]["browser_check_skipped"])

    def test_phase2_browser_check_delegates_to_browser_verifier(self) -> None:
        fake_png = b"\x89PNG\r\n\x1a\nfake"
        fake_bv = mock.MagicMock()
        fake_bv.verify_in_browser.return_value = {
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
        verifier = ProjectVerifier(browser_verifier=fake_bv)
        transient_out: dict[str, object] = {}
        with RefinementWorkspace(_make_zip(_minimal_project_files())) as ws:
            res = verifier.verify_project(
                ws,
                run_build=False,
                run_backend_boot=False,
                run_browser_check=True,
                user_request="Check layout",
                transient_out=transient_out,
            )
            self.assertTrue(res["passed"])
            self.assertTrue(res["browser_ok"])
            self.assertTrue(res["visual_ok"])
            self.assertFalse(res["browser_check_skipped"])
            self.assertFalse(res["details"]["browser_check_skipped"])
            self.assertEqual(res["visual_summary"], "Rendered cleanly.")
            self.assertNotIn("screenshot_bytes", res)
            self.assertNotIn("screenshot_bytes", res["details"])
            self.assertEqual(transient_out.get("screenshot_bytes"), fake_png)
            self.assertEqual(verifier.last_screenshot_bytes, fake_png)
            fake_bv.verify_in_browser.assert_called_once()
            self.assertEqual(
                fake_bv.verify_in_browser.call_args.kwargs.get("user_request"),
                "Check layout",
            )

            for fail_key in ("browser_ok", "visual_ok"):
                with self.subTest(fail_key=fail_key):
                    fail_payload = {
                        "browser_ok": True,
                        "visual_ok": True,
                        "browser_check_skipped": False,
                        "dom_empty": False,
                        "console_errors": [],
                        "page_errors": [],
                        "network_errors": [],
                        "visual_summary": "Issue detected.",
                        "visual_issues": ["Layout overlap"] if fail_key == "visual_ok" else [],
                        "screenshot_bytes": None,
                    }
                    fail_payload[fail_key] = False
                    fake_bv.verify_in_browser.return_value = fail_payload
                    fail_res = verifier.verify_project(
                        ws,
                        run_build=False,
                        run_backend_boot=False,
                        run_browser_check=True,
                    )
                    self.assertFalse(fail_res["passed"])
                    self.assertFalse(fail_res[fail_key])

    def test_broken_python_syntax_fails(self) -> None:
        files = _minimal_project_files(app_py="def broken(:\n    pass\n")
        verifier = ProjectVerifier()
        with RefinementWorkspace(_make_zip(files)) as ws:
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=False)
        self.assertFalse(res["passed"])
        self.assertFalse(res["syntax_ok"])
        self.assertTrue(
            any(err["path"] == "backend/app.py" for err in res["details"]["syntax_errors"])
        )

    def test_broken_jsx_syntax_fails(self) -> None:
        files = _minimal_project_files(
            app_jsx="export default function App() { return (<div>broken; }\n"
        )
        verifier = ProjectVerifier()
        with RefinementWorkspace(_make_zip(files)) as ws:
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=False)
        self.assertFalse(res["passed"])
        self.assertFalse(res["syntax_ok"])
        self.assertTrue(
            any(err["path"] == "frontend/src/App.jsx" for err in res["details"]["syntax_errors"])
        )

    def test_broken_json_fails(self) -> None:
        files = _minimal_project_files(package_json='{"name": "bad", }\n')
        verifier = ProjectVerifier()
        with RefinementWorkspace(_make_zip(files)) as ws:
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=False)
        self.assertFalse(res["passed"])
        self.assertFalse(res["syntax_ok"])
        self.assertTrue(
            any(err["path"] == "frontend/package.json" for err in res["details"]["syntax_errors"])
        )

    def test_undefined_install_dependencies_warns_without_failing_syntax(self) -> None:
        files = _minimal_project_files(
            app_py=(
                "from flask import Flask, jsonify\n\n"
                "_install_dependencies()\n"
                "app = Flask(__name__)\n\n"
                '@app.route("/api/health", methods=["GET"])\n'
                "def health():\n"
                '    return jsonify({"status": "ok"})\n'
            )
        )
        verifier = ProjectVerifier()
        with RefinementWorkspace(_make_zip(files)) as ws:
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=False)
        self.assertTrue(res["syntax_ok"])
        self.assertTrue(
            any("_install_dependencies" in w for w in res["details"]["warnings"]),
            f"Expected _install_dependencies warning, got: {res['details']['warnings']}",
        )

    def test_route_mismatch_path_and_method_caught(self) -> None:
        files = _minimal_project_files(
            app_py=(
                "from flask import Flask, jsonify\n\n"
                "app = Flask(__name__)\n\n"
                '@app.route("/api/create", methods=["POST"])\n'
                "def create_item():\n"
                '    return jsonify({"created": True})\n'
            ),
            service_js=(
                "import axios from 'axios';\n"
                "const api = axios.create({ baseURL: 'http://localhost:5000' });\n"
                "export const missing = () => api.get('/api/missing');\n"
                "export const wrongMethod = () => api.get('/api/create');\n"
            ),
        )
        verifier = ProjectVerifier()
        with RefinementWorkspace(_make_zip(files)) as ws:
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=False)
        self.assertFalse(res["passed"])
        self.assertFalse(res["route_alignment_ok"])
        missing = res["details"]["missing_routes"]
        self.assertIn("GET /api/missing", missing)
        self.assertIn("GET /api/create", missing)

    def test_parameterized_route_alignment_passes(self) -> None:
        files = _minimal_project_files(
            app_py=(
                "from flask import Flask, jsonify\n\n"
                "app = Flask(__name__)\n\n"
                '@app.route("/api/items/<int:item_id>", methods=["GET", "DELETE"])\n'
                "def item_detail(item_id):\n"
                '    return jsonify({"id": item_id})\n'
            ),
            service_js=(
                "import axios from 'axios';\n"
                "const API_URL = 'http://localhost:5000';\n"
                "const api = axios.create({ baseURL: API_URL });\n"
                "export const getItem = (id) => api.get(`/api/items/${id}`);\n"
                "export const deleteItem = (id) => axios.delete(`${API_URL}/api/items/${id}`);\n"
            ),
        )
        verifier = ProjectVerifier()
        with RefinementWorkspace(_make_zip(files)) as ws:
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=False)
        self.assertTrue(res["passed"])
        self.assertTrue(res["route_alignment_ok"])

    def test_flask_startup_crash_fails_backend_boot(self) -> None:
        tmp_cache = Path(tempfile.mkdtemp(prefix="mosaic_test_verifier_cache_"))
        try:
            files = _minimal_project_files(
                app_py='raise RuntimeError("boom")\n',
                requirements_txt="",
                extra_files=_offline_flask_stub_files(),
            )
            verifier = ProjectVerifier(cache_dir=tmp_cache, boot_timeout=15)
            with RefinementWorkspace(_make_zip(files)) as ws:
                res = verifier.verify_project(ws, run_build=False, run_backend_boot=True)
            self.assertFalse(res["passed"])
            self.assertFalse(res["backend_boot_ok"])
            self.assertIn("boom", res["details"]["boot_log_tail"])
        finally:
            shutil.rmtree(tmp_cache, ignore_errors=True)

    def test_cache_key_lock_serializes_concurrent_threads_and_handles_timeout(self) -> None:
        tmp_cache = Path(tempfile.mkdtemp(prefix="mosaic_test_lock_cache_"))
        try:
            active = 0
            max_active = 0
            counter_lock = threading.Lock()
            order: list[str] = []

            def worker(label: str) -> None:
                nonlocal active, max_active
                with _cache_key_lock(tmp_cache, "node_abc", timeout=5.0):
                    with counter_lock:
                        active += 1
                        max_active = max(max_active, active)
                        order.append(f"enter-{label}")
                    time.sleep(0.15)
                    with counter_lock:
                        order.append(f"exit-{label}")
                        active -= 1

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(worker, "1")
                f2 = pool.submit(worker, "2")
                f1.result(timeout=10)
                f2.result(timeout=10)

            self.assertEqual(max_active, 1)
            self.assertEqual(len(order), 4)
            self.assertTrue(order[1].startswith("exit-"))

            entered = threading.Event()
            release = threading.Event()

            def holder() -> None:
                with _cache_key_lock(tmp_cache, "node_timeout", timeout=5.0):
                    entered.set()
                    release.wait(timeout=5.0)

            t = threading.Thread(target=holder)
            t.start()
            try:
                self.assertTrue(entered.wait(timeout=2.0))
                with self.assertRaises(TimeoutError):
                    with _cache_key_lock(tmp_cache, "node_timeout", timeout=0.15):
                        pass
            finally:
                release.set()
                t.join(timeout=5.0)
        finally:
            shutil.rmtree(tmp_cache, ignore_errors=True)

    def test_concurrent_backend_cache_miss_builds_venv_once(self) -> None:
        tmp_cache = Path(tempfile.mkdtemp(prefix="mosaic_test_concurrent_venv_"))
        try:
            files = _minimal_project_files(
                app_py='raise RuntimeError("boom")\n',
                requirements_txt="",
                extra_files=_offline_flask_stub_files(),
            )
            zip_bytes = _make_zip(files)
            venv_calls = 0
            count_lock = threading.Lock()
            real_run = subprocess.run

            def counting_run(cmd, *args, **kwargs):
                nonlocal venv_calls
                if isinstance(cmd, (list, tuple)) and "-m" in cmd and "venv" in cmd:
                    with count_lock:
                        venv_calls += 1
                    time.sleep(0.1)
                return real_run(cmd, *args, **kwargs)

            def run_once():
                verifier = ProjectVerifier(cache_dir=tmp_cache, boot_timeout=15)
                with RefinementWorkspace(zip_bytes) as ws:
                    return verifier.verify_project(ws, run_build=False, run_backend_boot=True)

            with mock.patch("agent.refinement.verifier.subprocess.run", side_effect=counting_run):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(run_once)
                    f2 = pool.submit(run_once)
                    r1 = f1.result(timeout=60)
                    r2 = f2.result(timeout=60)

            self.assertEqual(venv_calls, 1)
            hits = sorted([r1["details"]["venv_cache_hit"], r2["details"]["venv_cache_hit"]])
            self.assertEqual(hits, [False, True])
            self.assertIn("boom", r1["details"]["boot_log_tail"])
            self.assertIn("boom", r2["details"]["boot_log_tail"])
            self.assertTrue(list((tmp_cache / "venv_cache").glob("*/.ready")))
        finally:
            shutil.rmtree(tmp_cache, ignore_errors=True)

    def test_flask_missing_app_instance_fails_backend_boot(self) -> None:
        tmp_cache = Path(tempfile.mkdtemp(prefix="mosaic_test_verifier_cache_"))
        try:
            files = _minimal_project_files(
                app_py="def helper():\n    return 42\n",
                requirements_txt="",
                extra_files=_offline_flask_stub_files(),
            )
            verifier = ProjectVerifier(cache_dir=tmp_cache, boot_timeout=15)
            with RefinementWorkspace(_make_zip(files)) as ws:
                res = verifier.verify_project(ws, run_build=False, run_backend_boot=True)
            self.assertFalse(res["passed"])
            self.assertFalse(res["backend_boot_ok"])
        finally:
            shutil.rmtree(tmp_cache, ignore_errors=True)


class TestProjectVerifierBaseline(unittest.TestCase):
    """End-to-end Layer 1 verifier tests against real baseline MOSAIC ZIP archives."""

    @unittest.skipUnless(ADHD_ZIP.is_file(), "ADHDdealing.zip baseline fixture not present")
    def test_adhddealing_passes_and_second_run_hits_cache(self) -> None:
        raw_zip = ADHD_ZIP.read_bytes()
        verifier = ProjectVerifier()

        with RefinementWorkspace(raw_zip) as ws1:
            assert ws1.root is not None
            res1 = verifier.verify_project(ws1)
            nm_link1 = ws1.root / "frontend" / "node_modules"
            self.assertFalse(nm_link1.exists() or _is_link_or_junction(nm_link1))

        self.assertTrue(res1["passed"], f"Run 1 failed: {res1['errors']}")
        self.assertTrue(res1["syntax_ok"])
        self.assertTrue(res1["vite_build_ok"])
        self.assertTrue(res1["backend_boot_ok"])
        self.assertTrue(res1["route_alignment_ok"])
        self.assertTrue(res1["details"]["browser_check_skipped"])
        probed1 = {p["route"]: p["status"] for p in res1["details"]["probed_routes"]}
        self.assertEqual(probed1.get("/api/children"), 200)

        with RefinementWorkspace(raw_zip) as ws2:
            res2 = verifier.verify_project(ws2)

        self.assertTrue(res2["passed"], f"Run 2 failed: {res2['errors']}")
        self.assertIs(res2["details"]["node_cache_hit"], True)
        self.assertIs(res2["details"]["venv_cache_hit"], True)
        _assert_cache_has_ready_markers(self, DEFAULT_CACHE_DIR)

    @unittest.skipUnless(ROBOT_ZIP.is_file(), "Robot.zip baseline fixture not present")
    def test_robot_passes_and_second_run_hits_cache(self) -> None:
        raw_zip = ROBOT_ZIP.read_bytes()
        verifier = ProjectVerifier()

        with RefinementWorkspace(raw_zip) as ws1:
            assert ws1.root is not None
            res1 = verifier.verify_project(ws1)
            nm_link1 = ws1.root / "frontend" / "node_modules"
            self.assertFalse(nm_link1.exists() or _is_link_or_junction(nm_link1))

        self.assertTrue(res1["passed"], f"Run 1 failed: {res1['errors']}")
        self.assertTrue(res1["syntax_ok"])
        self.assertTrue(res1["vite_build_ok"])
        self.assertTrue(res1["backend_boot_ok"])
        self.assertTrue(res1["route_alignment_ok"])
        probed1 = {p["route"]: p["status"] for p in res1["details"]["probed_routes"]}
        self.assertEqual(probed1.get("/api/status"), 200)

        with RefinementWorkspace(raw_zip) as ws2:
            res2 = verifier.verify_project(ws2)

        self.assertTrue(res2["passed"], f"Run 2 failed: {res2['errors']}")
        self.assertIs(res2["details"]["node_cache_hit"], True)
        self.assertIs(res2["details"]["venv_cache_hit"], True)
        _assert_cache_has_ready_markers(self, DEFAULT_CACHE_DIR)

    @unittest.skipUnless(ADHD_ZIP.is_file(), "ADHDdealing.zip baseline fixture not present")
    def test_injected_vite_build_failure_on_adhddealing(self) -> None:
        verifier = ProjectVerifier()
        with RefinementWorkspace(ADHD_ZIP.read_bytes()) as ws:
            original = ws.read_file("frontend/src/App.jsx")
            ws.write_file(
                "frontend/src/App.jsx",
                "import MissingThing from './does-not-exist-module';\n" + original,
            )
            res = verifier.verify_project(ws, run_build=True, run_backend_boot=False)

        self.assertFalse(res["passed"])
        self.assertFalse(res["vite_build_ok"])
        self.assertTrue(res["details"]["build_output_tail"])
        self.assertTrue(
            list((DEFAULT_CACHE_DIR / "node_cache").glob("*/.ready")),
            "Expected node_cache to remain intact after cleanup",
        )

    @unittest.skipUnless(ADHD_ZIP.is_file(), "ADHDdealing.zip baseline fixture not present")
    def test_injected_flask_crash_on_adhddealing(self) -> None:
        verifier = ProjectVerifier()
        with RefinementWorkspace(ADHD_ZIP.read_bytes()) as ws:
            original = ws.read_file("backend/app.py")
            ws.write_file("backend/app.py", "1 / 0\n" + original)
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=True)

        self.assertFalse(res["passed"])
        self.assertFalse(res["backend_boot_ok"])

    @unittest.skipUnless(ADHD_ZIP.is_file(), "ADHDdealing.zip baseline fixture not present")
    def test_injected_route_mismatch_on_adhddealing(self) -> None:
        verifier = ProjectVerifier()
        with RefinementWorkspace(ADHD_ZIP.read_bytes()) as ws:
            original = ws.read_file("frontend/src/service.js")
            ws.write_file(
                "frontend/src/service.js",
                original + "\nexport const badCall = () => api.get('/api/does-not-exist');\n",
            )
            res = verifier.verify_project(ws, run_build=False, run_backend_boot=False)

        self.assertFalse(res["passed"])
        self.assertFalse(res["route_alignment_ok"])
        self.assertIn("GET /api/does-not-exist", res["details"]["missing_routes"])


if __name__ == "__main__":
    unittest.main()

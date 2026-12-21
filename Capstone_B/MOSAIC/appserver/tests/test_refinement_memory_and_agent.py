"""Unit and optional live tests for refinement memory, tools, and ADK service."""

from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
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
from agent.refinement import (  # noqa: E402
    ProjectVerifier,
    RefinementService,
    RefinementTools,
    RefinementWorkspace,
    WorkspaceError,
)
from agent.refinement.refiner import MAX_HISTORY_TURNS, compute_static_evaluation  # noqa: E402
from config import CONFIG  # noqa: E402

REPO_ROOT = APPSERVER_ROOT.parents[2]
ADHD_ZIP = REPO_ROOT / "_eval" / "baseline" / "ADHDdealing" / "ADHDdealing.zip"

TEST_COLL_NAME = "test_opl_docs"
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
REQUIRED_HISTORY_EXCLUSIONS = (
    "generated_code",
    "original_generated_code",
    "refinement_snapshots",
    "refinement_screenshots",
)


def _make_zip(files: dict[str, str | bytes]) -> bytes:
    """Create an in-memory ZIP archive from relative path mappings."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, data)
    return buf.getvalue()


def _minimal_project_files(
    *,
    app_py: str | None = None,
    app_jsx: str | None = None,
    extra_files: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a minimal valid MOSAIC full-stack project file mapping."""
    files: dict[str, str] = {
        "backend/app.py": (
            app_py
            if app_py is not None
            else (
                "from flask import Flask, jsonify\n"
                "from flask_cors import CORS\n\n"
                "app = Flask(__name__)\n"
                "CORS(app)\n\n"
                '@app.route("/api/health", methods=["GET"])\n'
                "def health():\n"
                '    return jsonify({"status": "ok"})\n'
            )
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
            app_jsx
            if app_jsx is not None
            else (
                "import React, { useEffect, useState } from 'react';\n"
                "import { getHealth } from './service';\n\n"
                "export default function App() {\n"
                "  const [status, setStatus] = useState('loading');\n"
                "  useEffect(() => {\n"
                "    getHealth().then((res) => setStatus(res.data.status));\n"
                "  }, []);\n"
                "  return <div>Hello MOSAIC: {status}</div>;\n"
                "}\n"
            )
        ),
        "frontend/src/service.js": (
            "import axios from 'axios';\n\n"
            "const API_URL = 'http://localhost:5000';\n"
            "const api = axios.create({ baseURL: API_URL });\n\n"
            "export const getHealth = () => api.get('/api/health');\n"
        ),
    }
    if extra_files:
        files.update(extra_files)
    return files


def _make_eval(
    overall: float,
    graph: float,
    syntax: float,
    executable: float,
) -> dict[str, float]:
    return {
        "overall_score": overall,
        "graph_coverage_score": graph,
        "syntax_score": syntax,
        "exec_score": executable,
    }


def _make_history_entry(
    prompt: str,
    *,
    assistant_message: str = "Applied change.",
    changed_files: list[str] | None = None,
    passed: bool = True,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "user_message": prompt,
        "assistant_message": assistant_message,
        "changed_files": (
            list(changed_files) if changed_files is not None else ["frontend/src/App.jsx"]
        ),
        "diff_summary": {
            "files_modified": 1,
            "files_added": 0,
            "files_deleted": 0,
            "lines_added": 1,
            "lines_removed": 1,
        },
        "verification": {
            "passed": passed,
            "syntax_ok": passed,
            "vite_build_ok": passed,
            "backend_boot_ok": passed,
            "route_alignment_ok": passed,
            "summary": "All checks passed." if passed else "Verification failed.",
            "errors": list(errors or []),
        },
        "duration_seconds": 0.5,
        "tool_calls_count": 2,
    }


def _contains_bytes(obj: Any) -> bool:
    """Recursively check whether any nested value is raw bytes/bytearray."""
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return True
    if isinstance(obj, dict):
        return any(_contains_bytes(v) for v in obj.values())
    if isinstance(obj, (list, tuple, set)):
        return any(_contains_bytes(v) for v in obj)
    return False


def _match_value(doc_val: Any, query_val: Any) -> bool:
    if isinstance(query_val, ObjectId):
        return isinstance(doc_val, ObjectId) and doc_val == query_val
    return doc_val == query_val


def _get_dotted(doc: dict[str, Any], path: str) -> tuple[bool, Any]:
    cur: Any = doc
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _set_dotted(doc: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        if part not in cur or not isinstance(cur[part], dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def _apply_projection(doc: dict[str, Any], projection: dict[str, Any] | None) -> dict[str, Any]:
    """Apply MongoDB-style inclusion or exclusion projection on a deep copy."""
    if projection is None:
        return copy.deepcopy(doc)

    inclusion_keys = [k for k, v in projection.items() if k != "_id" and v]
    if inclusion_keys:
        result: dict[str, Any] = {}
        if "_id" in doc and projection.get("_id", 1) != 0:
            result["_id"] = copy.deepcopy(doc["_id"])
        for key in inclusion_keys:
            found, val = _get_dotted(doc, key)
            if found:
                _set_dotted(result, key, copy.deepcopy(val))
        return result

    result = copy.deepcopy(doc)
    for key, val in projection.items():
        if not val:
            parts = key.split(".")
            cur: Any = result
            for part in parts[:-1]:
                if not isinstance(cur, dict) or part not in cur:
                    cur = None
                    break
                cur = cur[part]
            if isinstance(cur, dict):
                cur.pop(parts[-1], None)
    return result


class _FakeUpdateResult:
    def __init__(self, matched_count: int, modified_count: int) -> None:
        self.matched_count = matched_count
        self.modified_count = modified_count


class FakeCollection:
    """In-memory MongoDB-like collection with deep-copy isolation and projections."""

    def __init__(self, docs: list[dict[str, Any]] | None = None) -> None:
        self._docs: list[dict[str, Any]] = [copy.deepcopy(d) for d in (docs or [])]
        self.last_find_projection: dict[str, Any] | None = None
        self._lock = threading.RLock()

    def insert_one(self, doc: dict[str, Any]) -> Any:
        with self._lock:
            stored = copy.deepcopy(doc)
            if "_id" not in stored:
                stored["_id"] = ObjectId()
            self._docs.append(stored)
            return SimpleNamespace(inserted_id=stored["_id"])

    def _find_raw(self, query: dict[str, Any]) -> dict[str, Any] | None:
        for doc in self._docs:
            matched = True
            for key, expected in query.items():
                found, actual = _get_dotted(doc, key)
                if not found or not _match_value(actual, expected):
                    matched = False
                    break
            if matched:
                return doc
        return None

    def find_one(
        self,
        query: dict[str, Any],
        projection: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            self.last_find_projection = copy.deepcopy(projection)
            doc = self._find_raw(query)
            if doc is None:
                return None
            return _apply_projection(doc, projection)

    def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> _FakeUpdateResult:
        with self._lock:
            doc = self._find_raw(query)
            if doc is None:
                return _FakeUpdateResult(0, 0)

            for key, val in update.get("$set", {}).items():
                _set_dotted(doc, key, copy.deepcopy(val))

            for key, val in update.get("$inc", {}).items():
                found, current = _get_dotted(doc, key)
                base = current if (found and current is not None) else 0
                _set_dotted(doc, key, base + val)

            for key, val in update.get("$push", {}).items():
                found, current = _get_dotted(doc, key)
                if not found or not isinstance(current, list):
                    current = []
                    _set_dotted(doc, key, current)
                if isinstance(val, dict) and "$each" in val:
                    current.extend(copy.deepcopy(item) for item in val["$each"])
                else:
                    current.append(copy.deepcopy(val))

            return _FakeUpdateResult(1, 1)

    def raw_doc(self, opl_id: str | ObjectId) -> dict[str, Any] | None:
        """Return a deep copy of a stored document for test assertions."""
        oid = ObjectId(opl_id) if not isinstance(opl_id, ObjectId) else opl_id
        return self.find_one({"_id": oid})


class FakeDatabase:
    """In-memory MongoDB-like database returning named FakeCollection instances."""

    def __init__(self, initial: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self._collections: dict[str, FakeCollection] = {
            name: FakeCollection(docs) for name, docs in (initial or {}).items()
        }

    def get_collection(self, name: str) -> FakeCollection:
        if name not in self._collections:
            self._collections[name] = FakeCollection()
        return self._collections[name]


class FakeVerifier:
    """Deterministic fake ProjectVerifier that records calls."""

    def __init__(
        self,
        *,
        passed: bool = True,
        errors: list[str] | None = None,
        summary: str | None = None,
    ) -> None:
        self.passed = passed
        self.errors = list(errors or ([] if passed else ["Build failed: syntax error"]))
        self.summary = summary or (
            "All checks passed." if passed else "Verification failed."
        )
        self.calls: list[dict[str, Any]] = []

    def verify_project(
        self,
        workspace: RefinementWorkspace,
        *,
        run_build: bool = True,
        run_backend_boot: bool = True,
        run_browser_check: bool = False,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "root": workspace.root,
                "run_build": run_build,
                "run_backend_boot": run_backend_boot,
                "run_browser_check": run_browser_check,
            }
        )
        return {
            "passed": self.passed,
            "syntax_ok": self.passed,
            "vite_build_ok": self.passed,
            "backend_boot_ok": self.passed,
            "route_alignment_ok": self.passed,
            "summary": self.summary,
            "errors": list(self.errors),
            "details": {
                "syntax_errors": [],
                "missing_routes": [],
                "probed_routes": [],
                "warnings": [],
                "browser_check_skipped": not run_browser_check,
            },
        }


class FakeSessionService:
    """Minimal fake ADK 2.1.0 session service."""

    def __init__(self) -> None:
        self.sessions: list[dict[str, Any]] = []

    def create_session_sync(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        state: dict[str, Any] | None = None,
    ) -> Any:
        record = {
            "app_name": app_name,
            "user_id": user_id,
            "session_id": session_id,
            "state": copy.deepcopy(state or {}),
        }
        self.sessions.append(record)
        return SimpleNamespace(id=session_id)


def _make_adk_event(*parts: tuple[str, bool]) -> Any:
    """Build a fake ADK event from (text, is_thought) tuples."""
    return SimpleNamespace(
        content=SimpleNamespace(
            parts=[SimpleNamespace(text=text, thought=thought) for text, thought in parts]
        )
    )


class FakeRunner:
    """Minimal fake ADK 2.1.0 runner executing a scripted handler."""

    def __init__(
        self,
        *,
        tools_by_name: dict[str, Callable[..., Any]],
        script: Callable[[dict[str, Callable[..., Any]], str], list[Any]],
        captured_prompts: list[str] | None = None,
    ) -> None:
        self.session_service = FakeSessionService()
        self._tools_by_name = tools_by_name
        self._script = script
        self._captured_prompts = captured_prompts if captured_prompts is not None else []

    def run(
        self,
        *,
        user_id: str,
        session_id: str,
        new_message: Any,
    ) -> list[Any]:
        prompt_text = new_message.parts[0].text
        self._captured_prompts.append(prompt_text)
        return self._script(self._tools_by_name, prompt_text)


class _DBConfigPatchMixin:
    """Patch CONFIG['database']['opl_collection'] so tests run with no .env."""

    def _start_config_patch(self) -> None:
        patcher = mock.patch.dict(CONFIG["database"], {"opl_collection": TEST_COLL_NAME})
        patcher.start()
        self.addCleanup(patcher.stop)


class TestRefinementMemory(_DBConfigPatchMixin, unittest.TestCase):
    """Offline tests for DBconnection's 6 refinement persistence methods."""

    def setUp(self) -> None:
        self._start_config_patch()
        self.user_id = "user-123"
        self.other_user_id = "user-999"
        self.opl_id = str(ObjectId())
        self.opl_data = (
            "Task Manager manages Task.\n"
            "User creates Task.\n"
            "Task has Status: todo, done.\n"
        )
        self.zip_0 = _make_zip(_minimal_project_files(app_jsx="export default () => <div>v0</div>;\n"))
        self.zip_1 = _make_zip(_minimal_project_files(app_jsx="export default () => <div>v1</div>;\n"))
        self.zip_2 = _make_zip(_minimal_project_files(app_jsx="export default () => <div>v2</div>;\n"))
        self.zip_3 = _make_zip(_minimal_project_files(app_jsx="export default () => <div>v3</div>;\n"))
        self.zip_4 = _make_zip(_minimal_project_files(app_jsx="export default () => <div>v4</div>;\n"))

        self.eval_0 = _make_eval(80.0, 80.0, 80.0, 80.0)
        self.eval_1 = _make_eval(85.0, 80.0, 90.0, 90.0)
        self.eval_2 = _make_eval(87.5, 80.0, 95.0, 95.0)
        self.eval_3 = _make_eval(82.5, 80.0, 85.0, 85.0)
        self.eval_4 = _make_eval(90.0, 80.0, 100.0, 100.0)

        self.fake_db = FakeDatabase()
        self.coll = self.fake_db.get_collection(TEST_COLL_NAME)
        self.coll.insert_one(
            {
                "_id": ObjectId(self.opl_id),
                "user_id": self.user_id,
                "file_name": "task_app.opl",
                "opl_data": self.opl_data,
                "generated_code": self.zip_0,
                "graph_coverage_score": self.eval_0["graph_coverage_score"],
                "syntax_score": self.eval_0["syntax_score"],
                "exec_score": self.eval_0["exec_score"],
                "overall_score": self.eval_0["overall_score"],
            }
        )
        self.db = DBconnection(db=self.fake_db)

    def _assert_opl_data_immutable(self) -> None:
        doc = self.coll.raw_doc(self.opl_id)
        assert doc is not None
        self.assertEqual(doc["opl_data"], self.opl_data)

    def test_fake_collection_supports_inclusion_and_exclusion_projections(self) -> None:
        included = self.coll.find_one(
            {"_id": ObjectId(self.opl_id)},
            {"file_name": 1, "opl_data": 1},
        )
        assert included is not None
        self.assertEqual(set(included.keys()), {"_id", "file_name", "opl_data"})
        self.assertNotIn("generated_code", included)
        self.assertEqual(self.coll.last_find_projection, {"file_name": 1, "opl_data": 1})

        excluded = self.coll.find_one(
            {"_id": ObjectId(self.opl_id)},
            {"generated_code": 0, "opl_data": 0},
        )
        assert excluded is not None
        self.assertNotIn("generated_code", excluded)
        self.assertNotIn("opl_data", excluded)
        self.assertIn("file_name", excluded)
        self.assertEqual(
            self.coll.last_find_projection,
            {"generated_code": 0, "opl_data": 0},
        )

    def test_unconfigured_db_returns_not_configured(self) -> None:
        unconfigured = DBconnection(db=None)
        calls = [
            lambda: unconfigured.get_opl_doc_for_refinement(self.opl_id, self.user_id),
            lambda: unconfigured.get_refinement_history(self.opl_id, self.user_id),
            lambda: unconfigured.save_refinement_iteration(
                self.opl_id, self.user_id, self.zip_1, _make_history_entry("change"), self.eval_1
            ),
            lambda: unconfigured.revert_last_refinement(self.opl_id, self.user_id),
            lambda: unconfigured.reset_to_original_code(self.opl_id, self.user_id),
            lambda: unconfigured.get_original_code_zip(self.opl_id, self.user_id),
        ]
        for idx, fn in enumerate(calls):
            with self.subTest(method_index=idx):
                res = fn()
                self.assertEqual(res["status"], "error")
                self.assertEqual(res["code"], "not_configured")

    def test_invalid_id_and_empty_user_id(self) -> None:
        methods = [
            ("get_opl_doc_for_refinement", lambda oid, uid: self.db.get_opl_doc_for_refinement(oid, uid)),
            ("get_refinement_history", lambda oid, uid: self.db.get_refinement_history(oid, uid)),
            (
                "save_refinement_iteration",
                lambda oid, uid: self.db.save_refinement_iteration(
                    oid, uid, self.zip_1, _make_history_entry("x"), self.eval_1
                ),
            ),
            ("revert_last_refinement", lambda oid, uid: self.db.revert_last_refinement(oid, uid)),
            ("reset_to_original_code", lambda oid, uid: self.db.reset_to_original_code(oid, uid)),
            ("get_original_code_zip", lambda oid, uid: self.db.get_original_code_zip(oid, uid)),
        ]
        for name, fn in methods:
            with self.subTest(method=name, case="invalid_id"):
                res = fn("not-a-valid-objectid", self.user_id)
                self.assertEqual(res["status"], "error")
                self.assertEqual(res["code"], "invalid_id")
            with self.subTest(method=name, case="empty_user_id"):
                res = fn(self.opl_id, "   ")
                self.assertEqual(res["status"], "error")
                self.assertEqual(res["code"], "invalid_user_id")

    def test_wrong_user_and_missing_doc_return_not_found(self) -> None:
        missing_id = str(ObjectId())
        methods = [
            ("get_opl_doc_for_refinement", lambda oid, uid: self.db.get_opl_doc_for_refinement(oid, uid)),
            ("get_refinement_history", lambda oid, uid: self.db.get_refinement_history(oid, uid)),
            (
                "save_refinement_iteration",
                lambda oid, uid: self.db.save_refinement_iteration(
                    oid, uid, self.zip_1, _make_history_entry("x"), self.eval_1
                ),
            ),
            ("revert_last_refinement", lambda oid, uid: self.db.revert_last_refinement(oid, uid)),
            ("reset_to_original_code", lambda oid, uid: self.db.reset_to_original_code(oid, uid)),
            ("get_original_code_zip", lambda oid, uid: self.db.get_original_code_zip(oid, uid)),
        ]
        for name, fn in methods:
            with self.subTest(method=name, case="wrong_user"):
                res = fn(self.opl_id, self.other_user_id)
                self.assertEqual(res["status"], "error")
                self.assertEqual(res["code"], "not_found")
            with self.subTest(method=name, case="missing_doc"):
                res = fn(missing_id, self.user_id)
                self.assertEqual(res["status"], "error")
                self.assertEqual(res["code"], "not_found")

    def test_save_on_doc_missing_generated_code_and_validation_errors(self) -> None:
        no_code_id = str(ObjectId())
        self.coll.insert_one(
            {
                "_id": ObjectId(no_code_id),
                "user_id": self.user_id,
                "file_name": "empty.opl",
                "opl_data": self.opl_data,
            }
        )
        res = self.db.save_refinement_iteration(
            no_code_id, self.user_id, self.zip_1, _make_history_entry("x"), self.eval_1
        )
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["code"], "no_generated_code")

        orig_res = self.db.get_original_code_zip(no_code_id, self.user_id)
        self.assertEqual(orig_res["status"], "error")
        self.assertEqual(orig_res["code"], "no_generated_code")

        bad_zip = self.db.save_refinement_iteration(
            self.opl_id, self.user_id, b"", _make_history_entry("x"), self.eval_1
        )
        self.assertEqual(bad_zip["status"], "error")
        self.assertEqual(bad_zip["code"], "invalid_zip")

        bad_entry = self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_1, None, self.eval_1  # type: ignore[arg-type]
        )
        self.assertEqual(bad_entry["status"], "error")
        self.assertEqual(bad_entry["code"], "invalid_history_entry")

    def test_get_refinement_history_uses_exclusion_projection_and_has_no_blobs(self) -> None:
        save = self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_1, _make_history_entry("turn 1"), self.eval_1
        )
        self.assertEqual(save["status"], "success")

        res = self.db.get_refinement_history(self.opl_id, self.user_id)
        self.assertEqual(res["status"], "success")

        proj = self.coll.last_find_projection
        assert proj is not None
        for excluded_field in REQUIRED_HISTORY_EXCLUSIONS:
            self.assertEqual(proj.get(excluded_field), 0, f"Expected {excluded_field}: 0 in projection")

        self.assertFalse(_contains_bytes(res["data"]))
        self.assertEqual(res["data"]["active_iteration"], 1)
        self.assertEqual(res["data"]["refinement_iterations"], 1)
        self.assertTrue(res["data"]["has_original"])
        self.assertTrue(res["data"]["can_revert"])
        self.assertEqual(len(res["data"]["history"]), 1)

    def test_lazy_original_never_overwritten_and_get_original_code_zip(self) -> None:
        before = self.db.get_original_code_zip(self.opl_id, self.user_id)
        self.assertEqual(before["status"], "success")
        self.assertEqual(before["data"]["zip_bytes"], self.zip_0)
        self.assertFalse(before["data"]["is_original"])

        raw_before = self.coll.raw_doc(self.opl_id)
        assert raw_before is not None
        self.assertNotIn("original_generated_code", raw_before)

        for z, ev, label in (
            (self.zip_1, self.eval_1, "turn 1"),
            (self.zip_2, self.eval_2, "turn 2"),
            (self.zip_3, self.eval_3, "turn 3"),
        ):
            r = self.db.save_refinement_iteration(
                self.opl_id, self.user_id, z, _make_history_entry(label), ev
            )
            self.assertEqual(r["status"], "success")
            raw = self.coll.raw_doc(self.opl_id)
            assert raw is not None
            self.assertEqual(raw["original_generated_code"], self.zip_0)
            self._assert_opl_data_immutable()

        reset = self.db.reset_to_original_code(self.opl_id, self.user_id)
        self.assertEqual(reset["status"], "success")

        after_reset_save = self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_4, _make_history_entry("turn 4"), self.eval_4
        )
        self.assertEqual(after_reset_save["status"], "success")

        orig = self.db.get_original_code_zip(self.opl_id, self.user_id)
        self.assertEqual(orig["status"], "success")
        self.assertEqual(orig["data"]["zip_bytes"], self.zip_0)
        self.assertTrue(orig["data"]["is_original"])
        self._assert_opl_data_immutable()

    def test_bounded_snapshot_retention_keeps_all_history(self) -> None:
        turns = [
            (self.zip_1, self.eval_1, "t1"),
            (self.zip_2, self.eval_2, "t2"),
            (self.zip_3, self.eval_3, "t3"),
            (self.zip_4, self.eval_4, "t4"),
        ]
        for idx, (z, ev, label) in enumerate(turns, start=1):
            res = self.db.save_refinement_iteration(
                self.opl_id, self.user_id, z, _make_history_entry(label), ev
            )
            self.assertEqual(res["status"], "success")
            raw = self.coll.raw_doc(self.opl_id)
            assert raw is not None
            snapshots = raw["refinement_snapshots"]
            self.assertLessEqual(len(snapshots), 2)
            snap_iters = {s["iteration"] for s in snapshots}
            self.assertIn(0, snap_iters)
            if idx >= 2:
                self.assertEqual(snap_iters, {0, idx - 1})
            self.assertEqual(len(raw["refinement_history"]), idx)
            self._assert_opl_data_immutable()

    def test_one_step_undo_semantics(self) -> None:
        # Turn 1 -> Undo -> restores zip_0 + eval_0, second Undo fails.
        self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_1, _make_history_entry("t1"), self.eval_1
        )
        u1 = self.db.revert_last_refinement(self.opl_id, self.user_id)
        self.assertEqual(u1["status"], "success")
        self.assertEqual(u1["data"]["new_zip_bytes"], self.zip_0)
        self.assertEqual(u1["data"]["evaluation"], self.eval_0)
        self.assertEqual(u1["data"]["active_iteration"], 0)
        self.assertFalse(u1["data"]["can_revert"])
        self.assertEqual(u1["data"]["revert_count"], 1)

        raw = self.coll.raw_doc(self.opl_id)
        assert raw is not None
        self.assertEqual(raw["generated_code"], self.zip_0)
        self.assertTrue(raw["refinement_history"][0]["reverted"])
        self.assertEqual(raw["refinement_history"][-1]["event_type"], "revert")
        self._assert_opl_data_immutable()

        u1_again = self.db.revert_last_refinement(self.opl_id, self.user_id)
        self.assertEqual(u1_again["status"], "error")
        self.assertEqual(u1_again["code"], "cannot_revert")

        # Fresh Turn 1 -> Turn 2 -> Undo -> restores zip_1 + eval_1, second Undo fails.
        self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_1, _make_history_entry("t1b"), self.eval_1
        )
        s2 = self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_2, _make_history_entry("t2"), self.eval_2
        )
        self.assertEqual(s2["status"], "success")
        iter_1 = s2["data"]["iteration"] - 1

        u2 = self.db.revert_last_refinement(self.opl_id, self.user_id)
        self.assertEqual(u2["status"], "success")
        self.assertEqual(u2["data"]["new_zip_bytes"], self.zip_1)
        self.assertEqual(u2["data"]["evaluation"], self.eval_1)
        self.assertEqual(u2["data"]["active_iteration"], iter_1)
        self.assertFalse(u2["data"]["can_revert"])
        self._assert_opl_data_immutable()

        u2_again = self.db.revert_last_refinement(self.opl_id, self.user_id)
        self.assertEqual(u2_again["status"], "error")
        self.assertEqual(u2_again["code"], "cannot_revert")

    def test_branching_undo_restores_previous_active_not_reverted_turn(self) -> None:
        # refine #1 -> refine #2 -> undo (2 -> 1) -> refine #3 (1 -> 3) -> undo (3 -> 1)
        self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_1, _make_history_entry("refine 1"), self.eval_1
        )
        self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_2, _make_history_entry("refine 2"), self.eval_2
        )
        undo_2 = self.db.revert_last_refinement(self.opl_id, self.user_id)
        self.assertEqual(undo_2["status"], "success")
        self.assertEqual(undo_2["data"]["active_iteration"], 1)
        self.assertEqual(undo_2["data"]["new_zip_bytes"], self.zip_1)

        s3 = self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_3, _make_history_entry("refine 3"), self.eval_3
        )
        self.assertEqual(s3["status"], "success")
        self.assertEqual(s3["data"]["iteration"], 3)

        undo_3 = self.db.revert_last_refinement(self.opl_id, self.user_id)
        self.assertEqual(undo_3["status"], "success")
        self.assertEqual(undo_3["data"]["active_iteration"], 1)
        self.assertEqual(undo_3["data"]["new_zip_bytes"], self.zip_1)
        self.assertNotEqual(undo_3["data"]["new_zip_bytes"], self.zip_2)
        self.assertEqual(undo_3["data"]["evaluation"], self.eval_1)
        self.assertFalse(undo_3["data"]["can_revert"])

        raw = self.coll.raw_doc(self.opl_id)
        assert raw is not None
        history = raw["refinement_history"]
        self.assertEqual(
            [(h.get("event_type"), h.get("reverted", False)) for h in history],
            [
                ("refine", False),  # #1 active
                ("refine", True),   # #2 reverted
                ("revert", False),  # undo 2 -> 1
                ("refine", True),   # #3 reverted
                ("revert", False),  # undo 3 -> 1
            ],
        )
        self._assert_opl_data_immutable()

    def test_reset_to_original_code_errors_and_partial_undo_reset(self) -> None:
        # Cannot reset before any refinement (no original_generated_code, iter 0).
        r0 = self.db.reset_to_original_code(self.opl_id, self.user_id)
        self.assertEqual(r0["status"], "error")
        self.assertEqual(r0["code"], "cannot_reset")

        # Save #1, save #2, undo back to #1, then reset -> iter 0.
        self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_1, _make_history_entry("r1"), self.eval_1
        )
        self.db.save_refinement_iteration(
            self.opl_id, self.user_id, self.zip_2, _make_history_entry("r2"), self.eval_2
        )
        self.db.revert_last_refinement(self.opl_id, self.user_id)

        reset = self.db.reset_to_original_code(self.opl_id, self.user_id)
        self.assertEqual(reset["status"], "success")
        self.assertEqual(reset["data"]["new_zip_bytes"], self.zip_0)
        self.assertEqual(reset["data"]["evaluation"], self.eval_0)
        self.assertEqual(reset["data"]["active_iteration"], 0)
        self.assertFalse(reset["data"]["can_revert"])
        self.assertEqual(reset["data"]["revert_count"], 2)

        raw = self.coll.raw_doc(self.opl_id)
        assert raw is not None
        refine_entries = [h for h in raw["refinement_history"] if h.get("event_type") == "refine"]
        self.assertEqual(len(refine_entries), 2)
        self.assertTrue(all(h.get("reverted") is True for h in refine_entries))
        self.assertEqual(raw["refinement_history"][-1]["event_type"], "reset")
        self._assert_opl_data_immutable()

        # Cannot reset again when already at iteration 0.
        r_again = self.db.reset_to_original_code(self.opl_id, self.user_id)
        self.assertEqual(r_again["status"], "error")
        self.assertEqual(r_again["code"], "cannot_reset")

    def test_save_refinement_iteration_with_and_without_screenshot(self) -> None:
        png_1 = b"\x89PNG\r\n\x1a\niter1-bytes"
        png_2 = bytearray(b"\x89PNG\r\n\x1a\niter2-bytes")
        png_3 = memoryview(b"\x89PNG\r\n\x1a\niter3-bytes")

        r1 = self.db.save_refinement_iteration(
            self.opl_id,
            self.user_id,
            self.zip_1,
            _make_history_entry("t1"),
            self.eval_1,
            screenshot_bytes=png_1,
        )
        self.assertEqual(r1["status"], "success")
        self.assertIs(r1["data"]["has_screenshot"], True)
        self.assertIs(r1["data"]["history_entry"]["has_screenshot"], True)

        r2 = self.db.save_refinement_iteration(
            self.opl_id,
            self.user_id,
            self.zip_2,
            _make_history_entry("t2"),
            self.eval_2,
            screenshot_bytes=b"",
        )
        self.assertEqual(r2["status"], "success")
        self.assertIs(r2["data"]["has_screenshot"], False)
        self.assertIs(r2["data"]["history_entry"]["has_screenshot"], False)

        r3 = self.db.save_refinement_iteration(
            self.opl_id,
            self.user_id,
            self.zip_3,
            _make_history_entry("t3"),
            self.eval_3,
            screenshot_bytes=None,
        )
        self.assertEqual(r3["status"], "success")
        self.assertIs(r3["data"]["has_screenshot"], False)
        self.assertIs(r3["data"]["history_entry"]["has_screenshot"], False)

        r4 = self.db.save_refinement_iteration(
            self.opl_id,
            self.user_id,
            self.zip_4,
            _make_history_entry("t4"),
            self.eval_4,
            screenshot_bytes=png_2,
        )
        self.assertEqual(r4["status"], "success")
        self.assertIs(r4["data"]["has_screenshot"], True)

        r5 = self.db.save_refinement_iteration(
            self.opl_id,
            self.user_id,
            self.zip_1,
            _make_history_entry("t5"),
            self.eval_1,
            screenshot_bytes=png_3,  # type: ignore[arg-type]
        )
        self.assertEqual(r5["status"], "success")
        self.assertIs(r5["data"]["has_screenshot"], True)

        raw = self.coll.raw_doc(self.opl_id)
        assert raw is not None
        shots = raw["refinement_screenshots"]
        self.assertEqual([s["iteration"] for s in shots], [1, 4, 5])
        self.assertEqual(shots[0]["png_bytes"], png_1)
        self.assertEqual(shots[1]["png_bytes"], bytes(png_2))
        self.assertEqual(shots[2]["png_bytes"], bytes(png_3))
        self.assertIn("created_at", shots[0])

    def test_get_refinement_screenshot_happy_path_and_errors(self) -> None:
        png_1 = b"\x89PNG\r\n\x1a\nshot-iter-1"
        self.db.save_refinement_iteration(
            self.opl_id,
            self.user_id,
            self.zip_1,
            _make_history_entry("t1"),
            self.eval_1,
            screenshot_bytes=png_1,
        )

        # Happy path + pure inclusion projection.
        res = self.db.get_refinement_screenshot(self.opl_id, self.user_id, 1)
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["data"], {"iteration": 1, "png_bytes": png_1})
        self.assertEqual(self.coll.last_find_projection, {"refinement_screenshots": 1})

        # Unconfigured DB.
        unconfigured = DBconnection(db=None)
        u_res = unconfigured.get_refinement_screenshot(self.opl_id, self.user_id, 1)
        self.assertEqual(u_res["status"], "error")
        self.assertEqual(u_res["code"], "not_configured")

        # Invalid opl_id / empty user_id.
        self.assertEqual(
            self.db.get_refinement_screenshot("bad-id", self.user_id, 1)["code"],
            "invalid_id",
        )
        self.assertEqual(
            self.db.get_refinement_screenshot(self.opl_id, "   ", 1)["code"],
            "invalid_user_id",
        )

        # Invalid iteration (< 1, bool, non-int).
        for bad_iter in (0, -3, True, False, "1"):
            with self.subTest(iteration=bad_iter):
                bad = self.db.get_refinement_screenshot(
                    self.opl_id, self.user_id, bad_iter  # type: ignore[arg-type]
                )
                self.assertEqual(bad["status"], "error")
                self.assertEqual(bad["code"], "invalid_iteration")

        # Wrong user / missing project / missing iteration.
        self.assertEqual(
            self.db.get_refinement_screenshot(self.opl_id, self.other_user_id, 1)["code"],
            "not_found",
        )
        self.assertEqual(
            self.db.get_refinement_screenshot(str(ObjectId()), self.user_id, 1)["code"],
            "not_found",
        )
        self.assertEqual(
            self.db.get_refinement_screenshot(self.opl_id, self.user_id, 99)["code"],
            "not_found",
        )

        # Non-dict, bool-iteration, and empty-bytes entries are safely ignored.
        self.coll.update_one(
            {"_id": ObjectId(self.opl_id)},
            {
                "$set": {
                    "refinement_screenshots": [
                        b"legacy-raw-bytes",
                        {"iteration": True, "png_bytes": b"bool-iter"},
                        {"iteration": 2, "png_bytes": b""},
                        {"iteration": 3, "png_bytes": None},
                        {"iteration": 2, "png_bytes": b"valid-iter-2"},
                    ]
                }
            },
        )
        r_iter2 = self.db.get_refinement_screenshot(self.opl_id, self.user_id, 2)
        self.assertEqual(r_iter2["status"], "success")
        self.assertEqual(r_iter2["data"]["png_bytes"], b"valid-iter-2")
        self.assertEqual(
            self.db.get_refinement_screenshot(self.opl_id, self.user_id, 3)["code"],
            "not_found",
        )

    def test_screenshots_preserved_on_revert_and_reset(self) -> None:
        png_1 = b"\x89PNG\r\n\x1a\nshot-1"
        png_2 = b"\x89PNG\r\n\x1a\nshot-2"
        self.db.save_refinement_iteration(
            self.opl_id,
            self.user_id,
            self.zip_1,
            _make_history_entry("r1"),
            self.eval_1,
            screenshot_bytes=png_1,
        )
        self.db.save_refinement_iteration(
            self.opl_id,
            self.user_id,
            self.zip_2,
            _make_history_entry("r2"),
            self.eval_2,
            screenshot_bytes=png_2,
        )

        self.assertEqual(self.db.revert_last_refinement(self.opl_id, self.user_id)["status"], "success")
        self.assertEqual(
            self.db.get_refinement_screenshot(self.opl_id, self.user_id, 1)["data"]["png_bytes"],
            png_1,
        )
        self.assertEqual(
            self.db.get_refinement_screenshot(self.opl_id, self.user_id, 2)["data"]["png_bytes"],
            png_2,
        )

        self.assertEqual(self.db.reset_to_original_code(self.opl_id, self.user_id)["status"], "success")
        self.assertEqual(
            self.db.get_refinement_screenshot(self.opl_id, self.user_id, 1)["data"]["png_bytes"],
            png_1,
        )
        self.assertEqual(
            self.db.get_refinement_screenshot(self.opl_id, self.user_id, 2)["data"]["png_bytes"],
            png_2,
        )

    def test_get_refinement_history_normalizes_has_screenshot_and_legacy_entries(self) -> None:
        legacy_refine = _make_history_entry("legacy turn")
        legacy_refine["iteration"] = 1
        legacy_refine["event_type"] = "refine"
        legacy_refine["reverted"] = False

        with_shot = _make_history_entry("shot turn")
        with_shot["iteration"] = 2
        with_shot["event_type"] = "refine"
        with_shot["reverted"] = False
        with_shot["has_screenshot"] = True

        self.coll.update_one(
            {"_id": ObjectId(self.opl_id)},
            {
                "$set": {
                    "refinement_iterations": 2,
                    "active_iteration": 2,
                    "previous_iteration": 1,
                    "has_original": True,
                    "refinement_history": [legacy_refine, with_shot, "unexpected-non-dict"],
                    "refinement_screenshots": [
                        {"iteration": 2, "png_bytes": b"\x89PNG\r\n\x1a\nsecret"}
                    ],
                }
            },
        )

        res = self.db.get_refinement_history(self.opl_id, self.user_id)
        self.assertEqual(res["status"], "success")
        self.assertNotIn("refinement_screenshots", res["data"])
        self.assertFalse(_contains_bytes(res["data"]))
        history = res["data"]["history"]
        self.assertIs(history[0]["has_screenshot"], False)
        self.assertIs(history[1]["has_screenshot"], True)
        self.assertEqual(history[2], "unexpected-non-dict")


class TestRefinementTools(unittest.TestCase):
    """Offline unit tests for RefinementTools ADK wrappers, caps, and cancel."""

    def setUp(self) -> None:
        self.ws = RefinementWorkspace(_make_zip(_minimal_project_files()))
        self.addCleanup(self.ws.cleanup)
        self.verifier = FakeVerifier(passed=True)
        self.events: list[dict[str, Any]] = []

    def _make_tools(self, **kwargs: Any) -> RefinementTools:
        return RefinementTools(
            self.ws,
            self.verifier,
            progress_callback=self.events.append,
            **kwargs,
        )

    def test_adk_tools_returns_seven_expected_plain_callables(self) -> None:
        tools = self._make_tools()
        callables = tools.adk_tools()
        self.assertEqual(len(callables), 7)
        self.assertEqual(
            [fn.__name__ for fn in callables],
            [
                "list_files",
                "read_file",
                "search_code",
                "edit_file",
                "write_file",
                "delete_file",
                "verify_project",
            ],
        )
        for fn in callables:
            self.assertTrue(callable(fn))

    def test_all_seven_tools_succeed_and_emit_progress_events(self) -> None:
        tools = self._make_tools()
        by_name = {fn.__name__: fn for fn in tools.adk_tools()}

        r_list = by_name["list_files"]()
        self.assertEqual(r_list["status"], "success")
        self.assertIn("frontend/src/App.jsx", r_list["files"])

        r_read = by_name["read_file"]("frontend/src/App.jsx", 1, 5)
        self.assertEqual(r_read["status"], "success")

        r_search = by_name["search_code"]("Hello MOSAIC")
        self.assertEqual(r_search["status"], "success")

        r_edit = by_name["edit_file"](
            "frontend/src/App.jsx",
            "Hello MOSAIC",
            "Hello Refined",
        )
        self.assertEqual(r_edit["status"], "success")

        r_write = by_name["write_file"](
            "frontend/src/TempHelper.jsx",
            "export const TempHelper = () => null;\n",
        )
        self.assertEqual(r_write["status"], "success")

        r_delete = by_name["delete_file"]("frontend/src/TempHelper.jsx")
        self.assertEqual(r_delete["status"], "success")

        r_verify = by_name["verify_project"]()
        self.assertEqual(r_verify["status"], "success")
        self.assertTrue(r_verify["passed"])

        expected_steps = [
            ("list_files", "reading"),
            ("read_file", "reading"),
            ("search_code", "reading"),
            ("edit_file", "editing"),
            ("write_file", "editing"),
            ("delete_file", "editing"),
            ("verify_project", "verifying"),
        ]
        self.assertEqual(
            [(e["tool"], e["step"]) for e in self.events],
            expected_steps,
        )
        self.assertTrue(all(e["type"] == "progress" for e in self.events))

    def test_workspace_errors_are_caught_and_returned_as_error_dicts(self) -> None:
        self.ws.write_file("backend/dup.py", "x = 1\ny = 1\n")
        tools = self._make_tools()
        cases = [
            ("traversal", lambda: tools.read_file("../etc/passwd")),
            ("missing", lambda: tools.read_file("backend/does_not_exist.py")),
            ("protected", lambda: tools.delete_file("backend/app.py")),
            ("non_unique_edit", lambda: tools.edit_file("backend/dup.py", "= 1", "= 2")),
        ]
        for label, call in cases:
            with self.subTest(case=label):
                res = call()
                self.assertEqual(res["status"], "error")
                self.assertTrue(res.get("message"))

    def test_max_tool_calls_cap_stops_further_calls(self) -> None:
        tools = self._make_tools(max_tool_calls=2)
        self.assertEqual(tools.list_files()["status"], "success")
        self.assertEqual(tools.list_files()["status"], "success")
        self.assertEqual(tools.tool_calls_count, 2)

        blocked = tools.list_files()
        self.assertEqual(blocked["status"], "error")
        self.assertEqual(
            blocked["message"],
            "Tool call limit reached. Summarize what you changed and finish.",
        )
        self.assertEqual(tools.tool_calls_count, 2)

    def test_verify_caches_and_mutations_mark_dirty(self) -> None:
        tools = self._make_tools()
        self.assertIsNone(tools.last_verification)
        self.assertFalse(tools.files_mutated)

        res = tools.verify_project()
        self.assertTrue(res["passed"])
        self.assertIsNotNone(tools.last_verification)
        self.assertFalse(tools.dirty_since_last_verify)

        tools.edit_file("frontend/src/App.jsx", "Hello MOSAIC", "Hello V2")
        self.assertTrue(tools.dirty_since_last_verify)
        self.assertTrue(tools.files_mutated)

        tools.verify_project()
        self.assertFalse(tools.dirty_since_last_verify)

        tools.write_file("frontend/src/Extra.jsx", "export const Extra = () => null;\n")
        self.assertTrue(tools.dirty_since_last_verify)

        tools.verify_project()
        self.assertFalse(tools.dirty_since_last_verify)

        tools.delete_file("frontend/src/Extra.jsx")
        self.assertTrue(tools.dirty_since_last_verify)

    def test_cancel_event_stops_tool_execution(self) -> None:
        cancel_event = threading.Event()
        cancel_event.set()
        tools = self._make_tools(cancel_event=cancel_event)

        res = tools.list_files()
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["message"], "Refinement cancelled.")
        self.assertEqual(tools.tool_calls_count, 0)


class TestComputeStaticEvaluation(unittest.TestCase):
    """Offline tests for compute_static_evaluation."""

    def test_valid_zip_preserves_graph_coverage_and_uses_exact_formula(self) -> None:
        valid_zip = _make_zip(_minimal_project_files())
        ev = compute_static_evaluation(valid_zip, graph_coverage_score=80.0)
        self.assertEqual(
            set(ev.keys()),
            {"overall_score", "graph_coverage_score", "syntax_score", "exec_score"},
        )
        self.assertEqual(ev["graph_coverage_score"], 80.0)
        expected_overall = round(
            0.5 * 80.0 + 0.5 * ((ev["syntax_score"] + ev["exec_score"]) / 2.0),
            2,
        )
        self.assertEqual(ev["overall_score"], expected_overall)
        self.assertGreater(ev["syntax_score"], 0.0)

    def test_broken_syntax_zip_scores_lower_and_handles_none_graph_score(self) -> None:
        valid_zip = _make_zip(_minimal_project_files())
        broken_zip = _make_zip(_minimal_project_files(app_py="def broken(:\n    pass\n"))

        valid_ev = compute_static_evaluation(valid_zip, graph_coverage_score=75.0)
        broken_ev = compute_static_evaluation(broken_zip, graph_coverage_score=75.0)
        self.assertEqual(broken_ev["graph_coverage_score"], 75.0)
        self.assertLess(broken_ev["syntax_score"], valid_ev["syntax_score"])
        self.assertLess(broken_ev["overall_score"], valid_ev["overall_score"])

        none_graph_ev = compute_static_evaluation(valid_zip, graph_coverage_score=None)
        self.assertIn("overall_score", none_graph_ev)
        self.assertIn("syntax_score", none_graph_ev)
        self.assertIn("exec_score", none_graph_ev)
        self.assertIn("graph_coverage_score", none_graph_ev)


class TestRefinementService(_DBConfigPatchMixin, unittest.TestCase):
    """Offline tests for RefinementService streaming, fallback verify, and history."""

    def setUp(self) -> None:
        self._start_config_patch()
        self.user_id = "user-svc"
        self.opl_id = str(ObjectId())
        self.opl_data = "Shop has Product.\nUser buys Product.\n"
        self.initial_graph_score = 70.0
        self.zip_0 = _make_zip(_minimal_project_files())
        self.fake_db = FakeDatabase()
        self.coll = self.fake_db.get_collection(TEST_COLL_NAME)
        self.coll.insert_one(
            {
                "_id": ObjectId(self.opl_id),
                "user_id": self.user_id,
                "file_name": "shop_app.opl",
                "opl_data": self.opl_data,
                "generated_code": self.zip_0,
                "graph_coverage_score": self.initial_graph_score,
                "syntax_score": 100.0,
                "exec_score": 100.0,
                "overall_score": 85.0,
            }
        )
        self.db = DBconnection(db=self.fake_db)
        self.created_temp_dirs: list[Path] = []
        self._real_mkdtemp = tempfile.mkdtemp
        mkdtemp_patcher = mock.patch(
            "agent.refinement.workspace.tempfile.mkdtemp",
            side_effect=self._tracked_mkdtemp,
        )
        mkdtemp_patcher.start()
        self.addCleanup(mkdtemp_patcher.stop)

    def _tracked_mkdtemp(self, *args: Any, **kwargs: Any) -> str:
        path = self._real_mkdtemp(*args, **kwargs)
        self.created_temp_dirs.append(Path(path))
        return path

    def _assert_all_temp_dirs_cleaned(self) -> None:
        for d in self.created_temp_dirs:
            self.assertFalse(d.exists(), f"Leaked temp workspace directory: {d}")

    def _make_service(
        self,
        *,
        verifier: FakeVerifier,
        script: Callable[[dict[str, Callable[..., Any]], str], list[Any]],
        captured_prompts: list[str] | None = None,
        max_history_turns: int = MAX_HISTORY_TURNS,
        max_tool_calls: int = 20,
    ) -> RefinementService:
        def runner_factory(
            *,
            app_name: str,
            model: str,
            instruction: str,
            adk_tools: list[Callable[..., Any]],
        ) -> FakeRunner:
            tools_by_name = {fn.__name__: fn for fn in adk_tools}
            return FakeRunner(
                tools_by_name=tools_by_name,
                script=script,
                captured_prompts=captured_prompts,
            )

        return RefinementService(
            self.db,
            verifier=verifier,
            max_tool_calls=max_tool_calls,
            max_history_turns=max_history_turns,
            runner_factory=runner_factory,
            run_build=False,
            run_backend_boot=False,
        )

    def test_happy_path_streams_events_filters_thoughts_saves_and_cleans_up(self) -> None:
        verifier = FakeVerifier(passed=True)
        saved_callbacks: list[tuple[bytes, str]] = []

        def on_zip_saved(data: bytes, filename: str) -> str:
            saved_callbacks.append((data, filename))
            return "dl-abc-123"

        def script(tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            tools["read_file"]("frontend/src/App.jsx")
            tools["edit_file"]("frontend/src/App.jsx", "Hello MOSAIC", "Hello Blue MOSAIC")
            tools["verify_project"]()
            return [
                _make_adk_event(
                    ("Internal reasoning to hide", True),
                    ("Updated greeting text to Hello Blue MOSAIC.", False),
                )
            ]

        service = self._make_service(verifier=verifier, script=script)
        events = list(
            service.refine_stream(
                self.opl_id,
                self.user_id,
                "Change greeting to Hello Blue MOSAIC.",
                on_zip_saved=on_zip_saved,
            )
        )

        progress_steps = [e["step"] for e in events if e.get("type") == "progress"]
        for expected_step in ("reading", "editing", "verifying", "packaging"):
            self.assertIn(expected_step, progress_steps)

        done_events = [e for e in events if e.get("type") == "done"]
        self.assertEqual(len(done_events), 1)
        done = done_events[0]

        self.assertEqual(set(done.keys()), EXPECTED_DONE_KEYS)
        self.assertEqual(done["iteration"], 1)
        self.assertEqual(done["active_iteration"], 1)
        self.assertEqual(done["refinement_iterations"], 1)
        self.assertEqual(done["revert_count"], 0)
        self.assertTrue(done["can_revert"])
        self.assertEqual(done["download_id"], "dl-abc-123")
        self.assertEqual(done["assistant_message"], "Updated greeting text to Hello Blue MOSAIC.")
        self.assertNotIn("Internal reasoning to hide", done["assistant_message"])
        self.assertIn("frontend/src/App.jsx", done["changed_files"])
        self.assertEqual(done["tool_calls_count"], 3)
        self.assertTrue(done["verification"]["passed"])
        self.assertEqual(len(verifier.calls), 1)
        self.assertEqual(len(saved_callbacks), 1)

        ev = done["evaluation"]
        self.assertEqual(ev["graph_coverage_score"], self.initial_graph_score)
        expected_overall = round(
            0.5 * self.initial_graph_score
            + 0.5 * ((ev["syntax_score"] + ev["exec_score"]) / 2.0),
            2,
        )
        self.assertEqual(ev["overall_score"], expected_overall)

        raw = self.coll.raw_doc(self.opl_id)
        assert raw is not None
        self.assertEqual(raw["opl_data"], self.opl_data)
        self._assert_all_temp_dirs_cleaned()

    def test_fallback_verification_when_verify_skipped(self) -> None:
        verifier = FakeVerifier(passed=True)

        def script(tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            tools["edit_file"]("frontend/src/App.jsx", "Hello MOSAIC", "Hello Fallback")
            return [_make_adk_event(("Edited without calling verify.", False))]

        service = self._make_service(verifier=verifier, script=script)
        events = list(service.refine_stream(self.opl_id, self.user_id, "Update greeting"))
        done = [e for e in events if e.get("type") == "done"][0]
        self.assertEqual(len(verifier.calls), 1)
        self.assertTrue(done["verification"]["passed"])
        self._assert_all_temp_dirs_cleaned()

    def test_fallback_verification_when_edited_after_verify(self) -> None:
        verifier = FakeVerifier(passed=True)

        def script(tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            tools["edit_file"]("frontend/src/App.jsx", "Hello MOSAIC", "Hello Pass 1")
            tools["verify_project"]()
            tools["edit_file"]("frontend/src/App.jsx", "Hello Pass 1", "Hello Pass 2")
            return [_make_adk_event(("Tweaked again after verify.", False))]

        service = self._make_service(verifier=verifier, script=script)
        events = list(service.refine_stream(self.opl_id, self.user_id, "Two-step edit"))
        done = [e for e in events if e.get("type") == "done"][0]
        self.assertEqual(len(verifier.calls), 2)
        self.assertTrue(done["verification"]["passed"])
        self._assert_all_temp_dirs_cleaned()

    def test_verification_failure_still_saves_iteration(self) -> None:
        verifier = FakeVerifier(passed=False, errors=["Vite build failed: unexpected token"])

        def script(tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            tools["edit_file"]("frontend/src/App.jsx", "Hello MOSAIC", "Hello Broken")
            return [_make_adk_event(("Attempted change.", False))]

        service = self._make_service(verifier=verifier, script=script)
        events = list(service.refine_stream(self.opl_id, self.user_id, "Try risky edit"))
        done = [e for e in events if e.get("type") == "done"][0]
        self.assertFalse(done["verification"]["passed"])
        self.assertTrue(done["verification"]["errors"])
        self.assertEqual(done["iteration"], 1)

        raw = self.coll.raw_doc(self.opl_id)
        assert raw is not None
        self.assertEqual(raw["refinement_iterations"], 1)
        self._assert_all_temp_dirs_cleaned()

    def test_prompt_history_filtering_excludes_reverted_and_caps_turns(self) -> None:
        # Build 55 active turns plus reverted refine, revert, and reset entries.
        seeded_history: list[dict[str, Any]] = []
        for i in range(1, 56):
            entry = _make_history_entry(f"Turn {i} request")
            entry["iteration"] = i
            entry["event_type"] = "refine"
            entry["reverted"] = False
            seeded_history.append(entry)

        reverted_entry = _make_history_entry("Reverted secret change")
        reverted_entry["iteration"] = 99
        reverted_entry["event_type"] = "refine"
        reverted_entry["reverted"] = True
        seeded_history.insert(10, reverted_entry)
        seeded_history.insert(
            11,
            {
                "event_type": "revert",
                "assistant_message": "SENTINEL_REVERT_ENTRY",
                "reverted": False,
            },
        )
        seeded_history.insert(
            12,
            {
                "event_type": "reset",
                "assistant_message": "SENTINEL_RESET_ENTRY",
                "reverted": False,
            },
        )

        self.coll.update_one(
            {"_id": ObjectId(self.opl_id)},
            {"$set": {"refinement_history": seeded_history, "refinement_iterations": 55, "active_iteration": 55}},
        )

        captured_prompts: list[str] = []
        verifier = FakeVerifier(passed=True)

        def script(_tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            return [_make_adk_event(("No changes needed.", False))]

        service = self._make_service(
            verifier=verifier,
            script=script,
            captured_prompts=captured_prompts,
            max_history_turns=50,
        )
        events = list(service.refine_stream(self.opl_id, self.user_id, "Latest request"))
        self.assertTrue(any(e.get("type") == "done" for e in events))
        self.assertEqual(len(captured_prompts), 1)
        prompt = captured_prompts[0]

        self.assertNotIn("Reverted secret change", prompt)
        self.assertNotIn("SENTINEL_REVERT_ENTRY", prompt)
        self.assertNotIn("SENTINEL_RESET_ENTRY", prompt)

        for old_turn in range(1, 6):
            self.assertNotIn(f"Turn {old_turn} request", prompt)
        for kept_turn in range(6, 56):
            self.assertIn(f"Turn {kept_turn} request", prompt)
        self._assert_all_temp_dirs_cleaned()

    def test_missing_project_empty_message_and_worker_exception_emit_errors(self) -> None:
        verifier = FakeVerifier(passed=True)

        def ok_script(_tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            return [_make_adk_event(("Done.", False))]

        service = self._make_service(verifier=verifier, script=ok_script)

        # Missing project
        missing_events = list(
            service.refine_stream(str(ObjectId()), self.user_id, "Do something")
        )
        self.assertTrue(any(e.get("type") == "error" and e.get("message") for e in missing_events))

        # Empty message
        empty_events = list(service.refine_stream(self.opl_id, self.user_id, "   "))
        self.assertTrue(any(e.get("type") == "error" and e.get("message") for e in empty_events))

        # Worker exception
        def boom_script(_tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            raise RuntimeError("simulated agent crash")

        boom_service = self._make_service(verifier=verifier, script=boom_script)
        boom_events = list(boom_service.refine_stream(self.opl_id, self.user_id, "Crash me"))
        err_events = [e for e in boom_events if e.get("type") == "error"]
        self.assertTrue(err_events)
        self.assertIn("simulated agent crash", err_events[0]["message"])
        self._assert_all_temp_dirs_cleaned()

    def test_early_generator_close_does_not_leak_workspace(self) -> None:
        verifier = FakeVerifier(passed=True)
        release = threading.Event()

        def slow_script(tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            tools["read_file"]("frontend/src/App.jsx")
            release.wait(timeout=5.0)
            return [_make_adk_event(("Finished.", False))]

        service = self._make_service(verifier=verifier, script=slow_script)
        gen = service.refine_stream(self.opl_id, self.user_id, "Slow edit")
        try:
            saw_progress = False
            for event in gen:
                if event.get("type") == "progress":
                    saw_progress = True
                if self.created_temp_dirs and event.get("tool") == "read_file":
                    break
            self.assertTrue(saw_progress)
            self.assertTrue(self.created_temp_dirs)
        finally:
            gen.close()
            release.set()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if all(not d.exists() for d in self.created_temp_dirs):
                break
            time.sleep(0.05)

        self._assert_all_temp_dirs_cleaned()

    def test_on_zip_saved_skipped_when_db_save_fails(self) -> None:
        verifier = FakeVerifier(passed=True)
        callback_called = False

        def on_zip_saved(_zip_bytes: bytes, _filename: str) -> str:
            nonlocal callback_called
            callback_called = True
            return "should-not-happen"

        def script(_tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            return [_make_adk_event(("No changes.", False))]

        service = self._make_service(verifier=verifier, script=script)
        with mock.patch.object(
            self.db,
            "save_refinement_iteration",
            return_value={"status": "error", "message": "disk full"},
        ):
            events = list(
                service.refine_stream(
                    self.opl_id,
                    self.user_id,
                    "Save fails",
                    on_zip_saved=on_zip_saved,
                )
            )
        self.assertFalse(callback_called)
        err_events = [e for e in events if e.get("type") == "error"]
        self.assertTrue(err_events)
        self.assertIn("disk full", err_events[0]["message"])
        self._assert_all_temp_dirs_cleaned()

    def test_fallback_verification_exception_is_handled_gracefully(self) -> None:
        class ExplodingVerifier:
            def verify_project(self, _workspace: RefinementWorkspace, **_kwargs: Any) -> dict[str, Any]:
                raise RuntimeError("verifier crashed")

        def script(_tools: dict[str, Callable[..., Any]], _prompt: str) -> list[Any]:
            return [_make_adk_event(("Skipped verify.", False))]

        service = self._make_service(verifier=ExplodingVerifier(), script=script)  # type: ignore[arg-type]
        events = list(service.refine_stream(self.opl_id, self.user_id, "Edit without verify"))
        done = [e for e in events if e.get("type") == "done"]
        self.assertEqual(len(done), 1)
        self.assertFalse(done[0]["verification"]["passed"])
        self.assertTrue(any("verifier crashed" in msg for msg in done[0]["verification"]["errors"]))
        self._assert_all_temp_dirs_cleaned()


@unittest.skipUnless(
    os.getenv("RUN_LIVE_REFINE_TEST") == "1" and ADHD_ZIP.is_file(),
    "Live Gemini ADK refinement test skipped (set RUN_LIVE_REFINE_TEST=1 with _eval/baseline/ADHDdealing/ADHDdealing.zip).",
)
class TestLiveAdkRefinement(_DBConfigPatchMixin, unittest.TestCase):
    """Optional end-to-end live Gemini ADK refinement smoke test."""

    def test_live_adhddealing_background_color_refinement(self) -> None:
        self._start_config_patch()
        user_id = "live-test-user"
        opl_id = str(ObjectId())
        sample_opl = (
            "Child uses ADHD App.\n"
            "ADHD App displays Tasks and Progress.\n"
        )
        fake_db = FakeDatabase()
        coll = fake_db.get_collection(TEST_COLL_NAME)
        coll.insert_one(
            {
                "_id": ObjectId(opl_id),
                "user_id": user_id,
                "file_name": "ADHDdealing.opl",
                "opl_data": sample_opl,
                "generated_code": ADHD_ZIP.read_bytes(),
                "graph_coverage_score": 85.0,
                "syntax_score": 100.0,
                "exec_score": 100.0,
                "overall_score": 92.5,
            }
        )
        db = DBconnection(db=fake_db)
        verifier = ProjectVerifier()
        service = RefinementService(db=db, verifier=verifier)

        events = list(
            service.refine_stream(
                opl_id,
                user_id,
                "Change the page background color to soft light blue (#eaf4ff).",
            )
        )
        done_events = [e for e in events if e.get("type") == "done"]
        self.assertEqual(len(done_events), 1, f"Expected done event, got: {events}")
        done = done_events[0]
        self.assertTrue(done["verification"]["passed"], f"Verification failed: {done['verification']}")
        self.assertGreaterEqual(len(done["changed_files"]), 1)
        self.assertGreaterEqual(done["tool_calls_count"], 1)

        raw = coll.raw_doc(opl_id)
        assert raw is not None
        self.assertEqual(raw["opl_data"], sample_opl)


if __name__ == "__main__":
    unittest.main()

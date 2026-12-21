"""Offline integration tests for MOSAIC Milestone 3 refinement API, cache, files API, and launcher."""

from __future__ import annotations

import ast
import copy
import io
import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import unquote

from bson import ObjectId
from flask import Flask

APPSERVER_ROOT = Path(__file__).resolve().parent.parent
if str(APPSERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(APPSERVER_ROOT))

from api import agent_api, files as files_api, refinement_api  # noqa: E402
from api.agent_api import agentAPI  # noqa: E402
from api.files import filesAPI  # noqa: E402
from api.refinement_api import (  # noqa: E402
    MAX_MESSAGE_LENGTH,
    _ACTIVE_REFINEMENTS,
    _ACTIVE_REFINEMENTS_LOCK,
    refinementAPI,
)
from config import CONFIG  # noqa: E402
from services import project_launcher, zip_cache  # noqa: E402
from services.zip_cache import ZIP_CACHE  # noqa: E402

BLOB_KEYS = frozenset(
    {
        "generated_code",
        "original_generated_code",
        "refinement_snapshots",
        "refinement_screenshots",
    }
)
EXPECTED_HISTORY_DATA_KEYS = frozenset(
    {
        "opl_id",
        "file_name",
        "refinement_iterations",
        "active_iteration",
        "revert_count",
        "has_original",
        "can_revert",
        "evaluation",
        "history",
        "available_models",
        "default_model",
        "default_vision_model",
    }
)


def _make_zip(marker: str) -> bytes:
    """Create a minimal deterministic in-memory ZIP archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("marker.txt", marker.encode("utf-8"))
        zf.writestr("backend/app.py", "from flask import Flask\napp = Flask(__name__)\n")
    return buf.getvalue()


def _make_eval(overall: float, graph: float, syntax: float, executable: float) -> dict[str, float]:
    return {
        "overall_score": overall,
        "graph_coverage_score": graph,
        "syntax_score": syntax,
        "exec_score": executable,
    }


def _make_history_entry(
    iteration: int,
    user_message: str,
    *,
    assistant_message: str = "Updated UI.",
    event_type: str = "refine",
    reverted: bool = False,
) -> dict[str, Any]:
    return {
        "iteration": iteration,
        "event_type": event_type,
        "timestamp": "2026-12-21T12:00:00Z",
        "user_message": user_message,
        "assistant_message": assistant_message,
        "changed_files": ["frontend/src/App.jsx"],
        "diff_summary": {
            "files_modified": 1,
            "files_added": 0,
            "files_deleted": 0,
            "lines_added": 2,
            "lines_removed": 1,
        },
        "verification": {
            "passed": True,
            "syntax_ok": True,
            "vite_build_ok": True,
            "backend_boot_ok": True,
            "route_alignment_ok": True,
            "summary": "All checks passed.",
            "errors": [],
        },
        "duration_seconds": 0.25,
        "tool_calls_count": 1,
        "reverted": reverted,
    }


def _contains_bytes(obj: Any) -> bool:
    """Recursively detect raw bytes inside JSON-decoded or dict payloads."""
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return True
    if isinstance(obj, dict):
        return any(_contains_bytes(v) for v in obj.values())
    if isinstance(obj, (list, tuple, set)):
        return any(_contains_bytes(v) for v in obj)
    return False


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


def _match_scalar(actual: Any, expected: Any) -> bool:
    if isinstance(expected, ObjectId):
        return isinstance(actual, ObjectId) and actual == expected
    return actual == expected


def _match_condition(found: bool, actual: Any, expected: Any) -> bool:
    if isinstance(expected, dict) and expected and all(k.startswith("$") for k in expected):
        for op, val in expected.items():
            if op == "$in":
                if not found or not any(_match_scalar(actual, item) for item in val):
                    return False
            elif op == "$exists":
                if found != bool(val):
                    return False
            elif op == "$ne":
                if not found:
                    if val is None:
                        return False
                elif _match_scalar(actual, val):
                    return False
            else:
                raise ValueError(f"Unsupported query operator: {op}")
        return True
    return found and _match_scalar(actual, expected)


def _apply_projection(doc: dict[str, Any], projection: dict[str, Any] | None) -> dict[str, Any]:
    """Apply MongoDB projection semantics and reject mixed inclusion/exclusion."""
    if projection is None:
        return copy.deepcopy(doc)

    non_id = {k: v for k, v in projection.items() if k != "_id"}
    has_inclusion = any(bool(v) for v in non_id.values())
    has_exclusion = any(not bool(v) for v in non_id.values())
    if has_inclusion and has_exclusion:
        raise ValueError(
            f"Cannot mix inclusion and exclusion in projection (except _id: 0): {projection}"
        )

    if has_inclusion:
        result: dict[str, Any] = {}
        if "_id" in doc and projection.get("_id", 1) != 0:
            result["_id"] = copy.deepcopy(doc["_id"])
        for key, val in non_id.items():
            if val:
                found, field_val = _get_dotted(doc, key)
                if found:
                    _set_dotted(result, key, copy.deepcopy(field_val))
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


class _FakeCursor:
    """In-memory MongoDB-like cursor supporting sort, skip, limit, and iteration."""

    def __init__(self, docs: list[dict[str, Any]], projection: dict[str, Any] | None) -> None:
        self._docs = docs
        self._projection = copy.deepcopy(projection)
        self._sort_spec: tuple[str, int] | None = None
        self._skip = 0
        self._limit: int | None = None

    def sort(self, key: str, direction: int = 1) -> "_FakeCursor":
        self._sort_spec = (key, direction)
        return self

    def skip(self, n: int) -> "_FakeCursor":
        self._skip = max(int(n), 0)
        return self

    def limit(self, n: int) -> "_FakeCursor":
        self._limit = int(n)
        return self

    def _materialize(self) -> list[dict[str, Any]]:
        rows = list(self._docs)
        if self._sort_spec is not None:
            key, direction = self._sort_spec
            reverse = direction < 0
            present = [d for d in rows if d.get(key) is not None]
            missing = [d for d in rows if d.get(key) is None]
            present.sort(key=lambda d: d[key], reverse=reverse)
            rows = present + missing if reverse else missing + present

        if self._skip:
            rows = rows[self._skip :]
        if self._limit is not None and self._limit > 0:
            rows = rows[: self._limit]

        return [_apply_projection(d, self._projection) for d in rows]

    def __iter__(self):
        return iter(self._materialize())


class FakeOplCollection:
    """Thread-safe in-memory fake MongoDB collection with projection recording."""

    def __init__(self, docs: list[dict[str, Any]] | None = None) -> None:
        self._docs: list[dict[str, Any]] = [copy.deepcopy(d) for d in (docs or [])]
        self._lock = threading.RLock()
        self.recorded_projections: list[tuple[str, dict[str, Any] | None]] = []

    def _matches(self, doc: dict[str, Any], query: dict[str, Any]) -> bool:
        for key, expected in query.items():
            found, actual = _get_dotted(doc, key)
            if not _match_condition(found, actual, expected):
                return False
        return True

    def insert_one(self, doc: dict[str, Any]) -> Any:
        with self._lock:
            stored = copy.deepcopy(doc)
            stored.setdefault("_id", ObjectId())
            self._docs.append(stored)
            return type("InsertResult", (), {"inserted_id": stored["_id"]})()

    def find_one(
        self,
        query: dict[str, Any],
        projection: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            self.recorded_projections.append(("find_one", copy.deepcopy(projection)))
            for doc in self._docs:
                if self._matches(doc, query):
                    return _apply_projection(doc, projection)
            return None

    def find(
        self,
        query: dict[str, Any],
        projection: dict[str, Any] | None = None,
    ) -> _FakeCursor:
        with self._lock:
            self.recorded_projections.append(("find", copy.deepcopy(projection)))
            matched = [copy.deepcopy(doc) for doc in self._docs if self._matches(doc, query)]
            return _FakeCursor(matched, projection)

    def count_documents(self, query: dict[str, Any]) -> int:
        with self._lock:
            return sum(1 for doc in self._docs if self._matches(doc, query))

    def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> _FakeUpdateResult:
        with self._lock:
            for doc in self._docs:
                if self._matches(doc, query):
                    for key, val in update.get("$set", {}).items():
                        _set_dotted(doc, key, copy.deepcopy(val))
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
            return _FakeUpdateResult(0, 0)

    def raw_doc(self, opl_id: str | ObjectId) -> dict[str, Any] | None:
        oid = opl_id if isinstance(opl_id, ObjectId) else ObjectId(opl_id)
        with self._lock:
            for doc in self._docs:
                if doc.get("_id") == oid:
                    return copy.deepcopy(doc)
            return None


class FakeRefinementService:
    """Scriptable fake RefinementService for /refine/<opl_id>/chat tests."""

    def __init__(
        self,
        db: Any,
        *,
        new_zip_bytes: bytes | None = None,
        assistant_message: str = "Applied requested refinement.",
        evaluation: dict[str, float] | None = None,
        raise_exc: Exception | None = None,
        started_event: threading.Event | None = None,
        release_event: threading.Event | None = None,
    ) -> None:
        self.db = db
        self.new_zip_bytes = new_zip_bytes or _make_zip("refined")
        self.assistant_message = assistant_message
        self.evaluation = evaluation or _make_eval(92.0, 88.0, 95.0, 93.0)
        self.raise_exc = raise_exc
        self.started_event = started_event
        self.release_event = release_event
        self.calls: list[dict[str, Any]] = []

    def refine_stream(
        self,
        opl_id: str,
        user_id: str,
        message: str,
        *,
        on_zip_saved: Any = None,
        run_browser_check: bool = False,
        model: str | None = None,
        vision_model: str | None = None,
    ):
        self.calls.append(
            {
                "opl_id": opl_id,
                "user_id": user_id,
                "message": message,
                "run_browser_check": run_browser_check,
                "model": model,
                "vision_model": vision_model,
            }
        )
        yield {"type": "progress", "step": "planning", "message": "Analyzing project"}

        if self.started_event is not None:
            self.started_event.set()
        if self.release_event is not None:
            self.release_event.wait(timeout=5.0)

        if self.raise_exc is not None:
            raise self.raise_exc

        entry = _make_history_entry(0, message, assistant_message=self.assistant_message)
        save_res = self.db.save_refinement_iteration(
            opl_id,
            user_id,
            self.new_zip_bytes,
            entry,
            self.evaluation,
        )
        data = save_res["data"]
        filename = "task_app.zip"
        doc_res = self.db.get_opl_doc_for_refinement(opl_id, user_id)
        if doc_res.get("status") == "success":
            raw_name = (doc_res["data"].get("file_name") or "").strip()
            if raw_name:
                filename = refinement_api._normalize_zip_filename(raw_name)

        download_id = on_zip_saved(self.new_zip_bytes, filename) if on_zip_saved else None
        yield {
            "type": "done",
            "iteration": data["iteration"],
            "active_iteration": data["active_iteration"],
            "refinement_iterations": data["refinement_iterations"],
            "revert_count": data["revert_count"],
            "can_revert": data["can_revert"],
            "assistant_message": self.assistant_message,
            "changed_files": ["frontend/src/App.jsx"],
            "diff_summary": entry["diff_summary"],
            "verification": entry["verification"],
            "duration_seconds": 0.25,
            "tool_calls_count": 1,
            "download_id": download_id,
            "filename": filename,
            "evaluation": data["evaluation"],
            "has_screenshot": bool(data.get("has_screenshot", False)),
        }


def _parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    """Verify strict SSE `data: <JSON>\\n\\n` framing and parse each payload."""
    assert raw_text.endswith("\n\n"), f"SSE stream must end with double newline: {raw_text!r}"
    for line in raw_text.splitlines():
        assert not line.startswith("event:"), f"Unexpected event: line in SSE stream: {line!r}"

    blocks = [block for block in raw_text.split("\n\n") if block]
    assert blocks, "Expected at least one SSE frame"
    payloads: list[dict[str, Any]] = []
    for block in blocks:
        assert block.startswith("data: "), f"SSE frame must start with 'data: ': {block!r}"
        assert "\n" not in block, f"Unexpected multiline SSE frame: {block!r}"
        payloads.append(json.loads(block[len("data: ") :]))
    return payloads


def _decode_content_disposition_filename(header_value: str) -> str:
    """Extract filename from Content-Disposition (supporting RFC 5987 filename*)."""
    match_ext = re.search(r"filename\*=UTF-8''([^;]+)", header_value, flags=re.IGNORECASE)
    if match_ext:
        return unquote(match_ext.group(1))
    match_plain = re.search(r'filename="?([^";]+)"?', header_value, flags=re.IGNORECASE)
    if match_plain:
        return match_plain.group(1)
    raise AssertionError(f"Could not extract filename from header: {header_value!r}")


def _build_test_app(
    opl_collection: Any,
    refinement_service_factory: Any = None,
) -> Flask:
    """Create a Flask test app registering refinement, agent, and files blueprints."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(refinementAPI)
    app.register_blueprint(agentAPI)
    app.register_blueprint(filesAPI)
    app.extensions["opl_collection"] = opl_collection
    if refinement_service_factory is not None:
        app.extensions["refinement_service_factory"] = refinement_service_factory
    return app


class _RefinementAPITestCase(unittest.TestCase):
    """Shared setup/teardown isolating global ZIP_CACHE and _ACTIVE_REFINEMENTS."""

    def setUp(self) -> None:
        with ZIP_CACHE._lock:
            ZIP_CACHE._cache.clear()
        with _ACTIVE_REFINEMENTS_LOCK:
            _ACTIVE_REFINEMENTS.clear()

        self.user_id = "user-owner"
        self.other_user_id = "user-other"
        self.opl_id = str(ObjectId())
        self.opl_data = "System manages Task.\nUser creates Task.\n"
        self.zip_0 = _make_zip("v0-original")
        self.zip_1 = _make_zip("v1-refined")
        self.zip_2 = _make_zip("v2-refined")
        self.eval_0 = _make_eval(75.0, 70.0, 80.0, 75.0)
        self.eval_1 = _make_eval(84.0, 80.0, 88.0, 84.0)
        self.eval_2 = _make_eval(92.0, 88.0, 95.0, 93.0)

        self.coll = FakeOplCollection(
            [
                {
                    "_id": ObjectId(self.opl_id),
                    "user_id": self.user_id,
                    "file_name": "task_app.opl",
                    "opl_data": self.opl_data,
                    "generated_code": self.zip_0,
                    "created_at": datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
                    **self.eval_0,
                }
            ]
        )

    def tearDown(self) -> None:
        with ZIP_CACHE._lock:
            ZIP_CACHE._cache.clear()
        with _ACTIVE_REFINEMENTS_LOCK:
            _ACTIVE_REFINEMENTS.clear()

    def _seed_refined_v2(self, *, opl_id: str | None = None, file_name: str = "task_app.opl") -> str:
        target_id = opl_id or str(ObjectId())
        now = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
        self.coll.insert_one(
            {
                "_id": ObjectId(target_id),
                "user_id": self.user_id,
                "file_name": file_name,
                "opl_data": self.opl_data,
                "generated_code": self.zip_2,
                "original_generated_code": self.zip_0,
                "has_original": True,
                "refinement_iterations": 2,
                "active_iteration": 2,
                "previous_iteration": 1,
                "revert_count": 0,
                "refinement_snapshots": [
                    {"iteration": 0, "zip_bytes": self.zip_0, "created_at": now, "evaluation": self.eval_0},
                    {"iteration": 1, "zip_bytes": self.zip_1, "created_at": now, "evaluation": self.eval_1},
                ],
                "refinement_screenshots": [b"fake-png-bytes"],
                "refinement_history": [
                    _make_history_entry(1, "Add dark mode"),
                    _make_history_entry(2, "Improve buttons"),
                ],
                "created_at": now,
                **self.eval_2,
            }
        )
        return target_id

    def _seed_refined_v1(self, *, opl_id: str | None = None) -> str:
        target_id = opl_id or str(ObjectId())
        now = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)
        self.coll.insert_one(
            {
                "_id": ObjectId(target_id),
                "user_id": self.user_id,
                "file_name": "single_turn.opl",
                "opl_data": self.opl_data,
                "generated_code": self.zip_1,
                "original_generated_code": self.zip_0,
                "has_original": True,
                "refinement_iterations": 1,
                "active_iteration": 1,
                "previous_iteration": 0,
                "revert_count": 0,
                "refinement_snapshots": [
                    {"iteration": 0, "zip_bytes": self.zip_0, "created_at": now, "evaluation": self.eval_0},
                ],
                "refinement_history": [_make_history_entry(1, "Add footer")],
                "created_at": now,
                **self.eval_1,
            }
        )
        return target_id


class TestFakeCollectionProjectionGuard(unittest.TestCase):
    """Sanity check that FakeOplCollection enforces MongoDB projection rules."""

    def test_rejects_mixed_inclusion_and_exclusion(self) -> None:
        coll = FakeOplCollection([{"_id": ObjectId(), "a": 1, "b": 2}])
        with self.assertRaises(ValueError):
            coll.find_one({}, {"a": 1, "b": 0})
        with self.assertRaises(ValueError):
            list(coll.find({}, {"a": 1, "b": 0}))

        # _id: 0 combined with inclusion IS valid in MongoDB.
        doc = coll.find_one({}, {"_id": 0, "a": 1})
        self.assertEqual(doc, {"a": 1})


class TestZipCacheInterop(_RefinementAPITestCase):
    """Area 1: ZIP_CACHE singleton identity, download interop, and launch version_suffix."""

    def test_zip_cache_singleton_identity(self) -> None:
        self.assertIs(agent_api.ZIP_CACHE, refinement_api.ZIP_CACHE)
        self.assertIs(refinement_api.ZIP_CACHE, zip_cache.ZIP_CACHE)

    def test_chat_download_id_and_launch_version_suffix_lifecycle(self) -> None:
        created_services: list[FakeRefinementService] = []
        zips = iter([self.zip_1, self.zip_2])

        def factory(db: Any) -> FakeRefinementService:
            svc = FakeRefinementService(db, new_zip_bytes=next(zips))
            created_services.append(svc)
            return svc

        app = _build_test_app(self.coll, refinement_service_factory=factory)
        client = app.test_client()

        # Chat iteration 1 -> download_id works with /agent/generate/download
        resp1 = client.post(
            f"/refine/{self.opl_id}/chat",
            json={"user_id": self.user_id, "message": "Turn 1"},
        )
        self.assertEqual(resp1.status_code, 200)
        events1 = _parse_sse_frames(resp1.get_data(as_text=True))
        done1 = events1[-1]
        self.assertEqual(done1["type"], "done")
        dl_id_v1 = done1["download_id"]
        self.assertTrue(dl_id_v1)

        dl_ok = client.get(
            "/agent/generate/download",
            query_string={"download_id": dl_id_v1, "user_id": self.user_id},
        )
        self.assertEqual(dl_ok.status_code, 200)
        self.assertEqual(dl_ok.data, self.zip_1)

        dl_wrong_user = client.get(
            "/agent/generate/download",
            query_string={"download_id": dl_id_v1, "user_id": self.other_user_id},
        )
        self.assertEqual(dl_wrong_user.status_code, 404)

        with mock.patch("api.agent_api.launch_project_in_vscode") as mock_launch:
            mock_launch.return_value = {"extract_path": "/tmp/mock", "message": "ok"}

            launch1 = client.post(
                "/agent/launch",
                json={"download_id": dl_id_v1, "user_id": self.user_id},
            )
            self.assertEqual(launch1.status_code, 200)
            self.assertEqual(mock_launch.call_args.kwargs["version_suffix"], "v1")

            # Chat iteration 2 -> revert v2 -> v1 -> launch forwards "v1"
            resp2 = client.post(
                f"/refine/{self.opl_id}/chat",
                json={"user_id": self.user_id, "message": "Turn 2"},
            )
            self.assertEqual(resp2.status_code, 200)
            _parse_sse_frames(resp2.get_data(as_text=True))

            revert = client.post(
                f"/refine/{self.opl_id}/revert",
                json={"user_id": self.user_id},
            )
            self.assertEqual(revert.status_code, 200)
            dl_id_reverted = revert.get_json()["data"]["download_id"]

            launch_rev = client.post(
                "/agent/launch",
                json={"download_id": dl_id_reverted, "user_id": self.user_id},
            )
            self.assertEqual(launch_rev.status_code, 200)
            self.assertEqual(mock_launch.call_args.kwargs["version_suffix"], "v1")

            # Reset -> launch forwards None
            reset = client.post(
                f"/refine/{self.opl_id}/reset",
                json={"user_id": self.user_id},
            )
            self.assertEqual(reset.status_code, 200)
            dl_id_reset = reset.get_json()["data"]["download_id"]

            launch_reset = client.post(
                "/agent/launch",
                json={"download_id": dl_id_reset, "user_id": self.user_id},
            )
            self.assertEqual(launch_reset.status_code, 200)
            self.assertIsNone(mock_launch.call_args.kwargs["version_suffix"])


class TestGetHistory(_RefinementAPITestCase):
    """Area 2: GET /refine/<opl_id>/history."""

    def test_history_200_exact_shape_and_projection_hygiene(self) -> None:
        opl_id = self._seed_refined_v2()
        app = _build_test_app(self.coll)
        client = app.test_client()

        resp = client.get(f"/refine/{opl_id}/history", query_string={"user_id": self.user_id})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["success"])
        data = body["data"]
        self.assertEqual(set(data.keys()), EXPECTED_HISTORY_DATA_KEYS)
        for blob_key in BLOB_KEYS:
            self.assertNotIn(blob_key, data)
        self.assertFalse(_contains_bytes(data))
        self.assertEqual(data["opl_id"], opl_id)
        self.assertEqual(data["file_name"], "task_app.opl")
        self.assertEqual(data["refinement_iterations"], 2)
        self.assertEqual(data["active_iteration"], 2)
        self.assertEqual(data["revert_count"], 0)
        self.assertTrue(data["has_original"])
        self.assertTrue(data["can_revert"])
        self.assertEqual(data["evaluation"], self.eval_2)
        self.assertEqual(len(data["history"]), 2)
        self.assertIs(data["history"][0]["has_screenshot"], False)
        self.assertIs(data["history"][1]["has_screenshot"], False)
        self.assertEqual(data["default_model"], CONFIG["gemini"]["model"])
        self.assertEqual(data["default_vision_model"], CONFIG["gemini"]["vision_model"])
        self.assertIn(CONFIG["gemini"]["model"], data["available_models"])
        self.assertIn(CONFIG["gemini"]["vision_model"], data["available_models"])
        for configured_model in CONFIG["gemini"].get("all_models") or []:
            self.assertIn(configured_model, data["available_models"])

        op, proj = self.coll.recorded_projections[-1]
        self.assertEqual(op, "find_one")
        self.assertIsNotNone(proj)
        assert proj is not None
        for blob_key in BLOB_KEYS:
            self.assertEqual(proj.get(blob_key), 0)

    def test_history_errors_400_404_503(self) -> None:
        app = _build_test_app(self.coll)
        client = app.test_client()

        self.assertEqual(
            client.get("/refine/not-an-oid/history", query_string={"user_id": self.user_id}).status_code,
            400,
        )
        self.assertEqual(client.get(f"/refine/{self.opl_id}/history").status_code, 400)
        self.assertEqual(
            client.get(f"/refine/{self.opl_id}/history", query_string={"user_id": "   "}).status_code,
            400,
        )
        self.assertEqual(
            client.get(
                f"/refine/{self.opl_id}/history", query_string={"user_id": self.other_user_id}
            ).status_code,
            404,
        )
        self.assertEqual(
            client.get(
                f"/refine/{ObjectId()}/history", query_string={"user_id": self.user_id}
            ).status_code,
            404,
        )

        app_no_db = _build_test_app(None)
        self.assertEqual(
            app_no_db.test_client()
            .get(f"/refine/{self.opl_id}/history", query_string={"user_id": self.user_id})
            .status_code,
            503,
        )


class TestChatRefine(_RefinementAPITestCase):
    """Area 3: POST /refine/<opl_id>/chat."""

    def test_chat_503_when_db_none(self) -> None:
        client = _build_test_app(None).test_client()
        resp = client.post(
            f"/refine/{self.opl_id}/chat",
            json={"user_id": self.user_id, "message": "Change color"},
        )
        self.assertEqual(resp.status_code, 503)

    def test_chat_400_validation_and_10000_char_boundary(self) -> None:
        services: list[FakeRefinementService] = []
        app = _build_test_app(
            self.coll,
            refinement_service_factory=lambda db: services.append(FakeRefinementService(db)) or services[-1],
        )
        client = app.test_client()

        bad_cases = [
            ("bad-oid", {"user_id": self.user_id, "message": "hi"}),
            (self.opl_id, {"message": "hi"}),
            (self.opl_id, {"user_id": "   ", "message": "hi"}),
            (self.opl_id, {"user_id": 123, "message": "hi"}),
            (self.opl_id, {"user_id": self.user_id, "message": ""}),
            (self.opl_id, {"user_id": self.user_id, "message": "   \n\t"}),
            (self.opl_id, {"user_id": self.user_id, "message": ["not-a-str"]}),
            (self.opl_id, {"user_id": self.user_id, "message": "a" * (MAX_MESSAGE_LENGTH + 1)}),
        ]
        for oid, payload in bad_cases:
            with self.subTest(oid=oid, payload_keys=list(payload.keys())):
                self.assertEqual(client.post(f"/refine/{oid}/chat", json=payload).status_code, 400)

        # Exactly 10,000 characters succeeds.
        exact_msg = "x" * MAX_MESSAGE_LENGTH
        resp_ok = client.post(
            f"/refine/{self.opl_id}/chat",
            json={"user_id": self.user_id, "message": exact_msg},
        )
        self.assertEqual(resp_ok.status_code, 200)
        events = _parse_sse_frames(resp_ok.get_data(as_text=True))
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(len(services[-1].calls[0]["message"]), MAX_MESSAGE_LENGTH)

    def test_chat_404_missing_wrong_user_and_no_generated_code(self) -> None:
        no_code_id = str(ObjectId())
        self.coll.insert_one(
            {
                "_id": ObjectId(no_code_id),
                "user_id": self.user_id,
                "file_name": "empty.opl",
                "opl_data": self.opl_data,
            }
        )
        client = _build_test_app(self.coll).test_client()

        for oid, uid in [
            (str(ObjectId()), self.user_id),
            (self.opl_id, self.other_user_id),
            (no_code_id, self.user_id),
        ]:
            resp = client.post(
                f"/refine/{oid}/chat",
                json={"user_id": uid, "message": "Update"},
            )
            self.assertEqual(resp.status_code, 404)

    def test_chat_sse_headers_wire_format_hebrew_and_opl_immutability(self) -> None:
        hebrew_file = "מערכת_משימות.opl"
        hebrew_prompt = "הוסף כפתור שמירה בעברית"
        hebrew_reply = "הוספתי כפתור שמירה בצד ימין"
        hebrew_id = str(ObjectId())
        self.coll.insert_one(
            {
                "_id": ObjectId(hebrew_id),
                "user_id": self.user_id,
                "file_name": hebrew_file,
                "opl_data": self.opl_data,
                "generated_code": self.zip_0,
                **self.eval_0,
            }
        )

        services: list[FakeRefinementService] = []

        def factory(db: Any) -> FakeRefinementService:
            svc = FakeRefinementService(
                db,
                new_zip_bytes=self.zip_1,
                assistant_message=hebrew_reply,
            )
            services.append(svc)
            return svc

        client = _build_test_app(self.coll, refinement_service_factory=factory).test_client()
        resp = client.post(
            f"/refine/{hebrew_id}/chat",
            json={"user_id": self.user_id, "message": hebrew_prompt},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/event-stream")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-cache")
        self.assertEqual(resp.headers.get("X-Accel-Buffering"), "no")
        self.assertEqual(resp.headers.get("Connection"), "close")

        raw_sse = resp.get_data(as_text=True)
        self.assertIn(hebrew_reply, raw_sse)
        self.assertIn("מערכת_משימות.zip", raw_sse)
        self.assertNotIn("\\u05", raw_sse)

        events = _parse_sse_frames(raw_sse)
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["assistant_message"], hebrew_reply)
        self.assertEqual(done["filename"], "מערכת_משימות.zip")
        cached = ZIP_CACHE.get_zip(done["download_id"], self.user_id)
        self.assertIsNotNone(cached)
        assert cached is not None
        self.assertEqual(cached["zip_bytes"], self.zip_1)
        self.assertEqual(cached["version_suffix"], "v1")

        self.assertTrue(services[0].calls[0]["run_browser_check"])
        self.assertEqual(services[0].calls[0]["message"], hebrew_prompt)

        raw_doc = self.coll.raw_doc(hebrew_id)
        assert raw_doc is not None
        self.assertEqual(raw_doc["opl_data"], self.opl_data)

    def test_chat_409_concurrency_and_lock_release_paths(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def blocking_factory(db: Any) -> FakeRefinementService:
            return FakeRefinementService(
                db,
                new_zip_bytes=self.zip_1,
                started_event=started,
                release_event=release,
            )

        app = _build_test_app(self.coll, refinement_service_factory=blocking_factory)
        first_result: dict[str, Any] = {}

        def run_first() -> None:
            with app.test_client() as c1:
                r = c1.post(
                    f"/refine/{self.opl_id}/chat",
                    json={"user_id": self.user_id, "message": "First request"},
                    buffered=False,
                )
                first_result["status"] = r.status_code
                chunks = list(r.response)
                r.close()
                first_result["text"] = b"".join(chunks).decode("utf-8")

        thread = threading.Thread(target=run_first, daemon=True)
        thread.start()
        self.assertTrue(started.wait(timeout=5.0), "First SSE stream did not start in time")

        try:
            conflict = app.test_client().post(
                f"/refine/{self.opl_id}/chat",
                json={"user_id": self.user_id, "message": "Concurrent request"},
            )
            self.assertEqual(conflict.status_code, 409)
        finally:
            release.set()
            thread.join(timeout=5.0)

        self.assertEqual(first_result.get("status"), 200)
        self.assertEqual(_parse_sse_frames(first_result["text"])[-1]["type"], "done")
        self.assertNotIn(self.opl_id, _ACTIVE_REFINEMENTS)

        # Lock released after stream exception -> yields error event.
        def stream_err_factory(db: Any) -> FakeRefinementService:
            return FakeRefinementService(db, raise_exc=RuntimeError("boom during stream"))

        app_stream_err = _build_test_app(self.coll, refinement_service_factory=stream_err_factory)
        err_resp = app_stream_err.test_client().post(
            f"/refine/{self.opl_id}/chat",
            json={"user_id": self.user_id, "message": "Trigger stream error"},
        )
        self.assertEqual(err_resp.status_code, 200)
        err_events = _parse_sse_frames(err_resp.get_data(as_text=True))
        self.assertEqual(err_events[-1], {"type": "error", "message": "boom during stream"})
        self.assertNotIn(self.opl_id, _ACTIVE_REFINEMENTS)

        # Lock released after factory raises -> returns 500.
        def exploding_factory(_db: Any) -> FakeRefinementService:
            raise RuntimeError("factory init failed")

        app_factory_err = _build_test_app(self.coll, refinement_service_factory=exploding_factory)
        f_resp = app_factory_err.test_client().post(
            f"/refine/{self.opl_id}/chat",
            json={"user_id": self.user_id, "message": "Trigger factory error"},
        )
        self.assertEqual(f_resp.status_code, 500)
        self.assertFalse(f_resp.get_json()["success"])
        self.assertNotIn(self.opl_id, _ACTIVE_REFINEMENTS)

        # Confirm follow-up request succeeds now that the lock is clean.
        app_ok = _build_test_app(
            self.coll,
            refinement_service_factory=lambda db: FakeRefinementService(db, new_zip_bytes=self.zip_2),
        )
        after_resp = app_ok.test_client().post(
            f"/refine/{self.opl_id}/chat",
            json={"user_id": self.user_id, "message": "After recovery"},
        )
        self.assertEqual(after_resp.status_code, 200)
        self.assertEqual(_parse_sse_frames(after_resp.get_data(as_text=True))[-1]["type"], "done")

    def test_chat_run_browser_check_and_model_override_forwarding_and_validation(self) -> None:
        services: list[FakeRefinementService] = []

        def factory(db: Any) -> FakeRefinementService:
            svc = FakeRefinementService(db, new_zip_bytes=self.zip_1)
            services.append(svc)
            return svc

        client = _build_test_app(self.coll, refinement_service_factory=factory).test_client()
        allowed = refinement_api._allowed_models()
        chosen_model = allowed[0]
        chosen_vision = allowed[-1]

        # Valid overrides + explicit run_browser_check=False.
        r_false = client.post(
            f"/refine/{self.opl_id}/chat",
            json={
                "user_id": self.user_id,
                "message": "Turn A",
                "run_browser_check": False,
                "model": f"  {chosen_model}  ",
                "vision_model": f" {chosen_vision} ",
            },
        )
        self.assertEqual(r_false.status_code, 200)
        _parse_sse_frames(r_false.get_data(as_text=True))
        call_a = services[-1].calls[0]
        self.assertIs(call_a["run_browser_check"], False)
        self.assertEqual(call_a["model"], chosen_model)
        self.assertEqual(call_a["vision_model"], chosen_vision)

        # Explicit run_browser_check=True + empty/whitespace models -> None.
        r_true = client.post(
            f"/refine/{self.opl_id}/chat",
            json={
                "user_id": self.user_id,
                "message": "Turn B",
                "run_browser_check": True,
                "model": "   ",
                "vision_model": "",
            },
        )
        self.assertEqual(r_true.status_code, 200)
        _parse_sse_frames(r_true.get_data(as_text=True))
        call_b = services[-1].calls[0]
        self.assertIs(call_b["run_browser_check"], True)
        self.assertIsNone(call_b["model"])
        self.assertIsNone(call_b["vision_model"])

        # Explicit null run_browser_check defaults to True; null models -> None.
        r_null = client.post(
            f"/refine/{self.opl_id}/chat",
            json={
                "user_id": self.user_id,
                "message": "Turn C",
                "run_browser_check": None,
                "model": None,
                "vision_model": None,
            },
        )
        self.assertEqual(r_null.status_code, 200)
        _parse_sse_frames(r_null.get_data(as_text=True))
        call_c = services[-1].calls[0]
        self.assertIs(call_c["run_browser_check"], True)
        self.assertIsNone(call_c["model"])
        self.assertIsNone(call_c["vision_model"])

        # Validation errors -> 400.
        bad_payloads = [
            {"user_id": self.user_id, "message": "x", "run_browser_check": "true"},
            {"user_id": self.user_id, "message": "x", "run_browser_check": 1},
            {"user_id": self.user_id, "message": "x", "run_browser_check": []},
            {"user_id": self.user_id, "message": "x", "model": "unlisted-model-xyz"},
            {"user_id": self.user_id, "message": "x", "model": 123},
            {"user_id": self.user_id, "message": "x", "vision_model": "unlisted-vision-xyz"},
            {"user_id": self.user_id, "message": "x", "vision_model": ["bad"]},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                resp = client.post(f"/refine/{self.opl_id}/chat", json=payload)
                self.assertEqual(resp.status_code, 400)
                self.assertFalse(resp.get_json()["success"])


class TestGetScreenshot(_RefinementAPITestCase):
    """GET /refine/<opl_id>/screenshot/<int:iteration>."""

    def test_get_screenshot_200_headers_and_errors(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\nmock-screenshot-body"
        oid = str(ObjectId())
        now = datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc)
        entry = _make_history_entry(1, "Capture UI")
        entry["has_screenshot"] = True
        self.coll.insert_one(
            {
                "_id": ObjectId(oid),
                "user_id": self.user_id,
                "file_name": "ui_app.opl",
                "opl_data": self.opl_data,
                "generated_code": self.zip_1,
                "original_generated_code": self.zip_0,
                "refinement_iterations": 1,
                "active_iteration": 1,
                "refinement_history": [entry],
                "refinement_screenshots": [
                    {"iteration": 1, "png_bytes": png_bytes, "created_at": now}
                ],
                "created_at": now,
                **self.eval_1,
            }
        )

        client = _build_test_app(self.coll).test_client()

        # Owner receives exact PNG bytes with private cache header.
        ok = client.get(f"/refine/{oid}/screenshot/1", query_string={"user_id": self.user_id})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.mimetype, "image/png")
        self.assertEqual(ok.headers.get("Cache-Control"), "private, max-age=300")
        self.assertEqual(ok.data, png_bytes)

        # History reports has_screenshot=True without leaking binary bytes.
        hist = client.get(f"/refine/{oid}/history", query_string={"user_id": self.user_id})
        self.assertEqual(hist.status_code, 200)
        hist_data = hist.get_json()["data"]
        self.assertIs(hist_data["history"][0]["has_screenshot"], True)
        self.assertNotIn("refinement_screenshots", hist_data)
        self.assertFalse(_contains_bytes(hist_data))

        # 404 cases: wrong user, missing project, missing iteration.
        self.assertEqual(
            client.get(
                f"/refine/{oid}/screenshot/1", query_string={"user_id": self.other_user_id}
            ).status_code,
            404,
        )
        self.assertEqual(
            client.get(
                f"/refine/{ObjectId()}/screenshot/1", query_string={"user_id": self.user_id}
            ).status_code,
            404,
        )
        self.assertEqual(
            client.get(
                f"/refine/{oid}/screenshot/2", query_string={"user_id": self.user_id}
            ).status_code,
            404,
        )

        # 400 cases: invalid opl_id, missing/blank user_id, iteration 0.
        self.assertEqual(
            client.get(
                "/refine/not-an-oid/screenshot/1", query_string={"user_id": self.user_id}
            ).status_code,
            400,
        )
        self.assertEqual(client.get(f"/refine/{oid}/screenshot/1").status_code, 400)
        self.assertEqual(
            client.get(f"/refine/{oid}/screenshot/1", query_string={"user_id": "  "}).status_code,
            400,
        )
        self.assertEqual(
            client.get(f"/refine/{oid}/screenshot/0", query_string={"user_id": self.user_id}).status_code,
            400,
        )

        # 503 when DB is unconfigured.
        self.assertEqual(
            _build_test_app(None)
            .test_client()
            .get(f"/refine/{oid}/screenshot/1", query_string={"user_id": self.user_id})
            .status_code,
            503,
        )


class TestRevertRefinement(_RefinementAPITestCase):
    """Area 4: POST /refine/<opl_id>/revert."""

    def test_revert_v2_to_v1_and_v1_to_v0_cache_suffixes(self) -> None:
        v2_id = self._seed_refined_v2()
        v1_id = self._seed_refined_v1()
        client = _build_test_app(self.coll).test_client()

        # v2 -> v1
        r2 = client.post(f"/refine/{v2_id}/revert", json={"user_id": self.user_id})
        self.assertEqual(r2.status_code, 200)
        data2 = r2.get_json()["data"]
        self.assertNotIn("new_zip_bytes", data2)
        self.assertEqual(data2["active_iteration"], 1)
        self.assertEqual(data2["refinement_iterations"], 2)
        self.assertEqual(data2["revert_count"], 1)
        self.assertFalse(data2["can_revert"])
        self.assertTrue(data2["has_original"])
        self.assertEqual(data2["evaluation"], self.eval_1)
        self.assertEqual(data2["filename"], "task_app.zip")
        cached2 = ZIP_CACHE.get_zip(data2["download_id"], self.user_id)
        self.assertIsNotNone(cached2)
        assert cached2 is not None
        self.assertEqual(cached2["zip_bytes"], self.zip_1)
        self.assertEqual(cached2["version_suffix"], "v1")

        raw2 = self.coll.raw_doc(v2_id)
        assert raw2 is not None
        self.assertEqual(raw2["generated_code"], self.zip_1)
        self.assertEqual(raw2["overall_score"], self.eval_1["overall_score"])

        # v1 -> v0
        r1 = client.post(f"/refine/{v1_id}/revert", json={"user_id": self.user_id})
        self.assertEqual(r1.status_code, 200)
        data1 = r1.get_json()["data"]
        self.assertNotIn("new_zip_bytes", data1)
        self.assertEqual(data1["active_iteration"], 0)
        self.assertFalse(data1["can_revert"])
        self.assertEqual(data1["revert_count"], 1)
        self.assertEqual(data1["evaluation"], self.eval_0)
        cached1 = ZIP_CACHE.get_zip(data1["download_id"], self.user_id)
        self.assertIsNotNone(cached1)
        assert cached1 is not None
        self.assertEqual(cached1["zip_bytes"], self.zip_0)
        self.assertIsNone(cached1["version_suffix"])

    def test_revert_errors_400_404_503(self) -> None:
        client = _build_test_app(self.coll).test_client()

        self.assertEqual(
            client.post(f"/refine/{self.opl_id}/revert", json={"user_id": self.user_id}).status_code,
            400,
        )
        self.assertEqual(
            client.post("/refine/invalid-id/revert", json={"user_id": self.user_id}).status_code,
            400,
        )
        self.assertEqual(client.post(f"/refine/{self.opl_id}/revert", json={}).status_code, 400)
        self.assertEqual(
            client.post(f"/refine/{self.opl_id}/revert", json={"user_id": 42}).status_code,
            400,
        )
        self.assertEqual(
            client.post(f"/refine/{self.opl_id}/revert", json={"user_id": self.other_user_id}).status_code,
            404,
        )
        self.assertEqual(
            client.post(f"/refine/{ObjectId()}/revert", json={"user_id": self.user_id}).status_code,
            404,
        )
        self.assertEqual(
            _build_test_app(None)
            .test_client()
            .post(f"/refine/{self.opl_id}/revert", json={"user_id": self.user_id})
            .status_code,
            503,
        )


class TestResetRefinement(_RefinementAPITestCase):
    """Area 5: POST /refine/<opl_id>/reset."""

    def test_reset_restores_original_and_caches_without_suffix(self) -> None:
        v2_id = self._seed_refined_v2()
        client = _build_test_app(self.coll).test_client()

        resp = client.post(f"/refine/{v2_id}/reset", json={"user_id": self.user_id})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()["data"]
        self.assertNotIn("new_zip_bytes", data)
        self.assertEqual(data["active_iteration"], 0)
        self.assertEqual(data["refinement_iterations"], 2)
        self.assertFalse(data["can_revert"])
        self.assertTrue(data["has_original"])
        self.assertEqual(data["revert_count"], 1)
        self.assertEqual(data["evaluation"], self.eval_0)
        cached = ZIP_CACHE.get_zip(data["download_id"], self.user_id)
        self.assertIsNotNone(cached)
        assert cached is not None
        self.assertEqual(cached["zip_bytes"], self.zip_0)
        self.assertIsNone(cached["version_suffix"])

    def test_reset_errors_400_404_503(self) -> None:
        client = _build_test_app(self.coll).test_client()

        self.assertEqual(
            client.post(f"/refine/{self.opl_id}/reset", json={"user_id": self.user_id}).status_code,
            400,
        )
        self.assertEqual(
            client.post("/refine/invalid-id/reset", json={"user_id": self.user_id}).status_code,
            400,
        )
        self.assertEqual(client.post(f"/refine/{self.opl_id}/reset", json={}).status_code, 400)
        self.assertEqual(
            client.post(f"/refine/{self.opl_id}/reset", json={"user_id": self.other_user_id}).status_code,
            404,
        )
        self.assertEqual(
            client.post(f"/refine/{ObjectId()}/reset", json={"user_id": self.user_id}).status_code,
            404,
        )
        self.assertEqual(
            _build_test_app(None)
            .test_client()
            .post(f"/refine/{self.opl_id}/reset", json={"user_id": self.user_id})
            .status_code,
            503,
        )

    def test_revert_reset_and_chat_share_case_insensitive_lock(self) -> None:
        v2_id = self._seed_refined_v2()
        upper_id = v2_id.upper()
        client = _build_test_app(self.coll).test_client()

        self.assertTrue(refinement_api._try_acquire_refinement(v2_id))
        try:
            self.assertEqual(
                client.post(f"/refine/{upper_id}/revert", json={"user_id": self.user_id}).status_code,
                409,
            )
            self.assertEqual(
                client.post(f"/refine/{upper_id}/reset", json={"user_id": self.user_id}).status_code,
                409,
            )
            self.assertEqual(
                client.post(
                    f"/refine/{upper_id}/chat",
                    json={"user_id": self.user_id, "message": "concurrent"},
                ).status_code,
                409,
            )
        finally:
            refinement_api._release_refinement(upper_id)

        self.assertEqual(len(refinement_api._ACTIVE_REFINEMENTS), 0)
        resp = client.post(f"/refine/{v2_id}/revert", json={"user_id": self.user_id})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(refinement_api._ACTIVE_REFINEMENTS), 0)


class TestDownloadOriginal(_RefinementAPITestCase):
    """Area 6: GET /refine/<opl_id>/download-original."""

    def test_download_original_filename_normalization_and_fallback(self) -> None:
        cases = [
            ("myproj.opl", "myproj_original.zip"),
            ("myproj.zip", "myproj_original.zip"),
            ("myproj", "myproj_original.zip"),
            ("", "generated_project_original.zip"),
            (".hidden", ".hidden_original.zip"),
            ("פרויקט_שלנו.opl", "פרויקט_שלנו_original.zip"),
            ("../../evil/foo.opl", "foo_original.zip"),
            (r"C:\evil\bar.zip", "bar_original.zip"),
            ("..", "generated_project_original.zip"),
        ]
        client = _build_test_app(self.coll).test_client()

        for raw_name, expected_name in cases:
            with self.subTest(file_name=raw_name):
                oid = self._seed_refined_v2(file_name=raw_name)
                resp = client.get(
                    f"/refine/{oid}/download-original",
                    query_string={"user_id": self.user_id},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.mimetype, "application/zip")
                self.assertEqual(resp.data, self.zip_0)
                self.assertNotEqual(resp.data, self.zip_2)
                actual_name = _decode_content_disposition_filename(
                    resp.headers["Content-Disposition"]
                )
                self.assertEqual(actual_name, expected_name)

        # Unrefined project falls back to generated_code.
        fallback = client.get(
            f"/refine/{self.opl_id}/download-original",
            query_string={"user_id": self.user_id},
        )
        self.assertEqual(fallback.status_code, 200)
        self.assertEqual(fallback.data, self.zip_0)
        self.assertEqual(
            _decode_content_disposition_filename(fallback.headers["Content-Disposition"]),
            "task_app_original.zip",
        )

    def test_download_original_errors_400_404_503(self) -> None:
        no_code_id = str(ObjectId())
        self.coll.insert_one(
            {
                "_id": ObjectId(no_code_id),
                "user_id": self.user_id,
                "file_name": "empty.opl",
                "opl_data": self.opl_data,
            }
        )
        client = _build_test_app(self.coll).test_client()

        self.assertEqual(
            client.get(
                f"/refine/{no_code_id}/download-original",
                query_string={"user_id": self.user_id},
            ).status_code,
            404,
        )
        self.assertEqual(
            client.get(
                f"/refine/{self.opl_id}/download-original",
                query_string={"user_id": self.other_user_id},
            ).status_code,
            404,
        )
        self.assertEqual(
            client.get(
                f"/refine/{ObjectId()}/download-original",
                query_string={"user_id": self.user_id},
            ).status_code,
            404,
        )
        self.assertEqual(
            client.get(
                "/refine/not-an-oid/download-original",
                query_string={"user_id": self.user_id},
            ).status_code,
            400,
        )
        self.assertEqual(client.get(f"/refine/{self.opl_id}/download-original").status_code, 400)
        self.assertEqual(
            _build_test_app(None)
            .test_client()
            .get(f"/refine/{self.opl_id}/download-original", query_string={"user_id": self.user_id})
            .status_code,
            503,
        )


class TestFilesAPI(_RefinementAPITestCase):
    """Area 7: api/files.py projections, summary fields, and launch version_suffix."""

    def test_myprojects_pure_inclusion_projection_and_defaults(self) -> None:
        v2_id = self._seed_refined_v2()
        client = _build_test_app(self.coll).test_client()

        resp = client.get(f"/file/myprojects/{self.user_id}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["total"], 2)

        # Verify pure inclusion projection excluding heavy/OPL fields.
        find_projections = [p for op, p in self.coll.recorded_projections if op == "find"]
        self.assertGreaterEqual(len(find_projections), 1)
        summary_proj = find_projections[0]
        self.assertIsNotNone(summary_proj)
        assert summary_proj is not None
        self.assertTrue(all(bool(v) for v in summary_proj.values()))
        for forbidden in (
            "generated_code",
            "original_generated_code",
            "refinement_snapshots",
            "refinement_screenshots",
            "refinement_history",
            "opl_data",
        ):
            self.assertNotIn(forbidden, summary_proj)

        by_id = {row["id"]: row for row in body["data"]}
        self.assertEqual(by_id[v2_id]["refinement_iterations"], 2)
        self.assertEqual(by_id[v2_id]["active_iteration"], 2)
        self.assertEqual(by_id[v2_id]["revert_count"], 0)
        self.assertTrue(by_id[v2_id]["has_generated_code"])

        # Unrefined project defaults refinement fields to 0.
        self.assertEqual(by_id[self.opl_id]["refinement_iterations"], 0)
        self.assertEqual(by_id[self.opl_id]["active_iteration"], 0)
        self.assertEqual(by_id[self.opl_id]["revert_count"], 0)
        self.assertTrue(by_id[self.opl_id]["has_generated_code"])

    def test_myprojects_never_returns_dict_refinement_screenshots(self) -> None:
        shot_id = str(ObjectId())
        now = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)
        png_bytes = b"\x89PNG\r\n\x1a\nsecret-screenshot-payload"
        self.coll.insert_one(
            {
                "_id": ObjectId(shot_id),
                "user_id": self.user_id,
                "file_name": "with_shots.opl",
                "opl_data": self.opl_data,
                "generated_code": self.zip_1,
                "refinement_iterations": 1,
                "active_iteration": 1,
                "revert_count": 0,
                "refinement_screenshots": [
                    {"iteration": 1, "png_bytes": png_bytes, "created_at": now}
                ],
                "created_at": now,
                **self.eval_1,
            }
        )
        client = _build_test_app(self.coll).test_client()
        resp = client.get(f"/file/myprojects/{self.user_id}")
        self.assertEqual(resp.status_code, 200)
        raw_text = resp.get_data(as_text=True)
        self.assertNotIn("refinement_screenshots", raw_text)
        self.assertNotIn("secret-screenshot-payload", raw_text)
        body = resp.get_json()
        self.assertFalse(_contains_bytes(body))
        for row in body["data"]:
            self.assertNotIn("refinement_screenshots", row)

    def test_download_and_launch_minimal_projections_and_suffix(self) -> None:
        v2_id = self._seed_refined_v2()
        client = _build_test_app(self.coll).test_client()

        dl = client.get(f"/file/download/{v2_id}", query_string={"user_id": self.user_id})
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.data, self.zip_2)
        self.assertEqual(
            self.coll.recorded_projections[-1],
            ("find_one", {"generated_code": 1, "file_name": 1}),
        )

        with mock.patch("api.files.launch_project_in_vscode") as mock_launch:
            mock_launch.return_value = {"extract_path": "/tmp/v2", "message": "ok"}

            l_v2 = client.post(f"/file/launch/{v2_id}", json={"user_id": self.user_id})
            self.assertEqual(l_v2.status_code, 200)
            self.assertEqual(
                self.coll.recorded_projections[-1],
                ("find_one", {"generated_code": 1, "file_name": 1, "active_iteration": 1}),
            )
            self.assertEqual(mock_launch.call_args.kwargs["version_suffix"], "v2")

            l_v0 = client.post(f"/file/launch/{self.opl_id}", json={"user_id": self.user_id})
            self.assertEqual(l_v0.status_code, 200)
            self.assertIsNone(mock_launch.call_args.kwargs["version_suffix"])


class TestProjectLauncher(unittest.TestCase):
    """Area 8: cross-platform CI-safe tests for services/project_launcher.py."""

    def _run_with_env(
        self,
        tmp_dir: Path,
        side_effects: list[subprocess.CompletedProcess[str]],
        *,
        filename: str = "demo_app.zip",
        version_suffix: str | None = None,
    ) -> tuple[dict[str, str] | Exception, list[list[str]], list[Path]]:
        fake_script = tmp_dir / "open-in-vscode.ps1"
        fake_script.write_text("# mock script\n", encoding="utf-8")
        extract_root = tmp_dir / "projects"

        commands: list[list[str]] = []
        temp_zips: list[Path] = []
        effects = iter(side_effects)

        def fake_subprocess_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            commands.append(cmd)
            zip_idx = cmd.index("-ZipPath") + 1
            temp_zips.append(Path(cmd[zip_idx]))
            return next(effects)

        with (
            mock.patch.object(project_launcher.sys, "platform", "win32"),
            mock.patch.object(project_launcher, "LAUNCH_SCRIPT", fake_script),
            mock.patch.object(project_launcher, "_default_extract_root", return_value=extract_root),
            mock.patch.object(project_launcher.subprocess, "run", side_effect=fake_subprocess_run),
        ):
            try:
                res = project_launcher.launch_project_in_vscode(
                    _make_zip("launcher"),
                    filename,
                    version_suffix=version_suffix,
                )
                return res, commands, temp_zips
            except Exception as exc:
                return exc, commands, temp_zips

    def test_versioned_folder_and_sanitized_suffixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="Opened", stderr="")

            cases = [
                ("v2", "demo_app_v2"),
                ("_v3:beta", "demo_app_v3_beta"),
                ("..", "demo_app"),
                ("", "demo_app"),
                (None, "demo_app"),
            ]
            for suffix, expected_name in cases:
                with self.subTest(version_suffix=suffix):
                    res, cmds, zips = self._run_with_env(
                        tmp_path, [ok], version_suffix=suffix
                    )
                    self.assertIsInstance(res, dict)
                    assert isinstance(res, dict)
                    self.assertEqual(Path(res["extract_path"]).name, expected_name)
                    self.assertEqual(len(cmds), 1)
                    for zp in zips:
                        self.assertFalse(zp.exists(), f"Temp zip was not cleaned up: {zp}")

    def test_lock_error_retries_once_and_cleans_temp_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lock_err = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr="The process cannot access the file because it is being used by another process.",
            )
            ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="Recovered", stderr="")

            res, cmds, zips = self._run_with_env(
                tmp_path, [lock_err, ok], version_suffix="v2"
            )
            self.assertIsInstance(res, dict)
            assert isinstance(res, dict)
            self.assertEqual(len(cmds), 2)
            folder_name = Path(res["extract_path"]).name
            self.assertRegex(folder_name, r"^demo_app_v2_\d{6}$")
            for zp in zips:
                self.assertFalse(zp.exists())

    def test_lock_error_retry_failure_raises_runtime_error_and_cleans_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lock_err_1 = subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="Access to the path is denied"
            )
            lock_err_2 = subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="Still locked on retry"
            )

            res, cmds, zips = self._run_with_env(
                tmp_path, [lock_err_1, lock_err_2], version_suffix="v2"
            )
            self.assertIsInstance(res, RuntimeError)
            self.assertIn("Still locked on retry", str(res))
            self.assertEqual(len(cmds), 2)
            for zp in zips:
                self.assertFalse(zp.exists())

    def test_non_lock_error_does_not_retry_and_cleans_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            non_lock = subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="Unexpected zip syntax failure"
            )

            res, cmds, zips = self._run_with_env(tmp_path, [non_lock], version_suffix="v2")
            self.assertIsInstance(res, RuntimeError)
            self.assertIn("Unexpected zip syntax failure", str(res))
            self.assertEqual(len(cmds), 1)
            for zp in zips:
                self.assertFalse(zp.exists())

    def test_linux_platform_raises_runtime_error(self) -> None:
        with mock.patch.object(project_launcher.sys, "platform", "linux"):
            with self.assertRaises(RuntimeError):
                project_launcher.launch_project_in_vscode(_make_zip("linux"), "demo.zip")


class TestAppRegistration(unittest.TestCase):
    """Area 9: verify refinementAPI import/registration in app.py and blueprint routes."""

    def test_app_py_imports_and_registers_refinement_blueprint(self) -> None:
        app_py = APPSERVER_ROOT / "app.py"
        tree = ast.parse(app_py.read_text(encoding="utf-8"), filename=str(app_py))

        imported = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "api.refinement_api"
            and any(alias.name == "refinementAPI" for alias in node.names)
            for node in ast.walk(tree)
        )
        self.assertTrue(imported, "app.py must import refinementAPI from api.refinement_api")

        registered = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "app"
            and node.func.attr == "register_blueprint"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "refinementAPI"
            for node in ast.walk(tree)
        )
        self.assertTrue(registered, "app.py must call app.register_blueprint(refinementAPI)")

    def test_refinement_blueprint_prefix_and_routes(self) -> None:
        self.assertEqual(refinementAPI.url_prefix, "/refine")
        app = Flask(__name__)
        app.register_blueprint(refinementAPI)

        registered_rules = {
            (rule.rule, method)
            for rule in app.url_map.iter_rules()
            if rule.endpoint.startswith("refinementAPI.")
            for method in (rule.methods or set()) - {"HEAD", "OPTIONS"}
        }
        expected_rules = {
            ("/refine/<opl_id>/history", "GET"),
            ("/refine/<opl_id>/screenshot/<int:iteration>", "GET"),
            ("/refine/<opl_id>/chat", "POST"),
            ("/refine/<opl_id>/revert", "POST"),
            ("/refine/<opl_id>/reset", "POST"),
            ("/refine/<opl_id>/download-original", "GET"),
        }
        self.assertEqual(registered_rules, expected_rules)


if __name__ == "__main__":
    unittest.main()

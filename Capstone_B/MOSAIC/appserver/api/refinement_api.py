"""
    Refinement API for the app server.

    Includes:
        - refinementAPI : Blueprint for iterative refinement endpoints under /refine
        - get_history : Fetch refinement history and metadata without binary blobs
        - get_screenshot : Serve stored PNG screenshot bytes for a refinement iteration
        - chat_refine : Stream a refinement turn over SSE and park the resulting zip
        - revert_refinement : Undo the last refinement iteration and cache the restored zip
        - reset_refinement : Reset the project back to the original generated version
        - download_original : Download the original unrefined project zip
"""

from __future__ import annotations

import json
import threading
from io import BytesIO
from typing import Any

from bson import ObjectId
from flask import Blueprint, Response, current_app, jsonify, request, send_file, stream_with_context

from agent.memory import DBconnection
from agent.refinement import RefinementService
from config import CONFIG
from messages import error_message, start_message, success_message
from services.zip_cache import ZIP_CACHE

refinementAPI = Blueprint("refinementAPI", __name__, url_prefix="/refine")

MAX_MESSAGE_LENGTH = 10000

_ACTIVE_REFINEMENTS_LOCK = threading.Lock()
_ACTIVE_REFINEMENTS: set[str] = set()

_ERROR_STATUS_MAP: dict[str, int] = {
    "not_configured": 503,
    "invalid_id": 400,
    "invalid_user_id": 400,
    "invalid_iteration": 400,
    "invalid_zip": 400,
    "invalid_history_entry": 400,
    "cannot_revert": 400,
    "cannot_reset": 400,
    "not_found": 404,
    "no_generated_code": 404,
}


class _AppOplDBConnection(DBconnection):
    """DBconnection adapter backed directly by Flask's ``opl_collection`` extension."""

    def __init__(self, opl_collection: Any) -> None:
        super().__init__(db=None)
        self._opl_col = opl_collection

    def _opl_collection(self) -> Any:
        return self._opl_col


def _get_db() -> DBconnection:
    """Create a request-scoped DBconnection wrapping the configured OPL collection."""
    return _AppOplDBConnection(current_app.extensions.get("opl_collection"))


def _get_refinement_service(db: DBconnection) -> RefinementService:
    """Build a RefinementService, allowing tests to inject a factory via app extensions."""
    factory = current_app.extensions.get("refinement_service_factory")
    if callable(factory):
        return factory(db)
    return RefinementService(db)


def _try_acquire_refinement(opl_id: str) -> bool:
    """Atomically reserve an active refinement slot for ``opl_id`` (case-insensitive)."""
    key = opl_id.lower()
    with _ACTIVE_REFINEMENTS_LOCK:
        if key in _ACTIVE_REFINEMENTS:
            return False
        _ACTIVE_REFINEMENTS.add(key)
        return True


def _release_refinement(opl_id: str) -> None:
    """Idempotently release the active refinement slot for ``opl_id``."""
    key = opl_id.lower()
    with _ACTIVE_REFINEMENTS_LOCK:
        _ACTIVE_REFINEMENTS.discard(key)


def _allowed_models() -> list[str]:
    """Return deduplicated ordered list of configured Gemini model IDs."""
    gemini_cfg = CONFIG["gemini"]
    candidates: list[Any] = list(gemini_cfg.get("all_models") or [])
    candidates.append(gemini_cfg.get("model"))
    candidates.append(gemini_cfg.get("vision_model"))
    allowed: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            allowed.append(cleaned)
    return allowed


def _error_response(res: dict[str, Any]) -> tuple[Response, int]:
    """Translate a DBconnection error dict into a JSON Flask error response."""
    status = _ERROR_STATUS_MAP.get(res.get("code"), 500)
    message = res.get("message", "Request failed")
    return jsonify({"success": False, "message": message}), status


def _basename_only(file_name: str) -> str:
    """Strip any POSIX/Windows directory prefixes while preserving UTF-8/Hebrew names."""
    raw = (file_name or "").strip().replace("\\", "/")
    base = raw.rsplit("/", 1)[-1].strip()
    return "" if base in ("", ".", "..") else base


def _normalize_zip_filename(file_name: str) -> str:
    """Ensure a download filename ends with ``.zip`` while preserving UTF-8/Hebrew names."""
    name = _basename_only(file_name)
    if not name:
        return "generated_project.zip"
    if name.lower().endswith(".zip"):
        stem = name[:-4]
        return name if stem and stem not in (".", "..") else "generated_project.zip"
    if "." in name:
        stem = name.rsplit(".", 1)[0]
        if stem:
            return f"{stem}.zip"
    return f"{name}.zip"


def _normalize_original_zip_filename(file_name: str) -> str:
    """Return ``<stem>_original.zip``, handling empty, ``.zip``, ``.opl``, and dotfiles."""
    name = _basename_only(file_name)
    if not name:
        return "generated_project_original.zip"
    if name.lower().endswith(".zip"):
        stem = name[:-4]
        if not stem or stem in (".", ".."):
            return "generated_project_original.zip"
    elif "." in name:
        candidate = name.rsplit(".", 1)[0]
        stem = candidate if candidate else name
    else:
        stem = name
    return f"{stem}_original.zip"


@refinementAPI.get("/<opl_id>/history")
def get_history(opl_id: str):
    """Fetch refinement metadata and history for a project without binary blobs."""
    start_message("refinementAPI", f"Get refinement history for {opl_id}")

    user_id = (request.args.get("user_id") or "").strip()
    res = _get_db().get_refinement_history(opl_id, user_id)
    if res.get("status") != "success":
        error_message("refinementAPI", f"Failed to fetch history for {opl_id}: {res.get('message')}")
        return _error_response(res)

    data = dict(res["data"])
    data["available_models"] = _allowed_models()
    data["default_model"] = CONFIG["gemini"]["model"]
    data["default_vision_model"] = CONFIG["gemini"]["vision_model"]

    success_message("refinementAPI", f"Refinement history retrieved for {opl_id}")
    return jsonify({"success": True, "data": data}), 200


@refinementAPI.get("/<opl_id>/screenshot/<int:iteration>")
def get_screenshot(opl_id: str, iteration: int):
    """Serve the stored PNG screenshot for a refinement iteration."""
    start_message("refinementAPI", f"Get screenshot for {opl_id} iteration {iteration}")

    user_id = (request.args.get("user_id") or "").strip()
    res = _get_db().get_refinement_screenshot(opl_id, user_id, iteration)
    if res.get("status") != "success":
        error_message(
            "refinementAPI",
            f"Failed to fetch screenshot for {opl_id} iter {iteration}: {res.get('message')}",
        )
        return _error_response(res)

    success_message("refinementAPI", f"Serving screenshot for {opl_id} iteration {iteration}")
    response = send_file(
        BytesIO(res["data"]["png_bytes"]),
        mimetype="image/png",
        as_attachment=False,
    )
    response.headers["Cache-Control"] = "private, max-age=300"
    return response


@refinementAPI.post("/<opl_id>/chat")
def chat_refine(opl_id: str):
    """Stream one iterative refinement turn over SSE."""
    start_message("refinementAPI", f"Start refinement chat for {opl_id}")

    if current_app.extensions.get("opl_collection") is None:
        error_message("refinementAPI", "Database not configured")
        return jsonify({"success": False, "message": "Database not configured"}), 503

    raw_body = request.get_json(silent=True)
    body = raw_body if isinstance(raw_body, dict) else {}

    if not ObjectId.is_valid(opl_id):
        error_message("refinementAPI", f"Invalid opl_id: {opl_id}")
        return jsonify({"success": False, "message": f"Invalid opl_id: {opl_id}"}), 400

    raw_user_id = body.get("user_id")
    if not isinstance(raw_user_id, str) or not raw_user_id.strip():
        error_message("refinementAPI", "Refinement chat missing user_id")
        return jsonify({"success": False, "message": "user_id is required"}), 400
    user_id = raw_user_id.strip()

    raw_message = body.get("message")
    if not isinstance(raw_message, str) or not raw_message.strip():
        error_message("refinementAPI", "Refinement chat missing message")
        return jsonify({"success": False, "message": "message is required"}), 400
    message = raw_message.strip()
    if len(message) > MAX_MESSAGE_LENGTH:
        error_message("refinementAPI", f"Refinement message exceeds {MAX_MESSAGE_LENGTH} chars")
        return (
            jsonify(
                {
                    "success": False,
                    "message": f"message must be at most {MAX_MESSAGE_LENGTH} characters",
                }
            ),
            400,
        )

    raw_browser_check = body.get("run_browser_check")
    if raw_browser_check is None:
        run_browser_check = True
    elif not isinstance(raw_browser_check, bool):
        error_message("refinementAPI", "Refinement chat invalid run_browser_check")
        return (
            jsonify({"success": False, "message": "run_browser_check must be a boolean"}),
            400,
        )
    else:
        run_browser_check = raw_browser_check

    allowed_models = _allowed_models()

    def _parse_optional_model(field_name: str) -> tuple[str | None, str | None]:
        raw_val = body.get(field_name)
        if raw_val is None:
            return None, None
        if not isinstance(raw_val, str):
            return None, f"{field_name} must be a string"
        cleaned = raw_val.strip()
        if not cleaned:
            return None, None
        if cleaned not in allowed_models:
            return None, f"Invalid {field_name}"
        return cleaned, None

    selected_model, model_err = _parse_optional_model("model")
    if model_err is not None:
        error_message("refinementAPI", f"Refinement chat invalid model: {model_err}")
        return jsonify({"success": False, "message": model_err}), 400

    selected_vision_model, vision_model_err = _parse_optional_model("vision_model")
    if vision_model_err is not None:
        error_message("refinementAPI", f"Refinement chat invalid vision_model: {vision_model_err}")
        return jsonify({"success": False, "message": vision_model_err}), 400

    db = _get_db()
    doc_res = db.get_opl_doc_for_refinement(opl_id, user_id)
    if doc_res.get("status") != "success":
        error_message("refinementAPI", f"Pre-flight lookup failed for {opl_id}: {doc_res.get('message')}")
        return _error_response(doc_res)

    doc_data = doc_res.get("data") or {}
    if not doc_data.get("generated_code"):
        error_message("refinementAPI", f"No generated code found for {opl_id}")
        return (
            jsonify({"success": False, "message": "No generated code found for this project."}),
            404,
        )

    if not _try_acquire_refinement(opl_id):
        error_message("refinementAPI", f"Refinement already in progress for {opl_id}")
        return (
            jsonify(
                {
                    "success": False,
                    "message": "A refinement is already in progress for this project.",
                }
            ),
            409,
        )

    next_iteration = int((doc_data.get("refinement_iterations") or 0)) + 1

    def on_zip_saved(zip_bytes: bytes, zip_name: str) -> str:
        return ZIP_CACHE.store_zip(
            zip_bytes,
            zip_name,
            user_id,
            version_suffix=f"v{next_iteration}",
        )

    try:
        service = _get_refinement_service(db)
    except Exception as exc:
        _release_refinement(opl_id)
        error_message("refinementAPI", f"Failed to initialize refinement service: {exc}")
        return jsonify({"success": False, "message": str(exc)}), 500

    def event_stream():
        try:
            for payload in service.refine_stream(
                opl_id,
                user_id,
                message,
                on_zip_saved=on_zip_saved,
                run_browser_check=run_browser_check,
                model=selected_model,
                vision_model=selected_vision_model,
            ):
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        except Exception as exc:
            error_message("refinementAPI", f"Refinement stream failed: {exc}")
            yield f"data: {json.dumps({'type': 'error', 'message': str(exc)}, ensure_ascii=False)}\n\n"
        finally:
            _release_refinement(opl_id)

    response = Response(
        stream_with_context(event_stream()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "close",
        },
    )
    response.call_on_close(lambda: _release_refinement(opl_id))
    return response


@refinementAPI.post("/<opl_id>/revert")
def revert_refinement(opl_id: str):
    """Revert the last refinement iteration and cache the restored project zip."""
    start_message("refinementAPI", f"Revert last refinement for {opl_id}")

    if current_app.extensions.get("opl_collection") is None:
        return jsonify({"success": False, "message": "Database not configured"}), 503

    raw_body = request.get_json(silent=True)
    body = raw_body if isinstance(raw_body, dict) else {}
    raw_user_id = body.get("user_id")
    user_id = raw_user_id.strip() if isinstance(raw_user_id, str) else ""

    if not ObjectId.is_valid(opl_id):
        return jsonify({"success": False, "message": f"Invalid opl_id: {opl_id}"}), 400
    if not user_id:
        return jsonify({"success": False, "message": "user_id is required"}), 400

    if not _try_acquire_refinement(opl_id):
        error_message("refinementAPI", f"Refinement already in progress for {opl_id}")
        return (
            jsonify(
                {
                    "success": False,
                    "message": "A refinement is already in progress for this project.",
                }
            ),
            409,
        )

    try:
        res = _get_db().revert_last_refinement(opl_id, user_id)
    finally:
        _release_refinement(opl_id)
    if res.get("status") != "success":
        error_message("refinementAPI", f"Revert failed for {opl_id}: {res.get('message')}")
        return _error_response(res)

    data = res["data"]
    active_iter = int(data.get("active_iteration") or 0)
    filename = _normalize_zip_filename(data.get("file_name") or "")
    version_suffix = f"v{active_iter}" if active_iter > 0 else None
    download_id = ZIP_CACHE.store_zip(
        data["new_zip_bytes"],
        filename,
        user_id,
        version_suffix=version_suffix,
    )

    success_message("refinementAPI", f"Reverted {opl_id} to iteration {active_iter}")
    return (
        jsonify(
            {
                "success": True,
                "data": {
                    "active_iteration": active_iter,
                    "refinement_iterations": data["refinement_iterations"],
                    "revert_count": data["revert_count"],
                    "can_revert": data["can_revert"],
                    "has_original": data["has_original"],
                    "download_id": download_id,
                    "filename": filename,
                    "evaluation": data["evaluation"],
                    "history": data["history"],
                    "message": data["message"],
                },
            }
        ),
        200,
    )


@refinementAPI.post("/<opl_id>/reset")
def reset_refinement(opl_id: str):
    """Reset the project back to iteration 0 (original generated code)."""
    start_message("refinementAPI", f"Reset refinement to original for {opl_id}")

    if current_app.extensions.get("opl_collection") is None:
        return jsonify({"success": False, "message": "Database not configured"}), 503

    raw_body = request.get_json(silent=True)
    body = raw_body if isinstance(raw_body, dict) else {}
    raw_user_id = body.get("user_id")
    user_id = raw_user_id.strip() if isinstance(raw_user_id, str) else ""

    if not ObjectId.is_valid(opl_id):
        return jsonify({"success": False, "message": f"Invalid opl_id: {opl_id}"}), 400
    if not user_id:
        return jsonify({"success": False, "message": "user_id is required"}), 400

    if not _try_acquire_refinement(opl_id):
        error_message("refinementAPI", f"Refinement already in progress for {opl_id}")
        return (
            jsonify(
                {
                    "success": False,
                    "message": "A refinement is already in progress for this project.",
                }
            ),
            409,
        )

    try:
        res = _get_db().reset_to_original_code(opl_id, user_id)
    finally:
        _release_refinement(opl_id)
    if res.get("status") != "success":
        error_message("refinementAPI", f"Reset failed for {opl_id}: {res.get('message')}")
        return _error_response(res)

    data = res["data"]
    filename = _normalize_zip_filename(data.get("file_name") or "")
    download_id = ZIP_CACHE.store_zip(
        data["new_zip_bytes"],
        filename,
        user_id,
        version_suffix=None,
    )

    success_message("refinementAPI", f"Reset {opl_id} to original version")
    return (
        jsonify(
            {
                "success": True,
                "data": {
                    "active_iteration": 0,
                    "refinement_iterations": data["refinement_iterations"],
                    "revert_count": data["revert_count"],
                    "can_revert": False,
                    "has_original": data["has_original"],
                    "download_id": download_id,
                    "filename": filename,
                    "evaluation": data["evaluation"],
                    "history": data["history"],
                    "message": data["message"],
                },
            }
        ),
        200,
    )


@refinementAPI.get("/<opl_id>/download-original")
def download_original(opl_id: str):
    """Download the original unrefined generated project zip."""
    start_message("refinementAPI", f"Download original zip for {opl_id}")

    user_id = (request.args.get("user_id") or "").strip()
    res = _get_db().get_original_code_zip(opl_id, user_id)
    if res.get("status") != "success":
        error_message("refinementAPI", f"Download original failed for {opl_id}: {res.get('message')}")
        return _error_response(res)

    data = res["data"]
    download_name = _normalize_original_zip_filename(data.get("file_name") or "")
    success_message("refinementAPI", f"Serving original zip for {opl_id}")
    return send_file(
        BytesIO(data["zip_bytes"]),
        mimetype="application/zip",
        as_attachment=True,
        download_name=download_name,
    )

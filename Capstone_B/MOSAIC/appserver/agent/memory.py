"""
    MongoDB data access for agent tools (domain persistence).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from bson import ObjectId
from pymongo import MongoClient
from pymongo.database import Database

from config import CONFIG


_EVALUATION_KEYS = (
    "overall_score",
    "graph_coverage_score",
    "syntax_score",
    "exec_score",
)


def _iso_utc_now() -> str:
    """Return the current UTC timestamp formatted as ISO-8601 (Z suffix)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_evaluation(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract evaluation score fields from an OPL document mapping."""
    return {
        "overall_score": doc.get("overall_score"),
        "graph_coverage_score": doc.get("graph_coverage_score"),
        "syntax_score": doc.get("syntax_score"),
        "exec_score": doc.get("exec_score"),
    }


def _zero_diff_summary() -> dict[str, int]:
    """Return a zeroed diff summary for revert/reset history entries."""
    return {
        "files_modified": 0,
        "files_added": 0,
        "files_deleted": 0,
        "lines_added": 0,
        "lines_removed": 0,
    }


def _build_snapshot_entry(
    iteration: int,
    zip_bytes: bytes,
    created_at: datetime,
    evaluation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a snapshot entry preserving zip bytes, timestamp, and optional evaluation."""
    return {
        "iteration": int(iteration),
        "zip_bytes": bytes(zip_bytes),
        "created_at": created_at,
        "evaluation": dict(evaluation) if isinstance(evaluation, dict) else None,
    }

class DBconnection:
    """MongoDB repository used by Code Generator, Evaluator, and Optimizer tools."""

    def __init__(self, db: Database | None = None):
        self._db = db

    def _opl_collection(self):
        """
            Get the OPL collection
        """
        if self._db is None:
            return None

        coll_name = CONFIG["database"]["opl_collection"]
        if not coll_name:
            return None

        return self._db.get_collection(coll_name)

    def _opl_logic_map_collection(self):
        """
        Get the OPL logic map collection
        """

        if self._db is None:
            return None

        coll_name = CONFIG["database"]["opl_logic_map_collection"]
        if not coll_name:
            return None

        return self._db.get_collection(coll_name)

    @classmethod
    def from_config(cls) -> "DBconnection":
        uri = CONFIG["database"]["uri"]
        db_name = CONFIG["database"]["name"]
        if not uri or not db_name:
            return cls(db=None)
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        return cls(db=client[db_name])

    def _not_ready(self) -> dict[str, Any]:
        return {"status": "error", "message": "MongoDB is not configured"}

    def get_opl(self, opl_id: str) -> str:
        """
        Get an OPL from MongoDB

        Parameters:
            - opl_id: The ID of the OPL

        Returns:
            - str : The OPL
        """

        opl_col = self._opl_collection()
        if opl_col is None:
            return {"status": "error", "message": "OPL collection not configured"}

        row = opl_col.find_one({"_id": ObjectId(opl_id)})
        if not row:
            return {"status": "error", "message": f"OPL not found: {opl_id}"}

        opl = row.get("opl_data")
        if isinstance(opl, str):
            opl = opl.strip()
        if not opl:
            return {"status": "error", "message": f"OPL document has no opl_data: {opl_id}"}

        return {"status": "success", "data": opl}

    def get_user_opl_array(self, user_id: str) -> list[str]:
        """
        Get all user OPLs from MongoDB

        Parameters:
            - user_id: The ID of the user

        Returns:
            - list[str] : User-provided OPL
        """
        
        opl_col = self._opl_collection()
        if opl_col is None:
            return {"status": "error", "message": "OPL collection not configured"}

        opl_arr = opl_col.find({"user_id": user_id})

        return {"status": "success", "data": opl_arr}

    def get_latest_opl_logic_map(self) -> dict[str, Any]:
        """
        Get the OPL logic map from the database

        Parameters:
            - None

        Returns:
            - dict[str, Any] : The OPL logic map
        """

        opl_logic_map_col = self._opl_logic_map_collection()

        if opl_logic_map_col is None:
            return {"status": "error", "message": "OPL logic map collection not configured"}

        # Get the latest OPL logic map from the database
        latest_opl_logic_map = opl_logic_map_col.find_one(sort=[("created_at", -1)])
        
        if not latest_opl_logic_map:
            return {"status": "error", "message": "No OPL logic map found"}

        # Combine the OPL logic map into a single dictionary
        combined_logic_map = {
            "objects": latest_opl_logic_map.get("objects"),
            "processes": latest_opl_logic_map.get("processes"),
            "relations": latest_opl_logic_map.get("relations"),
        }

        return {"status": "success", "data": {"opl_logic_map": combined_logic_map, "created_at": latest_opl_logic_map.get("created_at")}}
    
    def save_opl_logic_map(self, opl_logic_map: dict[str, Any]) -> dict[str, Any]:
        """
        Save an OPL logic map to the database

        Parameters:
            - opl_logic_map : The OPL logic map (objects, processes, relations)

        Returns:
            - dict[str, Any] : The result
        """
        from datetime import datetime, timezone

        opl_logic_map_col = self._opl_logic_map_collection()
        if opl_logic_map_col is None:
            return {"status": "error", "message": "OPL logic map collection not configured"}

        if not isinstance(opl_logic_map, dict) or not opl_logic_map:
            return {"status": "error", "message": "opl_logic_map must be a non-empty object"}

        document = {
            "objects": opl_logic_map.get("objects"),
            "processes": opl_logic_map.get("processes"),
            "relations": opl_logic_map.get("relations"),
            "created_at": datetime.now(),
        }

        opl_logic_map_col.insert_one(document)
        return {"status": "success", "message": "OPL logic map saved to database"}

    def save_code_zip(self, code_zip: bytes, opl_id: str) -> dict[str, Any]:
        """
        Save the code zip to the database

        Parameters:
            - code_zip : The code zip
            - opl_id : The OPL ID

        Returns:
            - dict[str, Any] : The result
        """

        opl_col = self._opl_collection()
        if opl_col is None:
            return {"status": "error", "message": "OPL collection not configured"}

        opl_col.update_one({"_id": ObjectId(opl_id)}, {"$set": {"generated_code": code_zip}})
        return {"status": "success", "message": "Zip saved to database"}

    def save_opl_evaluation_scores(self, opl_id: str, eval: dict[str, Any]) -> dict[str, Any]:
        """
            Save the evaluation scores to the database

            Parameters:
                - opl_id : The OPL ID
                - eval : The evaluation scores

            Returns:
                - dict[str, Any] : The result
        """

        opl_col = self._opl_collection()
        if opl_col is None:
            return {"status": "error", "message": "OPL collection not configured"}

        graph_coverage_score = eval["graph_coverage"]["score"]
        syntax_score = eval["syntax_and_executable"]["breakdown"]["syntax_score"]
        executable_score = eval["syntax_and_executable"]["breakdown"]["executable_score"]
        overall_score = eval["overall_score"]

        opl_col.update_one({
            "_id": ObjectId(opl_id)}, 
            {"$set": {
                "graph_coverage_score": graph_coverage_score, 
                "syntax_score": syntax_score, 
                "exec_score": executable_score, 
                "overall_score": overall_score
            }
        })
        
        return {"status": "success", "message": "Graph coverage score saved to database"}

    def _validate_opl_and_user(
        self, opl_id: str, user_id: str
    ) -> tuple[Any, dict[str, Any] | None]:
        """Validate OPL collection readiness, opl_id format, and user_id presence."""
        opl_col = self._opl_collection()
        if opl_col is None:
            return None, {
                "status": "error",
                "code": "not_configured",
                "message": "OPL collection not configured",
            }

        if not (isinstance(opl_id, str) and ObjectId.is_valid(opl_id)):
            return None, {
                "status": "error",
                "code": "invalid_id",
                "message": f"Invalid opl_id: {opl_id}",
            }

        if not (isinstance(user_id, str) and bool(user_id.strip())):
            return None, {
                "status": "error",
                "code": "invalid_user_id",
                "message": "user_id is required",
            }

        return opl_col, None

    def get_opl_doc_for_refinement(self, opl_id: str, user_id: str) -> dict[str, Any]:
        """Fetch an OPL document and refinement state scoped to the owning user."""
        opl_col, err = self._validate_opl_and_user(opl_id, user_id)
        if err is not None:
            return err

        doc = opl_col.find_one({"_id": ObjectId(opl_id), "user_id": user_id})
        if not doc:
            return {
                "status": "error",
                "code": "not_found",
                "message": f"Project not found: {opl_id}",
            }

        refinement_iterations = int(doc.get("refinement_iterations") or 0)
        active_iteration = int(doc.get("active_iteration") or 0)
        revert_count = int(doc.get("revert_count") or 0)
        raw_prev = doc.get("previous_iteration")
        previous_iteration = int(raw_prev) if raw_prev is not None else None
        original_code = doc.get("original_generated_code")
        has_original = bool(
            original_code is not None
            or doc.get("has_original")
            or refinement_iterations > 0
        )
        can_revert = bool(active_iteration > 0 and previous_iteration is not None)

        return {
            "status": "success",
            "data": {
                "opl_id": str(doc["_id"]),
                "file_name": doc.get("file_name") or "",
                "opl_data": doc.get("opl_data") or "",
                "generated_code": doc.get("generated_code"),
                "original_generated_code": original_code,
                "refinement_iterations": refinement_iterations,
                "active_iteration": active_iteration,
                "revert_count": revert_count,
                "previous_iteration": previous_iteration,
                "has_original": has_original,
                "can_revert": can_revert,
                "refinement_history": list(doc.get("refinement_history") or []),
                "evaluation": _extract_evaluation(doc),
            },
        }

    def get_refinement_history(self, opl_id: str, user_id: str) -> dict[str, Any]:
        """Fetch refinement metadata and history without loading binary zip/snapshot fields."""
        opl_col, err = self._validate_opl_and_user(opl_id, user_id)
        if err is not None:
            return err

        doc = opl_col.find_one(
            {"_id": ObjectId(opl_id), "user_id": user_id},
            {
                "generated_code": 0,
                "original_generated_code": 0,
                "refinement_snapshots": 0,
                "refinement_screenshots": 0,
            },
        )
        if not doc:
            return {
                "status": "error",
                "code": "not_found",
                "message": f"Project not found: {opl_id}",
            }

        refinement_iterations = int(doc.get("refinement_iterations") or 0)
        active_iteration = int(doc.get("active_iteration") or 0)
        revert_count = int(doc.get("revert_count") or 0)
        raw_prev = doc.get("previous_iteration")
        previous_iteration = int(raw_prev) if raw_prev is not None else None
        has_original = bool(doc.get("has_original") or refinement_iterations > 0)
        can_revert = bool(active_iteration > 0 and previous_iteration is not None)

        normalized_history: list[Any] = []
        for item in doc.get("refinement_history") or []:
            if isinstance(item, dict):
                item_copy = dict(item)
                if item_copy.get("event_type") == "refine":
                    item_copy["has_screenshot"] = bool(item_copy.get("has_screenshot", False))
                normalized_history.append(item_copy)
            else:
                normalized_history.append(item)

        return {
            "status": "success",
            "data": {
                "opl_id": str(doc["_id"]),
                "file_name": doc.get("file_name") or "",
                "refinement_iterations": refinement_iterations,
                "active_iteration": active_iteration,
                "revert_count": revert_count,
                "has_original": has_original,
                "can_revert": can_revert,
                "evaluation": _extract_evaluation(doc),
                "history": normalized_history,
            },
        }

    def get_refinement_screenshot(
        self,
        opl_id: str,
        user_id: str,
        iteration: int,
    ) -> dict[str, Any]:
        """Fetch stored PNG screenshot bytes for a single refinement iteration."""
        opl_col, err = self._validate_opl_and_user(opl_id, user_id)
        if err is not None:
            return err

        if not isinstance(iteration, int) or isinstance(iteration, bool) or iteration < 1:
            return {
                "status": "error",
                "code": "invalid_iteration",
                "message": "iteration must be a positive integer",
            }

        doc = opl_col.find_one(
            {"_id": ObjectId(opl_id), "user_id": user_id},
            {"refinement_screenshots": 1},
        )
        if not doc:
            return {
                "status": "error",
                "code": "not_found",
                "message": f"Project not found: {opl_id}",
            }

        for item in doc.get("refinement_screenshots") or []:
            if not isinstance(item, dict):
                continue
            item_iter = item.get("iteration")
            if isinstance(item_iter, bool) or item_iter != iteration:
                continue
            png_bytes = item.get("png_bytes")
            if isinstance(png_bytes, (bytes, bytearray, memoryview)) and len(png_bytes) > 0:
                return {
                    "status": "success",
                    "data": {
                        "iteration": iteration,
                        "png_bytes": bytes(png_bytes),
                    },
                }

        return {
            "status": "error",
            "code": "not_found",
            "message": f"Screenshot not found for iteration {iteration}",
        }

    def save_refinement_iteration(
        self,
        opl_id: str,
        user_id: str,
        new_zip_bytes: bytes,
        history_entry: dict[str, Any],
        evaluation: dict[str, Any] | None = None,
        screenshot_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        """Persist a new refinement iteration while retaining snapshot 0 and the previous active snapshot."""
        opl_col, err = self._validate_opl_and_user(opl_id, user_id)
        if err is not None:
            return err

        if not (isinstance(new_zip_bytes, (bytes, bytearray)) and len(new_zip_bytes) > 0):
            return {
                "status": "error",
                "code": "invalid_zip",
                "message": "new_zip_bytes must be non-empty bytes",
            }

        if not isinstance(history_entry, dict):
            return {
                "status": "error",
                "code": "invalid_history_entry",
                "message": "history_entry must be a dict",
            }

        doc = opl_col.find_one({"_id": ObjectId(opl_id), "user_id": user_id})
        if not doc:
            return {
                "status": "error",
                "code": "not_found",
                "message": f"Project not found: {opl_id}",
            }

        current_zip = doc.get("generated_code")
        if not current_zip:
            return {
                "status": "error",
                "code": "no_generated_code",
                "message": "Project has no generated_code to refine",
            }

        current_active = int(doc.get("active_iteration") or 0)
        current_iterations = int(doc.get("refinement_iterations") or 0)
        revert_count = int(doc.get("revert_count") or 0)
        current_eval = _extract_evaluation(doc)
        existing_snapshots = list(doc.get("refinement_snapshots") or [])
        now = datetime.now(timezone.utc)
        existing_original = doc.get("original_generated_code")

        if existing_original is None:
            original_zip = bytes(current_zip)
            snap_0 = _build_snapshot_entry(0, original_zip, now, current_eval)
            should_set_original = True
        else:
            original_zip = None
            should_set_original = False
            found_snap_0 = next(
                (s for s in existing_snapshots if isinstance(s, dict) and s.get("iteration") == 0),
                None,
            )
            if found_snap_0 is not None:
                snap_0 = dict(found_snap_0)
            else:
                snap_0 = _build_snapshot_entry(
                    0,
                    bytes(existing_original),
                    now,
                    current_eval if current_active == 0 else None,
                )

        if current_active == 0:
            snapshots_to_store = [snap_0]
            previous_iteration = 0
        else:
            prev_snap = _build_snapshot_entry(
                current_active, bytes(current_zip), now, current_eval
            )
            snapshots_to_store = [snap_0, prev_snap]
            previous_iteration = current_active

        has_screenshot = bool(
            isinstance(screenshot_bytes, (bytes, bytearray, memoryview))
            and len(screenshot_bytes) > 0
        )
        next_iteration = current_iterations + 1
        entry = dict(history_entry)
        entry["iteration"] = next_iteration
        entry["event_type"] = "refine"
        entry["reverted"] = False
        entry["has_screenshot"] = has_screenshot
        entry.setdefault("timestamp", _iso_utc_now())

        set_fields: dict[str, Any] = {
            "generated_code": bytes(new_zip_bytes),
            "refinement_iterations": next_iteration,
            "active_iteration": next_iteration,
            "previous_iteration": previous_iteration,
            "has_original": True,
            "refinement_snapshots": snapshots_to_store,
        }
        if should_set_original:
            set_fields["original_generated_code"] = original_zip
        if isinstance(evaluation, dict):
            for key in _EVALUATION_KEYS:
                if key in evaluation:
                    set_fields[key] = evaluation[key]

        final_eval = _extract_evaluation({**doc, **set_fields})

        push_fields: dict[str, Any] = {"refinement_history": entry}
        if has_screenshot:
            push_fields["refinement_screenshots"] = {
                "iteration": next_iteration,
                "png_bytes": bytes(screenshot_bytes),  # type: ignore[arg-type]
                "created_at": now,
            }

        opl_col.update_one(
            {"_id": ObjectId(opl_id), "user_id": user_id},
            {"$set": set_fields, "$push": push_fields},
        )

        return {
            "status": "success",
            "data": {
                "iteration": next_iteration,
                "active_iteration": next_iteration,
                "refinement_iterations": next_iteration,
                "revert_count": revert_count,
                "can_revert": True,
                "has_original": True,
                "has_screenshot": has_screenshot,
                "evaluation": final_eval,
                "history_entry": entry,
            },
        }

    def revert_last_refinement(self, opl_id: str, user_id: str) -> dict[str, Any]:
        """Revert one step back to previous_iteration and consume the undo slot."""
        opl_col, err = self._validate_opl_and_user(opl_id, user_id)
        if err is not None:
            return err

        doc = opl_col.find_one({"_id": ObjectId(opl_id), "user_id": user_id})
        if not doc:
            return {
                "status": "error",
                "code": "not_found",
                "message": f"Project not found: {opl_id}",
            }

        active_iteration = int(doc.get("active_iteration") or 0)
        previous_iteration = doc.get("previous_iteration")
        refinement_iterations = int(doc.get("refinement_iterations") or 0)
        revert_count = int(doc.get("revert_count") or 0)
        existing_snapshots = list(doc.get("refinement_snapshots") or [])
        original_code = doc.get("original_generated_code")

        if active_iteration <= 0 or previous_iteration is None:
            return {
                "status": "error",
                "code": "cannot_revert",
                "message": "No previous version available to revert to.",
            }

        target_iteration = int(previous_iteration)
        target_snap = next(
            (
                s
                for s in existing_snapshots
                if isinstance(s, dict) and s.get("iteration") == target_iteration
            ),
            None,
        )

        if target_snap is not None and target_snap.get("zip_bytes"):
            restored_zip_bytes = bytes(target_snap["zip_bytes"])
            target_eval = target_snap.get("evaluation")
        elif target_iteration == 0 and original_code is not None:
            restored_zip_bytes = bytes(original_code)
            target_eval = None
        else:
            return {
                "status": "error",
                "code": "cannot_revert",
                "message": f"Snapshot for iteration {target_iteration} is missing.",
            }

        snap_0 = next(
            (s for s in existing_snapshots if isinstance(s, dict) and s.get("iteration") == 0),
            None,
        )
        if snap_0 is not None:
            retained_snapshots = [dict(snap_0)]
        elif original_code is not None:
            retained_snapshots = [
                _build_snapshot_entry(
                    0,
                    bytes(original_code),
                    datetime.now(timezone.utc),
                    target_eval if target_iteration == 0 else None,
                )
            ]
        else:
            retained_snapshots = []

        updated_history = [dict(item) for item in (doc.get("refinement_history") or [])]
        for item in updated_history:
            if (
                item.get("event_type") == "refine"
                and item.get("iteration") == active_iteration
            ):
                item["reverted"] = True

        revert_msg = (
            f"Reverted iteration {active_iteration} back to iteration {target_iteration}."
        )
        revert_entry = {
            "iteration": target_iteration,
            "event_type": "revert",
            "timestamp": _iso_utc_now(),
            "user_message": "",
            "assistant_message": revert_msg,
            "changed_files": [],
            "diff_summary": _zero_diff_summary(),
            "verification": None,
            "duration_seconds": 0.0,
            "tool_calls_count": 0,
            "reverted": False,
        }
        updated_history.append(revert_entry)

        new_revert_count = revert_count + 1
        set_fields: dict[str, Any] = {
            "generated_code": restored_zip_bytes,
            "active_iteration": target_iteration,
            "previous_iteration": None,
            "revert_count": new_revert_count,
            "refinement_snapshots": retained_snapshots,
            "refinement_history": updated_history,
        }
        if isinstance(target_eval, dict):
            for key in _EVALUATION_KEYS:
                if key in target_eval:
                    set_fields[key] = target_eval[key]

        opl_col.update_one(
            {"_id": ObjectId(opl_id), "user_id": user_id},
            {"$set": set_fields},
        )
        restored_eval = _extract_evaluation({**doc, **set_fields})

        return {
            "status": "success",
            "data": {
                "new_zip_bytes": restored_zip_bytes,
                "file_name": doc.get("file_name") or "",
                "active_iteration": target_iteration,
                "refinement_iterations": refinement_iterations,
                "revert_count": new_revert_count,
                "can_revert": False,
                "has_original": True,
                "evaluation": restored_eval,
                "history": updated_history,
                "message": revert_msg,
            },
        }

    def reset_to_original_code(self, opl_id: str, user_id: str) -> dict[str, Any]:
        """Reset the project all the way back to iteration 0 (original generated code)."""
        opl_col, err = self._validate_opl_and_user(opl_id, user_id)
        if err is not None:
            return err

        doc = opl_col.find_one({"_id": ObjectId(opl_id), "user_id": user_id})
        if not doc:
            return {
                "status": "error",
                "code": "not_found",
                "message": f"Project not found: {opl_id}",
            }

        active_iteration = int(doc.get("active_iteration") or 0)
        refinement_iterations = int(doc.get("refinement_iterations") or 0)
        revert_count = int(doc.get("revert_count") or 0)
        existing_snapshots = list(doc.get("refinement_snapshots") or [])
        original_code = doc.get("original_generated_code")

        if original_code is None or active_iteration <= 0:
            return {
                "status": "error",
                "code": "cannot_reset",
                "message": "Project is already at the original generated version.",
            }

        snap_0 = next(
            (s for s in existing_snapshots if isinstance(s, dict) and s.get("iteration") == 0),
            None,
        )
        original_zip = bytes(original_code)
        target_eval = snap_0.get("evaluation") if snap_0 else None
        retained_snapshots = [dict(snap_0)] if snap_0 else []

        updated_history = [dict(item) for item in (doc.get("refinement_history") or [])]
        for item in updated_history:
            if item.get("event_type") == "refine":
                item["reverted"] = True

        reset_msg = (
            f"Reset project from iteration {active_iteration} back to original generated code."
        )
        reset_entry = {
            "iteration": 0,
            "event_type": "reset",
            "timestamp": _iso_utc_now(),
            "user_message": "",
            "assistant_message": reset_msg,
            "changed_files": [],
            "diff_summary": _zero_diff_summary(),
            "verification": None,
            "duration_seconds": 0.0,
            "tool_calls_count": 0,
            "reverted": False,
        }
        updated_history.append(reset_entry)

        new_revert_count = revert_count + 1
        set_fields: dict[str, Any] = {
            "generated_code": original_zip,
            "active_iteration": 0,
            "previous_iteration": None,
            "revert_count": new_revert_count,
            "refinement_snapshots": retained_snapshots,
            "refinement_history": updated_history,
        }
        if isinstance(target_eval, dict):
            for key in _EVALUATION_KEYS:
                if key in target_eval:
                    set_fields[key] = target_eval[key]

        opl_col.update_one(
            {"_id": ObjectId(opl_id), "user_id": user_id},
            {"$set": set_fields},
        )
        restored_eval = _extract_evaluation({**doc, **set_fields})

        return {
            "status": "success",
            "data": {
                "new_zip_bytes": original_zip,
                "file_name": doc.get("file_name") or "",
                "active_iteration": 0,
                "refinement_iterations": refinement_iterations,
                "revert_count": new_revert_count,
                "can_revert": False,
                "has_original": True,
                "evaluation": restored_eval,
                "history": updated_history,
                "message": reset_msg,
            },
        }

    def get_original_code_zip(self, opl_id: str, user_id: str) -> dict[str, Any]:
        """Return the original generated zip bytes, falling back to generated_code if unrefined."""
        opl_col, err = self._validate_opl_and_user(opl_id, user_id)
        if err is not None:
            return err

        doc = opl_col.find_one(
            {"_id": ObjectId(opl_id), "user_id": user_id},
            {"file_name": 1, "original_generated_code": 1, "generated_code": 1},
        )
        if not doc:
            return {
                "status": "error",
                "code": "not_found",
                "message": f"Project not found: {opl_id}",
            }

        if doc.get("original_generated_code") is not None:
            return {
                "status": "success",
                "data": {
                    "zip_bytes": bytes(doc["original_generated_code"]),
                    "file_name": doc.get("file_name") or "",
                    "is_original": True,
                },
            }

        if doc.get("generated_code") is not None:
            return {
                "status": "success",
                "data": {
                    "zip_bytes": bytes(doc["generated_code"]),
                    "file_name": doc.get("file_name") or "",
                    "is_original": False,
                },
            }

        return {
            "status": "error",
            "code": "no_generated_code",
            "message": "No generated project zip available.",
        }
"""
    Extract a generated project zip and open it in VS Code with dev servers.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

APPSERVER_ROOT = Path(__file__).resolve().parent.parent
LAUNCH_SCRIPT = APPSERVER_ROOT / "scripts" / "open-in-vscode.ps1"

_LOCK_ERROR_INDICATORS = (
    "being used by another process",
    "access to the path",
    "cannot remove item",
    "cannot be accessed",
    "the process cannot access the file",
    "directory is not empty",
    "unauthorizedaccessexception",
    "permission denied",
)


def _is_lock_error(details: str) -> bool:
    """Return True if launcher error output indicates a Windows/PowerShell file lock."""
    lowered = (details or "").lower()
    return any(indicator in lowered for indicator in _LOCK_ERROR_INDICATORS)


def _run_launcher(zip_path: str, extract_path: Path) -> subprocess.CompletedProcess[str]:
    """Execute the PowerShell VS Code launcher script for a zip and target folder."""
    return subprocess.run(
        [
            "powershell.exe",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(LAUNCH_SCRIPT),
            "-ZipPath",
            zip_path,
            "-ExtractPath",
            str(extract_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _sanitize_dir_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")
    return cleaned or "generated_project"


def _default_extract_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "CodeGenAI" / "projects"
    return Path.home() / "CodeGenAI" / "projects"


def launch_project_in_vscode(
    zip_bytes: bytes,
    filename: str,
    version_suffix: str | None = None,
) -> dict[str, str]:
    """
    Save zip bytes, extract to a workspace folder, and run the VS Code launcher script.

    Returns:
        dict with extract_path and message on success.

    Raises:
        RuntimeError: When launch is unsupported or the script fails.
    """
    if sys.platform != "win32":
        raise RuntimeError("Open in VS Code is only supported on Windows")

    if not LAUNCH_SCRIPT.is_file():
        raise RuntimeError(f"Launcher script not found: {LAUNCH_SCRIPT}")

    project_name = _sanitize_dir_name(Path(filename).stem)
    base_project_name = project_name
    if version_suffix is not None:
        raw_suffix = version_suffix.strip()
        if raw_suffix and raw_suffix not in (".", ".."):
            clean_suffix = _sanitize_dir_name(raw_suffix).lstrip("_")
            if clean_suffix and clean_suffix not in (".", ".."):
                base_project_name = f"{project_name}_{clean_suffix}"

    extract_path = _default_extract_root() / base_project_name
    extract_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        tmp.write(zip_bytes)
        zip_path = tmp.name

    try:
        result = _run_launcher(zip_path, extract_path)
        if result.returncode != 0:
            details = (result.stderr or result.stdout or "Unknown launcher error").strip()
            if _is_lock_error(details):
                fallback_path = _default_extract_root() / (
                    f"{base_project_name}_{datetime.now().strftime('%H%M%S')}"
                )
                retry_result = _run_launcher(zip_path, fallback_path)
                if retry_result.returncode == 0:
                    extract_path = fallback_path
                    result = retry_result
                else:
                    retry_details = (
                        retry_result.stderr or retry_result.stdout or "Unknown launcher error"
                    ).strip()
                    raise RuntimeError(retry_details)
            else:
                raise RuntimeError(details)
    finally:
        try:
            os.unlink(zip_path)
        except OSError:
            pass

    message = (result.stdout or "Project opened in VS Code.").strip()
    return {
        "extract_path": str(extract_path),
        "message": message,
    }

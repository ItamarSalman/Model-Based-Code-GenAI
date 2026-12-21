"""Safe temporary workspace for refining zipped MOSAIC applications."""

from __future__ import annotations

import difflib
import io
import os
import re
import shutil
import stat
import tempfile
import zipfile
import zlib
from pathlib import Path

PROTECTED_FILES: frozenset[str] = frozenset(
    {
        "backend/app.py",
        "backend/requirements.txt",
        "frontend/package.json",
        "frontend/index.html",
        "frontend/vite.config.js",
        "frontend/src/main.jsx",
        "frontend/src/App.jsx",
        "frontend/src/service.js",
    }
)

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        "dist",
        "dist-ssr",
        ".venv",
        "venv",
        "__pycache__",
        ".git",
        ".pytest_cache",
        ".refine_cache",
        ".vite",
    }
)

EXCLUDED_FILES: frozenset[str] = frozenset({".DS_Store", "Thumbs.db"})

EXCLUDED_EXTENSIONS: frozenset[str] = frozenset({".pyc", ".pyo"})

_PROTECTED_FILES_LOWER: frozenset[str] = frozenset(p.lower() for p in PROTECTED_FILES)
_EXCLUDED_DIRS_LOWER: frozenset[str] = frozenset(d.lower() for d in EXCLUDED_DIRS)
_EXCLUDED_FILES_LOWER: frozenset[str] = frozenset(f.lower() for f in EXCLUDED_FILES)


def _is_protected_file(norm_path: str) -> bool:
    """Return True if *norm_path* matches a protected core file (case-insensitive on Windows)."""
    return norm_path.lower() in _PROTECTED_FILES_LOWER if os.name == "nt" else norm_path in PROTECTED_FILES


def _is_excluded_dir(name: str) -> bool:
    """Return True if *name* matches an excluded directory (case-insensitive on Windows)."""
    return name.lower() in _EXCLUDED_DIRS_LOWER if os.name == "nt" else name in EXCLUDED_DIRS


def _is_excluded_file(name: str) -> bool:
    """Return True if *name* matches an excluded noise file (case-insensitive on Windows)."""
    return name.lower() in _EXCLUDED_FILES_LOWER if os.name == "nt" else name in EXCLUDED_FILES

MAX_ZIP_ENTRIES: int = 500
MAX_ZIP_UNCOMPRESSED_BYTES: int = 50 * 1024 * 1024  # 50 MB

_EXTRACT_CHUNK_SIZE: int = 65536


class WorkspaceError(Exception):
    """Raised when a workspace archive or file operation is invalid or unsafe."""


def _is_link_or_junction(path: Path) -> bool:
    """Return True if *path* is a symlink, Windows junction, or reparse point."""
    try:
        if os.path.islink(path):
            return True
        is_junction = getattr(os.path, "isjunction", None)
        if is_junction is not None and is_junction(path):
            return True
        if os.name == "nt":
            st = os.lstat(path)
            attrs = getattr(st, "st_file_attributes", 0)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            return bool(attrs & reparse_flag)
    except OSError:
        return False
    return False


def _unlink_reparse_point(path: Path) -> None:
    """Remove a symlink or Windows junction without deleting a real directory."""
    if not _is_link_or_junction(path):
        raise WorkspaceError(f"Refusing to unlink non-link path: {path}")

    if os.name == "nt":
        is_dir_link = False
        try:
            is_junction = getattr(os.path, "isjunction", None)
            if is_junction is not None and is_junction(path):
                is_dir_link = True
            else:
                st = os.lstat(path)
                attrs = getattr(st, "st_file_attributes", 0)
                dir_flag = getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10)
                is_dir_link = bool(attrs & dir_flag) or os.path.isdir(path)
        except OSError:
            is_dir_link = False

        if is_dir_link:
            os.rmdir(path)
        else:
            try:
                os.unlink(path)
            except PermissionError:
                os.rmdir(path)
    else:
        os.unlink(path)


def _is_strictly_inside(path: Path, root: Path, root_resolved: Path) -> bool:
    """Return True if *path* resides strictly inside *root* without following *path*."""
    abs_root = os.path.normcase(os.path.abspath(root))
    abs_path = os.path.normcase(os.path.abspath(path))
    if abs_path == abs_root:
        return False
    try:
        if os.path.commonpath([abs_root, abs_path]) != abs_root:
            return False
    except ValueError:
        return False
    try:
        parent_resolved = path.parent.resolve()
        return parent_resolved == root_resolved or parent_resolved.is_relative_to(root_resolved)
    except OSError:
        return False


def _validate_zip_entry(info: zipfile.ZipInfo) -> tuple[str, bool] | None:
    """Validate a single ZIP entry.

    Returns ``(normalized_rel_path, is_dir)`` for entries to extract, or
    ``None`` for ignored noise entries (``__MACOSX/...``, ``.DS_Store``, ``Thumbs.db``).
    Raises :class:`WorkspaceError` for any unsafe entry.
    """
    raw_name = info.filename
    if "\x00" in raw_name:
        raise WorkspaceError(f"ZIP entry contains null byte: {raw_name!r}")

    if stat.S_ISLNK(info.external_attr >> 16):
        raise WorkspaceError(f"ZIP archive contains disallowed symlink entry: {raw_name!r}")

    if raw_name.startswith("/") or raw_name.startswith("\\"):
        raise WorkspaceError(f"ZIP entry uses an absolute path: {raw_name!r}")

    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/"):
        raise WorkspaceError(f"ZIP entry uses an absolute path: {raw_name!r}")

    is_dir = info.is_dir() or normalized.endswith("/")
    stripped = normalized.rstrip("/")
    if not stripped:
        return None

    parts: list[str] = []
    for seg in stripped.split("/"):
        if not seg or seg == ".":
            continue
        if ":" in seg:
            raise WorkspaceError(f"ZIP entry contains disallowed drive or stream specifier: {raw_name!r}")
        if seg == "..":
            raise WorkspaceError(f"ZIP entry contains path traversal segment: {raw_name!r}")
        parts.append(seg)

    if not parts:
        return None

    # Ignore macOS/Windows metadata noise only after all safety checks pass.
    if parts[0] == "__MACOSX" or parts[-1] in EXCLUDED_FILES:
        return None

    return ("/".join(parts), is_dir)


def _should_unwrap_top_level(entries: list[tuple[zipfile.ZipInfo, str, bool]]) -> str | None:
    """Return the single wrapper directory name to strip, or ``None``."""
    if not entries:
        return None

    split_entries = [(rel.split("/"), is_dir) for _, rel, is_dir in entries]
    top = split_entries[0][0][0]
    has_app_dir = False

    for parts, is_dir in split_entries:
        if parts[0] != top:
            return None
        if len(parts) == 1 and not is_dir:
            return None
        if len(parts) >= 2 and parts[1] in ("frontend", "backend"):
            has_app_dir = True

    return top if has_app_dir else None


def _read_utf8_text(path: Path) -> str:
    """Read *path* as exact UTF-8 text, raising WorkspaceError for binary/non-UTF-8 files."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise WorkspaceError(f"Failed to read file {path.name}: {exc}") from exc

    if b"\x00" in raw:
        raise WorkspaceError(f"File appears to be binary: {path.name}")

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkspaceError(f"File is not valid UTF-8 text: {path.name}") from exc


def _try_read_utf8_text(path: Path) -> str | None:
    """Best-effort UTF-8 text read that returns ``None`` for binary or unreadable files."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


class RefinementWorkspace:
    """Isolated temporary workspace extracted from a generated MOSAIC ZIP archive."""

    def __init__(self, zip_bytes: bytes, *, temp_parent: Path | str | None = None) -> None:
        self._cleaned: bool = False
        self._external_links: set[Path] = set()
        self.root: Path | None = None
        self._root_resolved: Path | None = None
        self._initial_snapshot: dict[str, str] = {}

        if not isinstance(zip_bytes, (bytes, bytearray, memoryview)):
            raise WorkspaceError("zip_bytes must be a bytes-like object")

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
        except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError) as exc:
            raise WorkspaceError(f"Invalid ZIP archive: {exc}") from exc

        with zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise WorkspaceError(
                    f"ZIP archive has too many entries ({len(infos)} > {MAX_ZIP_ENTRIES})"
                )

            validated: list[tuple[zipfile.ZipInfo, str, bool]] = []
            total_declared_bytes = 0
            for info in infos:
                if info.file_size < 0:
                    raise WorkspaceError(f"ZIP entry has invalid file size: {info.filename!r}")
                total_declared_bytes += info.file_size
                if total_declared_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise WorkspaceError(
                        f"ZIP archive exceeds maximum uncompressed size ({MAX_ZIP_UNCOMPRESSED_BYTES} bytes)"
                    )
                result = _validate_zip_entry(info)
                if result is not None:
                    rel_path, is_dir = result
                    validated.append((info, rel_path, is_dir))

            wrapper_top = _should_unwrap_top_level(validated)
            prepared: list[tuple[zipfile.ZipInfo, str, bool]] = []
            if wrapper_top is not None:
                prefix = f"{wrapper_top}/"
                for info, rel_path, is_dir in validated:
                    if rel_path == wrapper_top and is_dir:
                        continue
                    if not rel_path.startswith(prefix):
                        continue
                    stripped_rel = rel_path[len(prefix) :]
                    if stripped_rel:
                        prepared.append((info, stripped_rel, is_dir))
            else:
                prepared = validated

            parent_dir = str(temp_parent) if temp_parent is not None else None
            try:
                created_dir = tempfile.mkdtemp(prefix="mosaic_refine_", dir=parent_dir)
                self.root = Path(created_dir)
                self._root_resolved = self.root.resolve()
                self._extract_entries(zf, prepared)
            except WorkspaceError:
                self.cleanup()
                raise
            except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, zlib.error, OSError) as exc:
                self.cleanup()
                raise WorkspaceError(f"Failed to extract ZIP archive: {exc}") from exc

        for rel_path in self.list_files():
            text = _try_read_utf8_text(self.root / rel_path)
            if text is not None:
                self._initial_snapshot[rel_path] = text

    def _extract_entries(
        self,
        zf: zipfile.ZipFile,
        entries: list[tuple[zipfile.ZipInfo, str, bool]],
    ) -> None:
        assert self.root is not None and self._root_resolved is not None
        actual_bytes = 0

        for info, rel_path, is_dir in entries:
            dest = self.root / rel_path
            self._assert_no_link_ancestors(dest)
            dest_resolved = dest.resolve()
            if not dest_resolved.is_relative_to(self._root_resolved):
                raise WorkspaceError(f"ZIP entry escapes workspace root: {rel_path!r}")

            if is_dir:
                dest.mkdir(parents=True, exist_ok=True)
                continue

            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(dest, "wb") as dst:
                while True:
                    chunk = src.read(_EXTRACT_CHUNK_SIZE)
                    if not chunk:
                        break
                    actual_bytes += len(chunk)
                    if actual_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                        raise WorkspaceError(
                            f"ZIP archive exceeds maximum uncompressed size ({MAX_ZIP_UNCOMPRESSED_BYTES} bytes)"
                        )
                    dst.write(chunk)

    def _assert_no_link_ancestors(self, candidate: Path) -> None:
        assert self.root is not None
        current = candidate
        while True:
            if current == self.root:
                break
            if _is_link_or_junction(current):
                raise WorkspaceError(f"Refusing to traverse symlink or junction: {current}")
            parent = current.parent
            if parent == current:
                break
            current = parent

    def __enter__(self) -> RefinementWorkspace:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.cleanup()

    def _resolve_path(self, rel_path: str, *, allow_excluded_dir: bool = False) -> tuple[str, Path]:
        if self.root is None or self._root_resolved is None:
            raise WorkspaceError("Workspace is not initialized")
        if not isinstance(rel_path, str) or not rel_path:
            raise WorkspaceError("Path must be a non-empty string")
        if "\x00" in rel_path:
            raise WorkspaceError("Path contains null byte")

        norm = rel_path.replace("\\", "/")
        if norm.startswith("/"):
            raise WorkspaceError(f"Absolute paths are not allowed: {rel_path!r}")

        while norm.startswith("./"):
            norm = norm[2:]

        if not norm or norm == ".":
            raise WorkspaceError(f"Invalid relative path: {rel_path!r}")

        raw_parts = norm.split("/")
        parts: list[str] = []
        for seg in raw_parts:
            if ":" in seg:
                raise WorkspaceError(f"Drive letters or alternate streams are not allowed: {rel_path!r}")
            if seg == "..":
                raise WorkspaceError(f"Path traversal is not allowed: {rel_path!r}")
            if not seg or seg == ".":
                continue
            parts.append(seg)

        if not parts:
            raise WorkspaceError(f"Invalid relative path: {rel_path!r}")

        norm_path = "/".join(parts)
        if not allow_excluded_dir:
            for seg in parts:
                if _is_excluded_dir(seg):
                    raise WorkspaceError(f"Access to excluded directory is not allowed: {norm_path!r}")

        candidate = self.root / norm_path
        self._assert_no_link_ancestors(candidate)

        resolved = candidate.resolve()
        if not resolved.is_relative_to(self._root_resolved) or resolved == self._root_resolved:
            raise WorkspaceError(f"Path escapes workspace root: {rel_path!r}")

        return (norm_path, candidate)

    def list_files(self) -> list[str]:
        """Return sorted forward-slash relative paths of non-excluded files."""
        if self.root is None or not self.root.exists():
            return []

        files: list[str] = []
        for dirpath, dirnames, filenames in os.walk(self.root, topdown=True, followlinks=False):
            current_dir = Path(dirpath)
            dirnames[:] = [
                d
                for d in dirnames
                if not _is_excluded_dir(d) and not _is_link_or_junction(current_dir / d)
            ]
            for filename in filenames:
                if _is_excluded_file(filename):
                    continue
                if Path(filename).suffix.lower() in EXCLUDED_EXTENSIONS:
                    continue
                full_path = current_dir / filename
                if _is_link_or_junction(full_path):
                    continue
                rel = full_path.relative_to(self.root).as_posix()
                files.append(rel)

        files.sort()
        return files

    def read_file(
        self,
        rel_path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """Read UTF-8 file text, optionally sliced to 1-indexed inclusive line range."""
        norm_path, target = self._resolve_path(rel_path)
        if not target.exists() or not target.is_file():
            raise WorkspaceError(f"File not found: {norm_path}")

        text = _read_utf8_text(target)

        effective_start = None if start_line in (None, 0) else start_line
        effective_end = None if end_line in (None, 0) else end_line

        if effective_start is not None and effective_start < 1:
            raise WorkspaceError(f"start_line must be >= 1 (got {start_line})")
        if effective_end is not None and effective_end < 1:
            raise WorkspaceError(f"end_line must be >= 1 (got {end_line})")
        if (
            effective_start is not None
            and effective_end is not None
            and effective_start > effective_end
        ):
            raise WorkspaceError(
                f"start_line ({effective_start}) must be <= end_line ({effective_end})"
            )

        if effective_start is None and effective_end is None:
            return text

        lines = text.splitlines()
        slice_start = (effective_start - 1) if effective_start is not None else 0
        slice_end = effective_end if effective_end is not None else len(lines)
        return "\n".join(lines[slice_start:slice_end])

    def search_code(
        self,
        query: str,
        is_regex: bool = False,
        max_results: int = 50,
    ) -> list[dict]:
        """Search workspace text files for *query*, returning matching lines."""
        if not query:
            raise WorkspaceError("Search query must not be empty")
        if max_results < 1:
            raise WorkspaceError(f"max_results must be >= 1 (got {max_results})")

        pattern: re.Pattern[str] | None = None
        if is_regex:
            try:
                pattern = re.compile(query)
            except re.error as exc:
                raise WorkspaceError(f"Invalid regular expression {query!r}: {exc}") from exc

        results: list[dict] = []
        assert self.root is not None
        for rel_path in self.list_files():
            text = _try_read_utf8_text(self.root / rel_path)
            if text is None:
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                matched = bool(pattern.search(line)) if pattern is not None else (query in line)
                if matched:
                    results.append({"path": rel_path, "line": line_no, "text": line})
                    if len(results) >= max_results:
                        return results
        return results

    def edit_file(self, rel_path: str, old_text: str, new_text: str) -> dict:
        """Replace exactly one exact occurrence of *old_text* with *new_text*."""
        norm_path, target = self._resolve_path(rel_path)
        if old_text == "":
            raise WorkspaceError("old_text must not be empty")
        if not target.exists() or not target.is_file():
            raise WorkspaceError(f"File not found: {norm_path}")

        content = _read_utf8_text(target)
        lines_before = len(content.splitlines())
        count = content.count(old_text)
        if count == 0:
            raise WorkspaceError(
                f"old_text not found in {norm_path} ({lines_before} lines). "
                "Call read_file to inspect the current file contents."
            )
        if count > 1:
            raise WorkspaceError(
                f"old_text matched {count} occurrences in {norm_path}. "
                "Include more surrounding context so the match is unique."
            )

        updated = content.replace(old_text, new_text, 1)
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write(updated)

        lines_after = len(updated.splitlines())
        return {
            "path": norm_path,
            "occurrences_replaced": 1,
            "lines_before": lines_before,
            "lines_after": lines_after,
        }

    def write_file(self, rel_path: str, content: str) -> dict:
        """Write UTF-8 text to *rel_path*, creating parent directories as needed."""
        norm_path, target = self._resolve_path(rel_path)
        if _is_excluded_file(target.name):
            raise WorkspaceError(f"Writing excluded file is not allowed: {norm_path}")
        if target.suffix.lower() in EXCLUDED_EXTENSIONS:
            raise WorkspaceError(f"Writing excluded file type is not allowed: {norm_path}")
        if target.exists() and target.is_dir():
            raise WorkspaceError(f"Cannot overwrite directory with file: {norm_path}")

        created = not target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)

        bytes_written = len(content.encode("utf-8"))
        return {
            "path": norm_path,
            "created": created,
            "bytes_written": bytes_written,
        }

    def delete_file(self, rel_path: str) -> dict:
        """Delete a non-protected file from the workspace."""
        norm_path, target = self._resolve_path(rel_path)
        if _is_protected_file(norm_path):
            raise WorkspaceError(f"Cannot delete protected core file: {norm_path}")
        if not target.exists() or not target.is_file():
            raise WorkspaceError(f"File not found: {norm_path}")

        target.unlink()
        return {"path": norm_path, "deleted": True}

    def compute_diff_summary(self) -> tuple[list[str], dict]:
        """Compute changed file list and line/file diff statistics against initial snapshot."""
        current: dict[str, str] = {}
        assert self.root is not None
        for rel_path in self.list_files():
            text = _try_read_utf8_text(self.root / rel_path)
            if text is not None:
                current[rel_path] = text

        changed_files: list[str] = []
        files_modified = 0
        files_added = 0
        files_deleted = 0
        lines_added = 0
        lines_removed = 0

        for rel_path in sorted(set(self._initial_snapshot) | set(current)):
            in_old = rel_path in self._initial_snapshot
            in_new = rel_path in current
            if in_new and not in_old:
                changed_files.append(rel_path)
                files_added += 1
                lines_added += len(current[rel_path].splitlines())
            elif in_old and not in_new:
                changed_files.append(rel_path)
                files_deleted += 1
                lines_removed += len(self._initial_snapshot[rel_path].splitlines())
            else:
                old_content = self._initial_snapshot[rel_path]
                new_content = current[rel_path]
                if new_content != old_content:
                    changed_files.append(rel_path)
                    files_modified += 1
                    for line in difflib.unified_diff(
                        old_content.splitlines(),
                        new_content.splitlines(),
                        lineterm="",
                    ):
                        if line.startswith("+") and not line.startswith("+++"):
                            lines_added += 1
                        elif line.startswith("-") and not line.startswith("---"):
                            lines_removed += 1

        summary = {
            "files_modified": files_modified,
            "files_added": files_added,
            "files_deleted": files_deleted,
            "lines_added": lines_added,
            "lines_removed": lines_removed,
        }
        return (changed_files, summary)

    def repackage_zip(self) -> bytes:
        """Create a deterministic sorted ZIP archive of the current workspace files."""
        if self.root is None or not self.root.exists():
            raise WorkspaceError("Workspace directory does not exist")

        entries: list[tuple[str, Path]] = []
        for dirpath, dirnames, filenames in os.walk(self.root, topdown=True, followlinks=False):
            current_dir = Path(dirpath)
            dirnames[:] = [
                d
                for d in dirnames
                if not _is_excluded_dir(d) and not _is_link_or_junction(current_dir / d)
            ]
            for filename in filenames:
                if _is_excluded_file(filename):
                    continue
                if Path(filename).suffix.lower() in EXCLUDED_EXTENSIONS:
                    continue
                full_path = current_dir / filename
                if _is_link_or_junction(full_path):
                    continue
                arcname = full_path.relative_to(self.root).as_posix()
                entries.append((arcname, full_path))

        entries.sort(key=lambda item: item[0])

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arcname, full_path in entries:
                zf.write(full_path, arcname=arcname)
        return buf.getvalue()

    def register_external_link(self, path: Path) -> None:
        """Register an external symlink/junction created inside the workspace for safe cleanup."""
        self._external_links.add(Path(path))

    def unlink_external_links(self) -> None:
        """Safely unlink all registered external links inside the workspace root."""
        if self.root is not None and self._root_resolved is not None:
            for link_path in list(self._external_links):
                if not _is_link_or_junction(link_path):
                    continue
                if not _is_strictly_inside(link_path, self.root, self._root_resolved):
                    continue
                try:
                    _unlink_reparse_point(link_path)
                except FileNotFoundError:
                    pass
        self._external_links.clear()

    def cleanup(self) -> None:
        """Idempotently unlink all symlinks/junctions and remove the workspace directory."""
        if self._cleaned:
            return

        self.unlink_external_links()

        if self.root is not None and self.root.exists():
            for dirpath, dirnames, filenames in os.walk(self.root, topdown=True, followlinks=False):
                current_dir = Path(dirpath)
                for d in list(dirnames):
                    sub_path = current_dir / d
                    if _is_link_or_junction(sub_path):
                        dirnames.remove(d)
                        _unlink_reparse_point(sub_path)
                for filename in filenames:
                    file_path = current_dir / filename
                    if _is_link_or_junction(file_path):
                        _unlink_reparse_point(file_path)

            shutil.rmtree(self.root, ignore_errors=False)

        self._cleaned = True

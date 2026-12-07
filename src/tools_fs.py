import re
import os
import fnmatch
import tempfile
import threading
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from config import ALLOWED_ROOTS, SEARCH_EXCLUDE_DIRS, SEARCH_EXCLUDE_PATHS, SEARCH_TIME_LIMIT, SEARCH_FILE_LIMIT
from security import resolve_safe_path, tool_errors

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", "wandb", ".tox"} | SEARCH_EXCLUDE_DIRS
MAX_READ_LINES = 200
_WRITE_LOCK = threading.Lock()


class SearchBudgetExceeded(Exception):
    pass


def _excluded(path: Path) -> bool:
    return any(path == excluded or path.is_relative_to(excluded) for excluded in SEARCH_EXCLUDE_PATHS)


def _walk_files(root: Path, pattern: str):
    """Prune excluded trees before entering them; never follow directory links."""
    deadline = time.monotonic() + SEARCH_TIME_LIMIT
    visited = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        if time.monotonic() >= deadline:
            raise SearchBudgetExceeded('time limit reached')
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS
                         and not (Path(directory) / d).is_symlink()
                         and not (Path(directory) / d).is_junction()
                         and not _excluded(Path(directory) / d))
        for name in sorted(files):
            visited += 1
            if visited > SEARCH_FILE_LIMIT:
                raise SearchBudgetExceeded('file scan limit reached')
            if visited % 64 == 0 and time.monotonic() >= deadline:
                raise SearchBudgetExceeded('time limit reached')
            path = Path(directory) / name
            if fnmatch.fnmatch(name, pattern) or path.relative_to(root).match(pattern):
                try:
                    yield resolve_safe_path(str(path))
                except (PermissionError, OSError):
                    continue


def _atomic_write(target: Path, content: str, overwrite: bool):
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.hub-', dir=target.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        if overwrite:
            os.replace(temp, target)
        elif os.name == 'nt':
            os.rename(temp, target)  # Windows rename fails when destination exists.
        else:
            # Atomic no-clobber publish: an existing destination makes link fail.
            os.link(temp, target)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def register_fs_tools(mcp: MCPServer) -> None:
    @mcp.tool()
    @tool_errors
    def list_workspaces() -> str:
        """List all local workspace directories that Gemini is allowed to access."""
        lines = [
            f"- {root.name}: {root} ({'exists' if root.exists() else 'missing'})"
            for root in ALLOWED_ROOTS
        ]
        return "\n".join(lines)

    @mcp.tool()
    @tool_errors
    def list_dir(path: str, depth: int = 2, max_entries: int = 80) -> str:
        """List files and subdirectories inside an allowed directory (supports depth 1-3 to reduce round-trips)."""
        target = resolve_safe_path(path)
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: {target}")
        max_depth = max(1, min(depth, 3))
        max_entries = max(1, min(max_entries, 500))
        lines: list[str] = []

        def _walk(curr: Path, curr_depth: int, prefix: str) -> None:
            if len(lines) >= max_entries:
                return
            try:
                items = sorted(curr.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            except OSError:
                return
            for item in items:
                if len(lines) >= max_entries:
                    return
                if item.is_symlink() or item.is_junction():
                    lines.append(f"{prefix}[LINK] {item.name} (not followed)")
                    continue
                if item.name in SKIP_DIRS:
                    lines.append(f"{prefix}[DIR] {item.name}/ (skipped)")
                    continue
                if item.is_dir():
                    lines.append(f"{prefix}[DIR] {item.name}/")
                    if curr_depth < max_depth:
                        _walk(item, curr_depth + 1, prefix + "  ")
                else:
                    lines.append(f"{prefix}[FILE] {item.name}")

        _walk(target, 1, "")
        if len(lines) >= max_entries:
            lines.append(f"... (truncated at {max_entries} entries)")
        return f"[{target}]\n" + "\n".join(lines)

    @mcp.tool()
    @tool_errors
    def find_files(root_path: str, name_pattern: str = "*", max_results: int = 40) -> str:
        """Recursively find files matching a filename glob pattern (e.g. '*报告*', '*.pdf') inside an allowed directory."""
        root = resolve_safe_path(root_path)
        if not root.is_dir():
            raise NotADirectoryError(f"Not a directory: {root}")
        results: list[str] = []
        max_results = max(1, min(max_results, 500))
        partial = None
        try:
            for file_path in _walk_files(root, name_pattern):
                if file_path.is_file():
                    results.append(str(file_path))
                    if len(results) >= max_results:
                        break
        except SearchBudgetExceeded as exc:
            partial = str(exc)
        if not results and not partial:
            return f"No files matching '{name_pattern}' under {root}"
        return "\n".join(results) + (f"\n[partial results: {partial}; narrow root_path or name_pattern]" if partial else (f"\n[limit {max_results} reached; narrow name_pattern]" if len(results) >= max_results else ""))

    @mcp.tool()
    @tool_errors
    def read_document(path: str, max_chars: int = 15000) -> str:
        """Extract text from a .pdf or .docx document inside allowed workspaces."""
        target = resolve_safe_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {target}")
        suffix = target.suffix.lower()
        max_chars = max(1, min(max_chars, 50000))
        if suffix == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(str(target))
            chunks = []
            size = 0
            for i, page in enumerate(reader.pages):
                chunk = f"--- Page {i + 1} ---\n{(page.extract_text() or '').strip()}"
                chunks.append(chunk)
                size += len(chunk) + 2
                if size > max_chars:
                    break
            text = "\n\n".join(chunks)
        elif suffix == ".docx":
            from docx import Document

            doc = Document(str(target))
            text = "\n".join(p.text for p in doc.paragraphs if p.text.strip())
        else:
            raise ValueError(f"Unsupported document format '{suffix}'. Use read_file for plain text.")

        if len(text) > max_chars:
            return text[:max_chars] + f"\n\n[truncated, showing first {max_chars} of {len(text)} chars]"
        return text

    @mcp.tool()
    @tool_errors
    def search_in_files(
        root_path: str,
        pattern: str,
        file_glob: str = "*",
        max_results: int = 30,
    ) -> str:
        """Search for a text/regex pattern across files in an allowed directory. Use this before read_file to locate exact lines."""
        root = resolve_safe_path(root_path)
        if not root.is_dir():
            raise NotADirectoryError(f"Not a directory: {root}")
        regex = re.compile(pattern, re.IGNORECASE)
        max_results = max(1, min(max_results, 500))
        matches: list[str] = []

        partial = None
        try:
            for file_path in _walk_files(root, file_glob):
                try:
                    if not file_path.is_file() or file_path.stat().st_size > 2 * 1024 * 1024:
                        continue
                    with file_path.open('rb') as source:
                        if b"\x00" in source.read(8192):
                            continue
                    lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                except OSError:
                    continue
                for idx, line in enumerate(lines, start=1):
                    if regex.search(line):
                        matches.append(f"{file_path}:{idx}: {line.strip()[:200]}")
                        if len(matches) >= max_results:
                            return "\n".join(matches) + f"\n[limit {max_results} reached; narrow pattern]"
        except SearchBudgetExceeded as exc:
            partial = str(exc)
        if partial:
            return "\n".join(matches) + f"\n[partial results: {partial}; narrow root_path or file_glob]"
        return "\n".join(matches) if matches else f"No matches for '{pattern}' under {root}"

    @mcp.tool()
    @tool_errors
    def read_file(path: str, start_line: int = 1, end_line: int | None = None) -> str:
        """Read a text file with 1-based line numbers (capped at 200 lines per call to protect context)."""
        target = resolve_safe_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {target}")
        if target.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("File exceeds 8 MiB; use a command to extract a bounded range")
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        start_idx = max(0, start_line - 1)
        if end_line is not None and end_line < start_idx + 1:
            raise ValueError("end_line must be >= start_line")
        if start_idx >= total:
            return f"[{target}] EOF ({total} lines)"
        capped_end = min(total, start_idx + MAX_READ_LINES, end_line if end_line is not None else total)
        numbered = []
        chars = 0
        for i in range(start_idx, capped_end):
            line = f"{i + 1}: {lines[i][:8000]}" + (" [line truncated]" if len(lines[i]) > 8000 else "")
            if numbered and chars + len(line) > 24000:
                capped_end = i
                break
            numbered.append(line)
            chars += len(line)
        header = f"[{target}] (lines {start_idx + 1}-{capped_end} of {total})"
        footer = (
            f"\n... ({total - capped_end} more lines; call read_file with start_line={capped_end + 1} to continue)"
            if capped_end < total
            else ""
        )
        return header + "\n" + "\n".join(numbered) + footer

    @mcp.tool()
    @tool_errors
    def write_file(path: str, content: str, overwrite: bool = False) -> str:
        """Create a new file or overwrite an existing file inside allowed workspaces."""
        target = resolve_safe_path(path)
        with _WRITE_LOCK:
            if target.exists() and not overwrite:
                raise FileExistsError(f"File already exists (set overwrite=True to replace): {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(target, content, overwrite)
        return f"Successfully wrote {len(content)} chars to {target}"

    @mcp.tool()
    @tool_errors
    def edit_file(
        path: str,
        target_text: str,
        replacement_text: str,
        replace_all: bool = False,
    ) -> str:
        """Replace exact target_text in an existing file. Set replace_all=True to replace all occurrences."""
        target = resolve_safe_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {target}")
        if not target_text:
            raise ValueError("target_text must not be empty")
        with target.open(encoding="utf-8", newline="") as source:
            content = source.read()
        # Model text usually uses LF; preserve the file's original CRLF convention.
        if "\r\n" in content:
            target_text = target_text.replace("\r\n", "\n").replace("\n", "\r\n")
            replacement_text = replacement_text.replace("\r\n", "\n").replace("\n", "\r\n")
        count = content.count(target_text)
        if count == 0:
            raise ValueError(
                "target_text not found in file. Use read_file to verify exact indentation and line breaks."
            )
        if count > 1 and not replace_all:
            raise ValueError(
                f"target_text matched {count} times; provide more surrounding context or set replace_all=True."
            )
        new_content = (
            content.replace(target_text, replacement_text)
            if replace_all
            else content.replace(target_text, replacement_text, 1)
        )
        with _WRITE_LOCK:
            if target.read_bytes() != content.encode("utf-8"):
                raise RuntimeError("File changed during edit; read it again before retrying")
            _atomic_write(target, new_content, True)
        return f"Successfully updated {target} ({count if replace_all else 1} replacement(s))"

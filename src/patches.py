"""Preview and apply bounded exact replacements across files."""
import difflib
import hashlib
import uuid
from mcp.server.mcpserver import MCPServer
from security import resolve_safe_path, tool_errors
from tools_fs import _WRITE_LOCK, _atomic_write


def _plan(changes):
    if not isinstance(changes, list) or not 1 <= len(changes) <= 20:
        raise ValueError('changes must contain 1..20 file edits')
    plans = []
    seen = set()
    for item in changes:
        path = resolve_safe_path(item['path'])
        if path in seen:
            raise ValueError(f'Duplicate path: {path}')
        seen.add(path)
        if not path.is_file() or path.stat().st_size > 2_000_000:
            raise ValueError(f'Expected existing text file <=2 MiB: {path}')
        raw = path.read_bytes()
        before = raw.decode('utf-8')
        replacement = item['replacement_text']
        target = item['target_text']
        if not target:
            raise ValueError('target_text must not be empty')
        if '\r\n' in before:
            target = target.replace('\r\n', '\n').replace('\n', '\r\n')
            replacement = replacement.replace('\r\n', '\n').replace('\n', '\r\n')
        count = before.count(target)
        if count != 1:
            raise ValueError(f'{path}: target matched {count} times; expected exactly 1')
        after = before.replace(target, replacement, 1)
        digest = hashlib.sha256(raw).hexdigest()
        expected = item.get('expected_sha256')
        if expected and expected != digest:
            raise RuntimeError(f'{path}: changed since preview')
        diff = ''.join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), fromfile=str(path), tofile=str(path)))
        plans.append((path, raw, after, digest, diff))
    return plans


def register_patch_tools(mcp: MCPServer):
    @mcp.tool()
    @tool_errors
    def preview_file_patch(changes: list[dict]) -> dict:
        """Preview exact replacements in up to 20 UTF-8 files. Return SHA-256 hashes for apply_file_patch."""
        return {'files': [{'path': str(p), 'sha256': digest, 'diff': diff[:16000]} for p, _, _, digest, diff in _plan(changes)]}

    @mcp.tool()
    @tool_errors
    def apply_file_patch(changes: list[dict]) -> dict:
        """Apply reviewed edits only if every file still has its preview SHA-256; keep backups."""
        if any(not item.get('expected_sha256') for item in changes):
            raise ValueError('Every change needs expected_sha256 from preview_file_patch')
        with _WRITE_LOCK:
            plans = _plan(changes)
            batch_id = uuid.uuid4().hex[:12]
            committed = []
            try:
                for path, raw, after, _, _ in plans:
                    backup = path.with_name(path.name + f'.hub-backup-{batch_id}')
                    _atomic_write(backup, raw.decode('utf-8'), False)
                    _atomic_write(path, after, True)
                    committed.append((path, backup))
            except Exception:
                for path, backup in reversed(committed):
                    _atomic_write(path, backup.read_text(encoding='utf-8'), True)
                raise
        return {'updated': [str(p) for p, *_ in plans], 'backups': [str(p.with_name(p.name + f'.hub-backup-{batch_id}')) for p, *_ in plans]}

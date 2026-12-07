import re
import secrets
import subprocess
from functools import wraps
from mcp.server.mcpserver.exceptions import ToolError
from pathlib import Path

from starlette.responses import JSONResponse

from config import ALLOWED_ROOTS, AUTH_TOKEN

DANGEROUS_PATTERNS = [
    r"\brm\s+-(?:rf|fr)\s+/(?:\s|$|\*)",
    r"\bmkfs\b",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bformat\s+[a-zA-Z]:",
    r"Remove-Item\s+.*-Recurse\s+.*-Force\s+[a-zA-Z]:\\",
]


def tool_errors(fn):
    """Keep expected failures actionable instead of SDK's generic crash message."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise ToolError(str(exc)) from exc
    return wrapped


def resolve_safe_path(raw_path: str) -> Path:
    """Resolve a path and ensure it stays inside ALLOWED_ROOTS."""
    p = Path(raw_path).expanduser().resolve()
    for root in ALLOWED_ROOTS:
        try:
            p.relative_to(root)
            return p
        except ValueError:
            continue
    raise PermissionError(
        f"Access denied: '{p}' is outside allowed workspaces: {[str(r) for r in ALLOWED_ROOTS]}"
    )


def check_command_safety(command: str) -> None:
    """Block obviously destructive commands before execution."""
    for pattern in DANGEROUS_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            raise PermissionError(f"Blocked potentially destructive command matching: {pattern}")


class BearerAuthMiddleware:
    """Pure ASGI middleware; do not wrap MCP streaming responses."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        if scope['path'] == '/health':
            return await JSONResponse({'status': 'ok'})(scope, receive, send)
        if AUTH_TOKEN:
            headers = dict(scope.get('headers', []))
            auth = headers.get(b'authorization', b'')
            if not secrets.compare_digest(auth, f'Bearer {AUTH_TOKEN}'.encode()):
                return await JSONResponse({'error': 'Unauthorized'}, status_code=401)(scope, receive, send)
        return await self.app(scope, receive, send)

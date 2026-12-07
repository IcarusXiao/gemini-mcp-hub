import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from config import PORT
from security import BearerAuthMiddleware
from tools_exec import register_exec_tools
from tools_fs import register_fs_tools
from remote_jobs import register_remote_job_tools
from patches import register_patch_tools
from tools_data import register_data_tools
from tools_video import register_video_tools

mcp = MCPServer("gemini-local-hub", instructions=(
    "Use list_workspaces and list_remote_hosts first. Find/search before reading files. "
    "For remote long commands use start_remote_job then get_remote_job with next_offset; cancel_remote_job if needed. "
    "For local long commands use start_command_job then get_command_job. "
    "Preview edits with preview_file_patch before apply_file_patch. "
    "Never repeat a timed-out SSH command until remote state has been checked. "
    "Read project README and AGENTS.md before edits; follow project change-log rules. "
    "File tools enforce workspace paths; command tools run with the host user's full permissions."
))
register_fs_tools(mcp)
register_exec_tools(mcp)
register_remote_job_tools(mcp)
register_patch_tools(mcp)
register_data_tools(mcp)
register_video_tools(mcp)

app = mcp.streamable_http_app(
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)
)
app.add_middleware(BearerAuthMiddleware)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT)

"""Bounded command execution. Remote commands are never retried automatically."""
import base64
import os
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from mcp.server.mcpserver import MCPServer
from config import ALLOWED_ROOTS, SSH_HOSTS
from security import check_command_safety, resolve_safe_path, tool_errors

POWERSHELL = (
    shutil.which("powershell")
    or shutil.which("pwsh")
    or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
)

_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hub-job")
_JOBS = {}
_LOCK = threading.Lock()
_CAPACITY = threading.BoundedSemaphore(4)


def _local_argv(command):
    script = "$ProgressPreference = 'SilentlyContinue'; [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new(); " + command
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]


def _remote_argv(alias, command):
    if alias not in SSH_HOSTS:
        raise ValueError(f"Unknown host '{alias}'. Available: {', '.join(SSH_HOSTS)}")
    host = SSH_HOSTS[alias]
    return list(host["argv"]) + (["-Command", command] if host.get("kind") == "powershell_script" else [command])


def _execute(argv, cwd, timeout):
    started = time.monotonic()
    proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tails = {"stdout": bytearray(), "stderr": bytearray()}
    totals = {"stdout": 0, "stderr": 0}
    def drain(pipe, name, limit):
        with pipe:
            while chunk := pipe.read(8192):
                totals[name] += len(chunk)
                tails[name].extend(chunk)
                if len(tails[name]) > limit:
                    del tails[name][:-limit]
    readers = [threading.Thread(target=drain, args=(proc.stdout, "stdout", 32000), daemon=True),
               threading.Thread(target=drain, args=(proc.stderr, "stderr", 16000), daemon=True)]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=3)
            except Exception:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    for reader in readers:
        reader.join(timeout=2)
    result = {"returncode": proc.returncode, "timed_out": timed_out,
              "duration_seconds": round(time.monotonic() - started, 3)}
    for name in tails:
        result[name] = tails[name].decode("utf-8", errors="replace")
        result[name + "_truncated"] = totals[name] > len(tails[name])
    if timed_out:
        result["note"] = "Local process tree stopped. Remote processes may still run; inspect before retrying."
    return result


def _prepare(command, cwd, host_alias):
    check_command_safety(command)
    if host_alias:
        return _remote_argv(host_alias, command), None
    work_dir = resolve_safe_path(cwd) if cwd else ALLOWED_ROOTS[0]
    if not work_dir.is_dir():
        raise NotADirectoryError(str(work_dir))
    return _local_argv(command), str(work_dir)


def _run_bounded(argv, cwd, timeout):
    if not _CAPACITY.acquire(blocking=False):
        raise RuntimeError("Four commands are already running. Poll existing jobs first.")
    try:
        return _execute(argv, cwd, timeout)
    finally:
        _CAPACITY.release()


def register_exec_tools(mcp: MCPServer) -> None:
    @mcp.tool()
    @tool_errors
    def list_remote_hosts() -> str:
        """List configured remote host aliases."""
        return "\n".join(f"{alias}: {host.get('description', '')}" for alias, host in SSH_HOSTS.items())

    @mcp.tool()
    @tool_errors
    def run_local_command(command: str, cwd: Optional[str] = None, timeout: int = 30) -> dict:
        """Run local PowerShell. For tasks exceeding 120 seconds use start_command_job."""
        argv, work_dir = _prepare(command, cwd, None)
        return _run_bounded(argv, work_dir, max(1, min(timeout, 120)))

    @mcp.tool()
    @tool_errors
    def run_remote_ssh_command(host_alias: str, command: str, timeout: int = 30) -> dict:
        """Run SSH command once. On timeout inspect remote state before retrying."""
        argv, cwd = _prepare(command, None, host_alias)
        return {"host": host_alias, **_run_bounded(argv, cwd, max(1, min(timeout, 120)))}

    @mcp.tool()
    @tool_errors
    def start_command_job(command: str, host_alias: Optional[str] = None,
                          cwd: Optional[str] = None, timeout: int = 3600) -> dict:
        """Start a long command, return job_id immediately, then poll get_command_job. Jobs are lost on server restart."""
        argv, work_dir = _prepare(command, cwd, host_alias)
        if not 1 <= timeout <= 86400:
            raise ValueError("timeout must be between 1 and 86400 seconds")
        with _LOCK:
            if len(_JOBS) >= 100:
                for key in list(_JOBS):
                    if _JOBS[key].done():
                        del _JOBS[key]
                        break
            if not _CAPACITY.acquire(blocking=False):
                raise RuntimeError("Four commands are already running; poll them first.")
            job_id = uuid.uuid4().hex
            def worker():
                try:
                    return _execute(argv, work_dir, timeout)
                finally:
                    _CAPACITY.release()
            try:
                _JOBS[job_id] = _POOL.submit(worker)
            except Exception:
                _CAPACITY.release()
                raise
        return {"job_id": job_id, "status": "submitted", "host": host_alias or "local"}

    @mcp.tool()
    @tool_errors
    def get_command_job(job_id: str) -> dict:
        """Poll without blocking. Completed jobs return bounded output and exit code."""
        with _LOCK:
            future = _JOBS.get(job_id)
        if future is None:
            raise ValueError("Unknown or expired job_id (jobs do not survive server restart)")
        if not future.done():
            return {"job_id": job_id, "status": "running"}
        try:
            return {"job_id": job_id, "status": "completed", **future.result()}
        except Exception as exc:
            return {"job_id": job_id, "status": "failed", "error": str(exc)}

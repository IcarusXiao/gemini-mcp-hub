"""Persistent SSH jobs. Remote state is authoritative; local JSON is an index."""
import base64
import json
import shlex
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from config import BASE_DIR, SSH_HOSTS
from security import check_command_safety, tool_errors
from tools_exec import _remote_argv

INDEX = BASE_DIR / 'jobs'
REMOTE_ROOT = '/tmp/gemini-mcp-hub-jobs'


def _ssh(alias, script, timeout=25):
    result = subprocess.run(_remote_argv(alias, script), stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{alias}: SSH failed ({result.returncode}): {result.stderr[-1200:]}")
    return result.stdout


def _load(job_id):
    if len(job_id) != 32 or any(c not in '0123456789abcdef' for c in job_id):
        raise ValueError('Invalid job_id')
    path = INDEX / f'{job_id}.json'
    if not path.is_file():
        raise ValueError('Unknown job_id')
    return json.loads(path.read_text(encoding='utf-8'))


def _remote_dir(job_id):
    return f'{REMOTE_ROOT}/{job_id}'


def register_remote_job_tools(mcp: MCPServer):
    @mcp.tool()
    @tool_errors
    def start_remote_job(host_alias: str, command: str, timeout: int = 86400) -> dict:
        """Start one detached SSH job. Save remote PID, log and exit code; return durable job_id. Inspect status before retrying."""
        if host_alias not in SSH_HOSTS:
            raise ValueError(f'Unknown host: {host_alias}')
        if not 1 <= timeout <= 604800:
            raise ValueError('timeout must be 1..604800 seconds')
        check_command_safety(command)
        job_id = uuid.uuid4().hex
        directory = _remote_dir(job_id)
        encoded = base64.b64encode(command.encode('utf-8')).decode('ascii')
        # POSIX shell runs only on the selected SSH host. PID is a new session leader.
        worker = f"cd {shlex.quote(directory)}; timeout {timeout} sh command.sh >output.log 2>&1; printf '%s' \"$?\" >exit.tmp; mv exit.tmp exit.code"
        script = (f"umask 077; mkdir -p {shlex.quote(directory)}; "
                  f"printf '%s' {shlex.quote(encoded)} | base64 -d > {shlex.quote(directory + '/command.sh')}; "
                  f"nohup setsid sh -c {shlex.quote(worker)} </dev/null >/dev/null 2>&1 & "
                  f"pid=$!; printf '%s' \"$pid\" > {shlex.quote(directory + '/pid')}; "
                  f"printf 'pid=%s\\n' \"$pid\"")
        output = _ssh(host_alias, script)
        pid = int(output.strip().split('pid=')[-1])
        meta = {'job_id': job_id, 'host': host_alias, 'pid': pid,
                'remote_dir': directory, 'started_at': datetime.now(timezone.utc).isoformat(),
                'timeout': timeout, 'command': command}
        INDEX.mkdir(exist_ok=True)
        temp = INDEX / f'{job_id}.tmp'
        temp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(INDEX / f'{job_id}.json')
        return {k: meta[k] for k in ('job_id', 'host', 'pid', 'remote_dir', 'started_at')}

    @mcp.tool()
    @tool_errors
    def get_remote_job(job_id: str, offset: int = 0, max_bytes: int = 12000) -> dict:
        """Read status and the next log bytes. Pass next_offset on the next call, including after service restart."""
        meta = _load(job_id)
        if offset < 0:
            raise ValueError('offset must be >= 0')
        max_bytes = max(1, min(max_bytes, 32000))
        directory = shlex.quote(meta['remote_dir'])
        # Encode the exact byte slice to keep offsets correct for Unicode logs.
        script = (f"d={directory}; printf 'EXIT='; if test -f \"$d/exit.code\"; then cat \"$d/exit.code\"; "
                  f"elif test -f \"$d/cancelled\"; then printf CANCELLED; "
                  f"elif kill -0 {meta['pid']} 2>/dev/null; then printf RUNNING; else printf LOST; fi; "
                  f"printf '\\nSIZE='; wc -c < \"$d/output.log\" 2>/dev/null || printf 0; "
                  f"printf '\\nLOG\\n'; dd if=\"$d/output.log\" bs=1 skip={offset} count={max_bytes} status=none 2>/dev/null | base64 -w0")
        raw = _ssh(meta['host'], script)
        header, _, log = raw.partition('\nLOG\n')
        fields = dict(line.split('=', 1) for line in header.splitlines() if '=' in line)
        size = int(fields.get('SIZE', '0').strip())
        status = fields.get('EXIT', 'LOST').strip()
        log_bytes = base64.b64decode(log.strip()) if log.strip() else b''
        consumed = len(log_bytes)
        try:
            log_text = log_bytes.decode('utf-8')
        except UnicodeDecodeError as exc:
            if exc.end == len(log_bytes) and offset + len(log_bytes) < size:
                consumed = exc.start
                log_text = log_bytes[:consumed].decode('utf-8', errors='replace')
            else:
                log_text = log_bytes.decode('utf-8', errors='replace')
        return {'job_id': job_id, 'host': meta['host'], 'status': 'running' if status == 'RUNNING' else ('cancelled' if status == 'CANCELLED' else ('unknown' if status == 'LOST' else 'completed')),
                'returncode': int(status) if status.lstrip('-').isdigit() else None,
                'log': log_text, 'offset': offset, 'next_offset': min(size, offset + consumed), 'log_size': size}

    @mcp.tool()
    @tool_errors
    def cancel_remote_job(job_id: str) -> dict:
        """Send TERM to the recorded job process group. Only jobs started by this hub can be cancelled."""
        meta = _load(job_id)
        directory = shlex.quote(meta['remote_dir'])
        pid = int(meta['pid'])
        script = (f"d={directory}; test \"$(cat \"$d/pid\")\" = {pid} || exit 2; "
                  f"if test -f \"$d/exit.code\"; then printf finished; "
                  f"else if kill -TERM -- -{pid} 2>/dev/null; then touch \"$d/cancelled\"; printf signalled; else printf not-running; fi; fi")
        return {'job_id': job_id, 'result': _ssh(meta['host'], script).strip()}

    @mcp.tool()
    @tool_errors
    def list_remote_jobs(host_alias: str | None = None, limit: int = 20) -> dict:
        """List locally indexed remote jobs, newest first. Use get_remote_job for live status."""
        if host_alias and host_alias not in SSH_HOSTS:
            raise ValueError(f'Unknown host: {host_alias}')
        items = []
        for path in sorted(INDEX.glob('*.json'), reverse=True) if INDEX.exists() else []:
            meta = json.loads(path.read_text(encoding='utf-8'))
            if not host_alias or meta['host'] == host_alias:
                items.append({k: meta[k] for k in ('job_id', 'host', 'pid', 'started_at')})
            if len(items) >= max(1, min(limit, 100)):
                break
        return {'jobs': items}

    @mcp.tool()
    @tool_errors
    def get_remote_hosts_status() -> dict:
        """Check configured hosts for basic availability and recent hub jobs. Unreachable hosts return errors."""
        from concurrent.futures import ThreadPoolExecutor
        def inspect(alias):
            command = "hostname; pwd; uptime"
            try:
                output = _ssh(alias, command, timeout=20).strip().splitlines()
                jobs = []
                if INDEX.exists():
                    for path in sorted(INDEX.glob('*.json'), reverse=True):
                        meta = json.loads(path.read_text(encoding='utf-8'))
                        if meta['host'] == alias:
                            jobs.append(meta['job_id'])
                        if len(jobs) >= 5:
                            break
                return {'host': alias, 'online': True, 'hostname': output[0] if output else '',
                        'default_directory': output[1] if len(output) > 1 else '',
                        'status': output[2:] if len(output) > 2 else [], 'recent_job_ids': jobs}
            except Exception as exc:
                return {'host': alias, 'online': False, 'error': str(exc)[:300]}
        if not SSH_HOSTS:
            return {'hosts': []}
        with ThreadPoolExecutor(max_workers=min(3, len(SSH_HOSTS))) as pool:
            return {'hosts': list(pool.map(inspect, SSH_HOSTS))}

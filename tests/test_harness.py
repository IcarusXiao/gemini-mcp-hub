import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import tools_exec
import tools_fs
import security
import remote_jobs
import numpy as np
import config
import imageio_ffmpeg
from PIL import Image as PILImage
from mcp.server.mcpserver.exceptions import ToolError
from server import mcp
from server import app
from starlette.testclient import TestClient


def call(name, **kwargs):
    try:
        result = asyncio.run(mcp.call_tool(name, kwargs))
    except ToolError as exc:
        raise RuntimeError(str(exc)) from exc
    if result.is_error:
        raise RuntimeError(str(result.content))
    if result.structured_content is not None:
        return result.structured_content.get('result', result.structured_content)
    text = '\n'.join(c.text for c in result.content if c.type == 'text')
    try:
        return json.loads(text)
    except ValueError:
        return text


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.patches = [patch.object(security, 'ALLOWED_ROOTS', [self.root]),
                        patch.object(tools_fs, 'ALLOWED_ROOTS', [self.root]),
                        patch.object(tools_exec, 'ALLOWED_ROOTS', [self.root])]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.temp.cleanup()

    def test_pagination_and_eof(self):
        p = self.root / 'many.txt'
        p.write_text('\n'.join(str(i) for i in range(500)))
        text = call('read_file', path=str(p), start_line=201)
        self.assertIn('201: 200', text)
        self.assertIn('start_line=401', text)
        self.assertIn('EOF', call('read_file', path=str(p), start_line=999))

    def test_edit_preserves_crlf_and_rejects_empty(self):
        p = self.root / 'a.txt'
        p.write_bytes(b'one\r\ntwo\r\n')
        call('edit_file', path=str(p), target_text='one\ntwo', replacement_text='three\nfour')
        self.assertEqual(p.read_bytes(), b'three\r\nfour\r\n')
        with self.assertRaises(RuntimeError):
            call('edit_file', path=str(p), target_text='', replacement_text='bad')

    def test_no_clobber_and_path_boundary(self):
        p = self.root / 'new.txt'
        call('write_file', path=str(p), content='first')
        with self.assertRaises(RuntimeError):
            call('write_file', path=str(p), content='second')
        self.assertEqual(p.read_text(), 'first')
        with self.assertRaises(PermissionError):
            security.resolve_safe_path(str(self.root.parent / 'outside.txt'))

    def test_search_prunes_excluded_directories(self):
        (self.root / '.venv').mkdir()
        (self.root / '.venv' / 'hidden.txt').write_text('needle')
        (self.root / 'visible.txt').write_text('needle')
        found = call('find_files', root_path=str(self.root), name_pattern='*.txt')
        self.assertIn('visible.txt', found)
        self.assertNotIn('hidden.txt', found)
        found = call('search_in_files', root_path=str(self.root), pattern='needle')
        self.assertIn('visible.txt:1:', found)
        self.assertNotIn('hidden.txt', found)

    def test_local_unicode_exit_and_truncation(self):
        result = call('run_local_command', command="[Console]::Write('中文'); exit 7")
        self.assertEqual(result['stdout'], '中文')
        self.assertEqual(result['returncode'], 7)
        result = tools_exec._execute([sys.executable, '-c', "print('x'*200000)"], None, 10)
        self.assertTrue(result['stdout_truncated'])
        self.assertLessEqual(len(result['stdout']), 32000)

    def test_timeout(self):
        result = tools_exec._execute([sys.executable, '-c', 'import time; print("ready", flush=True); time.sleep(10)'], None, 1)
        self.assertTrue(result['timed_out'])
        self.assertIn('ready', result['stdout'])

    def test_background_job(self):
        result = call('start_command_job', command="[Console]::Write('done')", timeout=10)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = call('get_command_job', job_id=result['job_id'])
            if status['status'] == 'completed':
                self.assertEqual(status['stdout'], 'done')
                return
            time.sleep(.1)
        self.fail('Background job did not finish')

    def test_remote_argv_keeps_command_as_one_argument(self):
        command = "printf '%s' 'a b'; pwd"
        host = {
            'kind': 'ssh',
            'argv': ['ssh', '-o', 'StrictHostKeyChecking=yes', 'user@example.invalid']
        }
        with patch.object(tools_exec, 'SSH_HOSTS', {'host_a': host}):
            argv = tools_exec._remote_argv('host_a', command)
            self.assertEqual(argv[-1], command)
            self.assertIn('StrictHostKeyChecking=yes', argv)

    def test_capacity_and_validation(self):
        for _ in range(4):
            tools_exec._CAPACITY.acquire()
        try:
            with self.assertRaises(RuntimeError):
                call('start_command_job', command='echo busy')
        finally:
            for _ in range(4):
                tools_exec._CAPACITY.release()
        with self.assertRaises(RuntimeError):
            call('start_command_job', command='echo invalid', timeout=-1)

    def test_root_delete_guard(self):
        for command in ('rm -rf /', 'rm -rf /*', 'reboot'):
            with self.assertRaises(PermissionError):
                security.check_command_safety(command)

    def test_http_health_and_mcp_initialize(self):
        with TestClient(app) as client:
            health = client.get('/health')
            self.assertEqual(health.json(), {'status': 'ok'})
            response = client.post('/mcp', headers={
                'Accept': 'application/json, text/event-stream',
            }, json={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                     'params': {'protocolVersion': '2025-03-26', 'capabilities': {},
                                'clientInfo': {'name': 'regression', 'version': '1'}}})
            self.assertEqual(response.status_code, 200)
            self.assertIn('gemini-local-hub', response.text)
            listing = client.post('/mcp', headers={
                'Accept': 'application/json, text/event-stream',
            }, json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
            self.assertEqual(listing.status_code, 200)
            self.assertIn('find_files', listing.text)

    def test_expected_error_reaches_model(self):
        with self.assertRaisesRegex(RuntimeError, 'target_text must not be empty'):
            p = self.root / 'error.txt'
            p.write_text('hello')
            call('edit_file', path=str(p), target_text='', replacement_text='x')

    def test_patch_preview_apply_and_stale_hash(self):
        p = self.root / 'paper.tex'
        p.write_text('\\section{Intro}\nOld text.\n', encoding='utf-8')
        edit = {'path': str(p), 'target_text': 'Old text.', 'replacement_text': 'New text.'}
        preview = call('preview_file_patch', changes=[edit])
        self.assertIn('-Old text.', preview['files'][0]['diff'])
        edit['expected_sha256'] = preview['files'][0]['sha256']
        p.write_text('Changed elsewhere.\n', encoding='utf-8')
        with self.assertRaises(RuntimeError):
            call('apply_file_patch', changes=[edit])
        self.assertEqual(p.read_text(encoding='utf-8'), 'Changed elsewhere.\n')
        p.write_text('\\section{Intro}\nOld text.\n', encoding='utf-8')
        result = call('apply_file_patch', changes=[edit])
        self.assertIn('New text.', p.read_text(encoding='utf-8'))
        self.assertTrue(Path(result['backups'][0]).exists())

    def test_remote_index_survives_memory_reset(self):
        with patch.object(remote_jobs, 'INDEX', self.root / 'jobs'):
            remote_jobs.INDEX.mkdir()
            job_id = 'a' * 32
            (remote_jobs.INDEX / f'{job_id}.json').write_text(json.dumps({
                'job_id': job_id, 'host': 'host_a', 'pid': 123,
                'remote_dir': '/tmp/gemini-mcp-hub-jobs/' + job_id,
                'started_at': '2026-12-05T00:00:00+00:00'}), encoding='utf-8')
            with patch.object(remote_jobs, '_ssh', return_value='EXIT=0\nSIZE=4\nLOG\ndG9r'):
                result = call('get_remote_job', job_id=job_id, offset=0)
            self.assertEqual(result['log'], 'tok')
            self.assertEqual(result['next_offset'], 3)
            self.assertEqual(result['status'], 'completed')

    def test_empty_hosts_status(self):
        with patch.object(remote_jobs, 'SSH_HOSTS', {}):
            self.assertEqual(call('get_remote_hosts_status'), {'hosts': []})

    def test_search_budget_returns_partial_notice(self):
        (self.root / 'a.txt').write_text('first')
        (self.root / 'b.txt').write_text('second')
        with patch.object(tools_fs, 'SEARCH_FILE_LIMIT', 1):
            result = call('find_files', root_path=str(self.root), name_pattern='*.txt')
        self.assertIn('partial results', result)
        self.assertIn('a.txt', result)

    def test_unicode_log_boundary(self):
        with patch.object(remote_jobs, 'INDEX', self.root / 'jobs'):
            remote_jobs.INDEX.mkdir()
            job_id = 'b' * 32
            (remote_jobs.INDEX / f'{job_id}.json').write_text(json.dumps({
                'job_id': job_id, 'host': 'host_a', 'pid': 123,
                'remote_dir': '/tmp/gemini-mcp-hub-jobs/' + job_id}), encoding='utf-8')
            encoded_two = base64.b64encode('你'.encode('utf-8')[:2]).decode('ascii')
            encoded_all = base64.b64encode('你'.encode('utf-8')).decode('ascii')
            with patch.object(remote_jobs, '_ssh', side_effect=[f'EXIT=RUNNING\nSIZE=3\nLOG\n{encoded_two}', f'EXIT=0\nSIZE=3\nLOG\n{encoded_all}']):
                first = call('get_remote_job', job_id=job_id, max_bytes=2)
                second = call('get_remote_job', job_id=job_id, offset=first['next_offset'])
            self.assertEqual(first['next_offset'], 0)
            self.assertEqual(second['log'], '你')

    def test_npz_inspection_and_bounded_slice(self):
        p = self.root / 'trajectory.npz'
        np.savez_compressed(p, values=np.arange(60, dtype=np.float32).reshape(10, 6),
                            metadata_json=np.array('{"accepted": false}'))
        info = call('inspect_npz', path=str(p))
        self.assertEqual(info['arrays'][0]['shape'], [10, 6])
        self.assertEqual(info['arrays'][1]['value'], {'accepted': False})
        part = call('read_npz_slice', path=str(p), array_name='values', start=2,
                    count=2, columns=[1, 3])
        self.assertEqual(part['values'], [[13.0, 15.0], [19.0, 21.0]])
        with self.assertRaises(RuntimeError):
            call('read_npz_slice', path=str(p), array_name='values', count=11)

    def test_png_returns_image_content(self):
        p = self.root / 'sample.png'
        p.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lS8AAAAASUVORK5CYII='))
        result = asyncio.run(mcp.call_tool('view_png', {'path': str(p)}))
        self.assertFalse(result.is_error)
        self.assertEqual(result.content[0].type, 'image')
        self.assertEqual(result.content[0].mime_type, 'image/png')

    def test_mp4_contact_sheet_returns_bounded_image(self):
        p = self.root / 'motion.mp4'
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-nostdin', '-v', 'error',
                        '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=8:duration=2',
                        '-c:v', 'mpeg4', str(p)], check=True, capture_output=True,
                       timeout=15)
        result = asyncio.run(mcp.call_tool('inspect_video_frames',
                                           {'path': str(p), 'frame_count': 8,
                                            'start_seconds': 0.5, 'end_seconds': 1.5}))
        self.assertFalse(result.is_error)
        self.assertEqual(result.content[0].type, 'image')
        self.assertEqual(result.content[0].mime_type, 'image/jpeg')
        raw = base64.b64decode(result.content[0].data)
        with PILImage.open(__import__('io').BytesIO(raw)) as sheet:
            self.assertEqual(sheet.size, (1280, 408))
        with self.assertRaisesRegex(RuntimeError, 'frame_count'):
            call('inspect_video_frames', path=str(p), frame_count=25)
        with self.assertRaisesRegex(RuntimeError, 'time range'):
            call('inspect_video_frames', path=str(p), start_seconds=1.5,
                 end_seconds=0.5)


if __name__ == '__main__':
    unittest.main()

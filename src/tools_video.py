"""Bounded MP4 contact sheets returned as MCP image content."""
import io
import math
import re
import subprocess

import imageio_ffmpeg
from PIL import Image as PILImage, ImageDraw
from mcp.server.mcpserver import Image, MCPServer

from security import resolve_safe_path, tool_errors

MAX_VIDEO_BYTES = 200 * 1024 * 1024
MAX_VIDEO_SECONDS = 600
MAX_WINDOW_SECONDS = 120
FRAME_WIDTH = 320
FRAME_HEIGHT = 180
LABEL_HEIGHT = 24
_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def _duration_seconds(ffmpeg: str, path: str) -> float:
    # FFmpeg reports container duration during input probing, then exits because
    # no output was requested. The exit code is therefore intentionally ignored.
    probe = subprocess.run([ffmpeg, '-nostdin', '-hide_banner', '-i', path],
                           capture_output=True, timeout=10)
    match = _DURATION.search(probe.stderr.decode('utf-8', errors='replace'))
    if not match:
        raise ValueError('Could not determine MP4 duration')
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _contact_sheet(path: str, frame_count: int, start_seconds: float,
                   end_seconds: float | None) -> Image:
    target = resolve_safe_path(path)
    if target.suffix.lower() != '.mp4' or not target.is_file():
        raise ValueError('Expected an existing .mp4 file inside an allowed workspace')
    if target.stat().st_size > MAX_VIDEO_BYTES:
        raise ValueError('MP4 exceeds 200 MiB')
    if isinstance(frame_count, bool) or not 4 <= frame_count <= 24:
        raise ValueError('frame_count must be between 4 and 24')
    if not math.isfinite(start_seconds) or start_seconds < 0:
        raise ValueError('start_seconds must be a finite nonnegative number')
    if end_seconds is not None and not math.isfinite(end_seconds):
        raise ValueError('end_seconds must be finite')

    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    duration = _duration_seconds(ffmpeg, str(target))
    if duration <= 0 or duration > MAX_VIDEO_SECONDS:
        raise ValueError('MP4 duration must be between 0 and 600 seconds')
    end = duration if end_seconds is None else min(end_seconds, duration)
    if start_seconds >= duration or end <= start_seconds:
        raise ValueError('Select a time range inside the video with end_seconds > start_seconds')
    window = end - start_seconds
    if window > MAX_WINDOW_SECONDS:
        raise ValueError('Select at most 120 seconds with start_seconds and end_seconds')

    # Decode once. The fixed scale bounds memory and MCP response size.
    filter_chain = (f'fps={frame_count / window:.8f},'
                    f'scale={FRAME_WIDTH}:{FRAME_HEIGHT}:force_original_aspect_ratio=decrease,'
                    f'pad={FRAME_WIDTH}:{FRAME_HEIGHT}:(ow-iw)/2:(oh-ih)/2')
    argv = [ffmpeg, '-nostdin', '-v', 'error', '-ss', str(start_seconds),
            '-i', str(target), '-t', str(window), '-vf', filter_chain,
            '-frames:v', str(frame_count), '-pix_fmt', 'rgb24',
            '-f', 'rawvideo', 'pipe:1']
    decoded = subprocess.run(argv, capture_output=True, timeout=30)
    if decoded.returncode != 0:
        detail = decoded.stderr.decode('utf-8', errors='replace')[-1000:]
        raise ValueError(f'FFmpeg could not decode MP4: {detail}')
    frame_bytes = FRAME_WIDTH * FRAME_HEIGHT * 3
    if len(decoded.stdout) % frame_bytes:
        raise ValueError('FFmpeg returned an incomplete video frame')
    actual_count = len(decoded.stdout) // frame_bytes
    if actual_count == 0:
        raise ValueError('No frames found in the selected time range')

    columns = min(4, actual_count)
    rows = math.ceil(actual_count / columns)
    sheet = PILImage.new('RGB', (columns * FRAME_WIDTH,
                                 rows * (FRAME_HEIGHT + LABEL_HEIGHT)), '#202020')
    draw = ImageDraw.Draw(sheet)
    for index in range(actual_count):
        offset = index * frame_bytes
        frame = PILImage.frombytes('RGB', (FRAME_WIDTH, FRAME_HEIGHT),
                                   decoded.stdout[offset:offset + frame_bytes])
        x = (index % columns) * FRAME_WIDTH
        y = (index // columns) * (FRAME_HEIGHT + LABEL_HEIGHT)
        sheet.paste(frame, (x, y))
        timestamp = start_seconds + index * window / frame_count
        draw.text((x + 6, y + FRAME_HEIGHT + 4), f'{timestamp:.2f} s', fill='white')
    output = io.BytesIO()
    sheet.save(output, format='JPEG', quality=82, optimize=True)
    return Image(data=output.getvalue(), format='jpeg')


def register_video_tools(mcp: MCPServer) -> None:
    @mcp.tool()
    @tool_errors
    def inspect_video_frames(path: str, frame_count: int = 16,
                             start_seconds: float = 0,
                             end_seconds: float | None = None) -> Image:
        """Return a timestamped MP4 contact sheet as an MCP image. Default 16 frames; 4-24 allowed. Select a short time range to inspect fast motion more closely. Requires client support for MCP image results."""
        return _contact_sheet(path, frame_count, start_seconds, end_seconds)

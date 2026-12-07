"""Bounded, read-only access to trajectory arrays and diagnostic images."""
import json
import math
from pathlib import Path

import numpy as np
from mcp.server.mcpserver import Image, MCPServer

from security import resolve_safe_path, tool_errors

MAX_NPZ_BYTES = 50 * 1024 * 1024
MAX_MEMBER_BYTES = 100 * 1024 * 1024


def _open_npz(path: str):
    target = resolve_safe_path(path)
    if target.suffix.lower() != '.npz' or not target.is_file():
        raise ValueError('Expected an existing .npz file inside an allowed workspace')
    if target.stat().st_size > MAX_NPZ_BYTES:
        raise ValueError('NPZ exceeds 50 MiB')
    archive = np.load(target, allow_pickle=False)
    if not isinstance(archive, np.lib.npyio.NpzFile):
        archive.close()
        raise ValueError('Not a valid NPZ archive')
    for member in archive.zip.infolist():
        if member.file_size > MAX_MEMBER_BYTES:
            archive.close()
            raise ValueError(f'Array {member.filename} exceeds 100 MiB uncompressed')
    return target, archive


def _scalar(value):
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float):
        return round(value, 6) if math.isfinite(value) else str(value)
    return value


def register_data_tools(mcp: MCPServer) -> None:
    @mcp.tool()
    @tool_errors
    def inspect_npz(path: str) -> dict:
        """List NPZ arrays, shapes and dtypes; show small metadata without dumping trajectories."""
        target, archive = _open_npz(path)
        try:
            arrays = []
            for name in archive.files:
                arr = archive[name]
                item = {'name': name, 'shape': list(arr.shape), 'dtype': str(arr.dtype)}
                if name == 'metadata_json' and arr.ndim == 0:
                    raw = str(arr.item())
                    item['value'] = json.loads(raw) if len(raw) <= 8000 else raw[:8000]
                elif arr.size <= 32 and arr.nbytes <= 4096:
                    item['values'] = arr.tolist()
                arrays.append(item)
            return {'path': str(target), 'arrays': arrays}
        finally:
            archive.close()

    @mcp.tool()
    @tool_errors
    def read_npz_slice(path: str, array_name: str, start: int = 0,
                       count: int = 3, columns: list[int] | None = None) -> dict:
        """Read a bounded slice from a named NPZ array and optionally select columns."""
        target, archive = _open_npz(path)
        try:
            if array_name not in archive.files:
                raise ValueError(f'Unknown array {array_name}; available: {archive.files}')
            arr = archive[array_name]
            if arr.dtype.hasobject:
                raise ValueError('Object arrays are not supported')
            if arr.ndim == 0:
                value = arr.item()
                if isinstance(value, str) and len(value) > 8000:
                    value = value[:8000]
                return {'path': str(target), 'array': array_name, 'value': _scalar(value)}
            if arr.ndim > 2:
                raise ValueError(f'Array has {arr.ndim} dimensions; only 1D and 2D slices are supported')
            if start < 0 or count < 1 or count > 10 or start >= len(arr):
                raise ValueError('Use start within the array and count between 1 and 10')
            end = min(len(arr), start + count)
            if arr.ndim == 2:
                if columns is None:
                    selected = list(range(min(arr.shape[1], 32)))
                else:
                    selected = columns
                    if not selected or len(selected) > 32 or len(set(selected)) != len(selected) or any(c < 0 or c >= arr.shape[1] for c in selected):
                        raise ValueError('Select 1-32 distinct columns within array bounds')
                chunk = arr[start:end, selected]
            else:
                if columns is not None:
                    raise ValueError('columns is only valid for 2D arrays')
                selected = None
                chunk = arr[start:end]
            values = [[_scalar(v) for v in row] for row in chunk] if arr.ndim == 2 else [_scalar(v) for v in chunk]
            return {'path': str(target), 'array': array_name, 'shape': list(arr.shape),
                    'start': start, 'next_start': end, 'columns': selected,
                    'columns_omitted': arr.ndim == 2 and columns is None and arr.shape[1] > 32,
                    'values': values}
        finally:
            archive.close()

    @mcp.tool()
    @tool_errors
    def view_png(path: str) -> Image:
        """Return one diagnostic PNG as image content, such as a contact sheet. Gemini client support must be tested."""
        target = resolve_safe_path(path)
        if target.suffix.lower() != '.png' or not target.is_file():
            raise ValueError('Expected an existing .png file inside an allowed workspace')
        if target.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('PNG exceeds 2 MiB; resize it before viewing')
        with target.open('rb') as source:
            if source.read(8) != b'\x89PNG\r\n\x1a\n':
                raise ValueError('Invalid PNG header')
        return Image(path=target)

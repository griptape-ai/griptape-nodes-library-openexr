"""Run the header reader outside the engine's interpreter."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import numpy as np
import OpenEXR
from griptape_nodes.files.file import File, FileLoadError
from griptape_nodes.utils.async_utils import cancel_subprocess, to_thread

from griptape_nodes_openexr.exr.header_protocol import HeaderRead, decode_header

_TIMEOUT_SECONDS = 30
_MAX_RESPONSE_BYTES = 192 * 1024 * 1024
_MAX_ERROR_BYTES = 64 * 1024
_CHUNK_BYTES = 64 * 1024

# In-process libraries can have dependencies on a library-specific import path
# even when sys.executable is the app's interpreter. Replay only the roots the
# worker needs, including when the library is loaded from a source checkout.
_BOOTSTRAP = (
    "import runpy, sys; "
    "sys.path[:0] = sys.argv[1:4]; "
    "sys.argv = ['header_worker', sys.argv[4]]; "
    "runpy.run_module('griptape_nodes_openexr.exr.header_worker', run_name='__main__')"
)


def _command(path: str) -> list[str]:
    library = str(Path(__file__).absolute().parents[2])
    if OpenEXR.__file__ is None:
        raise RuntimeError("Cannot locate the installed OpenEXR binding")
    openexr = str(Path(OpenEXR.__file__).absolute().parent)
    numpy = str(Path(np.__file__).absolute().parents[1])
    return [sys.executable, "-I", "-c", _BOOTSTRAP, library, openexr, numpy, path]


def _resolve_local_path(path: str) -> str:
    try:
        resolved = File(path).resolve()
    except FileLoadError as error:
        raise RuntimeError(str(error)) from error
    if not Path(resolved).is_absolute():
        raise RuntimeError(f"EXR header inspection requires a local file: '{path}'")
    return resolved


async def _read_bounded(stream: asyncio.StreamReader, limit: int) -> bytes:
    result = bytearray()
    while chunk := await stream.read(_CHUNK_BYTES):
        if len(result) + len(chunk) > limit:
            raise RuntimeError(f"EXR header worker response exceeded {limit} bytes")
        result.extend(chunk)
    return bytes(result)


async def _drain(stream: asyncio.StreamReader) -> None:
    while await stream.read(_CHUNK_BYTES):
        pass


async def _stop_worker(process: asyncio.subprocess.Process) -> None:
    # Drain both pipes during termination so a full pipe cannot prevent wait()
    # from completing. Discard the unread data instead of accumulating it.
    assert process.stdout is not None and process.stderr is not None
    await asyncio.gather(
        _drain(process.stdout), _drain(process.stderr), cancel_subprocess(process, "EXR header worker")
    )


async def _launch(path: str) -> asyncio.subprocess.Process:
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(*_command(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    )
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        # The OS may have created a child before the launch future returns it.
        try:
            process = await spawn
        except OSError:
            pass
        else:
            await _stop_worker(process)
        raise


async def _read_worker(path: str) -> bytes:
    process = await _launch(path)
    assert process.stdout is not None and process.stderr is not None
    stdout = asyncio.create_task(_read_bounded(process.stdout, _MAX_RESPONSE_BYTES))
    stderr = asyncio.create_task(_read_bounded(process.stderr, _MAX_ERROR_BYTES))
    try:
        payload, diagnostics = await asyncio.gather(stdout, stderr)
        if await process.wait() != 0:
            detail = diagnostics.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"EXR header worker failed for '{path}': {detail or process.returncode}")
        return payload
    finally:
        if not stdout.done() or not stderr.done() or process.returncode is None:
            stdout.cancel()
            stderr.cancel()
            await asyncio.gather(stdout, stderr, return_exceptions=True)
            await _stop_worker(process)


async def read_header_async(path: str) -> HeaderRead:
    """Resolve a source and read its header in a cancellable child process."""
    data = await _read_worker_with_timeout(path)
    return await to_thread(decode_header, data)


async def _read_worker_with_timeout(path: str) -> bytes:
    resolved = await to_thread(_resolve_local_path, path)
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            return await _read_worker(resolved)
    except TimeoutError as error:
        raise RuntimeError(f"EXR header worker timed out for '{path}'") from error
    except OSError as error:
        raise RuntimeError(f"Could not start EXR header worker for '{path}': {error}") from error


def read_header(path: str) -> HeaderRead:
    """Read through the same worker protocol for callers without a running loop."""
    return asyncio.run(read_header_async(path))

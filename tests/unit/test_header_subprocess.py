"""Exercise worker failure and cancellation with real child processes."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from griptape_nodes_openexr.exr import header_subprocess as reader


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("print('not a response')", "Invalid EXR header worker response"),
        ("print('{\"version\":99}')", "Unknown header worker protocol version"),
        ("print('bad header', file=__import__('sys').stderr); raise SystemExit(3)", "bad header"),
        ("print('x' * 2048)", "exceeded"),
        ("__import__('time').sleep(30)", "timed out"),
    ],
)
async def test_worker_failures_are_scan_errors(script: str, message: str) -> None:
    with (
        patch.object(reader, "_command", return_value=[sys.executable, "-c", script]),
        patch.object(reader, "_MAX_RESPONSE_BYTES", 1024),
        patch.object(reader, "_TIMEOUT_SECONDS", 1),
    ):
        with pytest.raises(RuntimeError, match=message):
            await reader.read_header_async("source.exr")


@pytest.mark.asyncio
async def test_worker_startup_failure_is_a_scan_error(tmp_path: Path) -> None:
    with patch.object(reader, "_command", return_value=[str(tmp_path / "missing interpreter")]):
        with pytest.raises(RuntimeError, match="Could not start EXR header worker"):
            await reader.read_header_async("source.exr")


@pytest.mark.asyncio
@pytest.mark.parametrize("during_startup", [True, False], ids=["startup", "reading"])
async def test_cancel_terminates_and_reaps_child(during_startup: bool) -> None:
    created = asyncio.Event()
    finish_start = asyncio.Event()
    processes: list[asyncio.subprocess.Process] = []
    launch = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        process = await launch(*args, **kwargs)
        processes.append(process)
        created.set()
        if during_startup:
            await finish_start.wait()
        return process

    with (
        patch.object(reader, "_command", return_value=[sys.executable, "-c", "__import__('time').sleep(30)"]),
        patch.object(reader.asyncio, "create_subprocess_exec", side_effect=capture),
    ):
        task = asyncio.create_task(reader.read_header_async("source.exr"))
        try:
            await asyncio.wait_for(created.wait(), timeout=5)
            task.cancel()
            if during_startup:
                # The child exists but create_subprocess_exec has not returned it yet.
                await asyncio.sleep(0)
                assert not task.done()
            finish_start.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            assert processes[0].returncode is not None
        finally:
            finish_start.set()
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.wait()

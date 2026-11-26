"""The header worker uses the same parser and returns its typed descriptors."""

from pathlib import Path

import pytest

from griptape_nodes_openexr.exr.exr_io import scan_exr_header
from griptape_nodes_openexr.exr.header_metadata import header_metadata_values
from griptape_nodes_openexr.exr.header_subprocess import read_header, read_header_async

DATA = Path(__file__).parents[1] / "data"


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", ["multi_part.exr", "tiled.exr", "vector_attributes.exr", "infinity_attributes.exr"])
async def test_subprocess_matches_in_process_header(fixture: str) -> None:
    path = str(DATA / fixture)
    expected = scan_exr_header(path)

    result = await read_header_async(path)

    assert result.data == expected
    assert result.metadata == tuple(header_metadata_values(part.header) for part in expected.parts)


def test_sync_subprocess_reports_unreadable_file(tmp_path: Path) -> None:
    path = str(tmp_path / "missing.exr")

    with pytest.raises(RuntimeError, match="missing.exr"):
        read_header(path)

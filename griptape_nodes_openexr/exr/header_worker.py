"""Read one EXR header in a process with no engine context."""

import sys

from griptape_nodes_openexr.exr.exr_io import scan_resolved_exr_header
from griptape_nodes_openexr.exr.header_protocol import encode_header


def main() -> int:
    try:
        response = encode_header(scan_resolved_exr_header(sys.argv[1]))
    except (IndexError, OSError, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    sys.stdout.buffer.write(response.encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

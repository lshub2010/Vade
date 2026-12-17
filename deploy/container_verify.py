"""Check the local Linux release before extracting any of its contents."""
from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path


def verified(archive: Path, expected: str) -> bool:
    if not re.fullmatch("[0-9a-fA-F]{64}", expected):
        return False
    with archive.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected.lower()


if __name__ == "__main__":
    if not verified(Path("/tmp/vade-core.tar.gz"), os.environ.get("VADE_ARCHIVE_SHA256", "")):
        sys.exit("Missing or incorrect VADE_ARCHIVE_SHA256")

import os
import shutil
import subprocess
import tempfile

import pytest

# Keep the persistent drive memory out of the real project during tests.
# `setdefault` alone is not enough: an explicitly empty value would defeat it and
# write throwaway drive records into the user's real .state/drives.json.
if not os.environ.get("MUSICSAVER_STATE_DIR"):
    os.environ["MUSICSAVER_STATE_DIR"] = tempfile.mkdtemp(prefix="musicsaver-state-")

# Tests must never reach out to Deezer/YouTube for metadata; individual
# enrichment tests instantiate MetadataLookup with their own fake fetcher.
os.environ.setdefault("MUSICSAVER_METADATA", "off")


@pytest.fixture
def client():
    """A TestClient with one persistent event loop (so background jobs run)."""
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def wav_file(tmp_path):
    """A 1-second 440 Hz stereo WAV generated with ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not available")
    path = tmp_path / "tone.wav"
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostdin", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-ar", "44100", "-ac", "2", str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _isolate_api_state():
    """Clear in-memory API caches/limits so tests don't leak into each other."""
    import api

    from unittest.mock import patch

    api._track_cache.clear()
    api._hits.clear()
    # No playlist results by default: tests never reach the real Spotify API.
    with patch.object(api, "search_playlists_cc", return_value=[]):
        yield
    api._track_cache.clear()
    api._hits.clear()

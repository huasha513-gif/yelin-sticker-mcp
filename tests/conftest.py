import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ENV_KEYS = ("STICKER_HOME", "STICKER_CONFIG", "STICKER_LIBRARY_DIR", "STICKER_MINE_DIR", "STICKER_NOTO_DIR",
            "STICKER_THUMBS_DIR", "STICKER_STATE_DIR", "STICKER_WEBHOOK_URL", "STICKER_WEBHOOK_TOKEN",
            "STICKER_WEBHOOK_HEADER", "STICKER_WEBHOOK_EMBED", "STICKER_WEBHOOK_ALLOW_HTTP", "XDG_DATA_HOME",
            "XDG_CONFIG_HOME")


@pytest.fixture()
def clean_env(tmp_path, monkeypatch):
    """Every test runs against a fresh temporary home; no real config or sticker folder is touched."""
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    monkeypatch.setenv("STICKER_CONFIG", str(tmp_path / "no-config.json"))
    monkeypatch.setenv("STICKER_HOME", str(tmp_path / "home"))
    return monkeypatch


@pytest.fixture()
def mod(tmp_path, clean_env):
    import sticker_mcp
    m = importlib.reload(sticker_mcp)
    for p in (m.LIBRARY, m.MINE, m.NOTO, m.THUMBS, m.STATE):
        assert str(p).startswith(str(tmp_path))
    return m

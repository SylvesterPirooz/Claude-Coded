"""WikiGacha -> Tabletop Simulator 2.0 deck skinner.

Modules:
    backup   decrypt a WikiGacha .wgbak export
    cards    CardView + normalize() (the text rules of the site's card face)
    art      download/cache card art
    render   card faces, back, logo and 10x7 sprite sheets
    ttscli   wrapper around the TTS 2.0 `tts` command-line tool
    build    manifest, incremental sheets, uploads, the Skinner object
"""

__version__ = "0.1.0"

from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PKG_DIR.parent
CACHE_DIR = PROJECT_DIR / ".wgtts-cache"
SKINNER_LUA = PKG_DIR / "skinner.lua"
USER_AGENT = "WikiGachaTTS/0.1 (personal hobby tool)"


class WGTTSError(Exception):
    """An expected, user-facing error: printed without a traceback."""

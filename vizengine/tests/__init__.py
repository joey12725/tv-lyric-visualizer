"""Shared skip conditions. ``scripts/setup.sh`` builds libprojectM and fetches the preset pack into
third_party/; without them the tests that render or read pack presets are skipped, not failed."""

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
HAVE_PROJECTM = (_ROOT / "third_party" / "projectm" / "install" / "lib" / "libprojectM-4.so").exists()
HAVE_PACK = (_ROOT / "third_party" / "presets" / "cream-of-the-crop").is_dir()
HAVE_CENSUS = (_ROOT / "vizengine" / "data" / "census.json").is_file()
NEEDS_BUILD = "run scripts/setup.sh first (libprojectM and the preset pack are not in git)"

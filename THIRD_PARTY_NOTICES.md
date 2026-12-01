# Third-party notices

This repository's own code, documentation, original presets (`vizengine/data/milk/*.milk`) and
images are MIT licensed (see `LICENSE`). The parts below are third-party. Most are **not in this
repository**: `scripts/setup.sh` downloads them into `third_party/` (git-ignored) on your machine,
under their own terms.

## Downloaded by scripts/setup.sh (not redistributed here)

| Component | Source | Licence |
|---|---|---|
| projectM (libprojectM 4.2-dev, pinned commit) | https://github.com/projectM-visualizer/projectm | LGPL-2.1. Built from source as a shared library and loaded at run time; our changes are in `patches/` under the LGPL-2.1. projectM bundles projectm-eval and GLM (MIT). |
| "Cream of the Crop" MilkDrop preset pack (pinned commit) | https://github.com/projectM-visualizer/presets-cream-of-the-crop | Presets by their many authors, curated by ISOSCELES. The pack's `LICENSE.md` says the presets were released without a specific licence and are treated as public domain; authors can ask the projectM team for removal. |
| MilkDrop texture pack (pinned commit) | https://github.com/projectM-visualizer/presets-milkdrop-texture-pack | As distributed by the projectM team with MilkDrop's original textures. |
| Fonts: Roboto Flex, Anton, Big Shoulders, Unbounded, Fraunces, Caveat, Archivo, Nunito, Noto Sans | https://github.com/google/fonts | SIL Open Font License 1.1 (each family's `OFL.txt` is copied next to it). |
| ConceptNet Numberbatch 19.08, ConceptNet 5.7 assertions (optional theme tables) | https://github.com/commonsense/conceptnet-numberbatch, https://github.com/commonsense/conceptnet5 | CC BY-SA 4.0. The tables built from them in `third_party/models/semantics/` are CC BY-SA 4.0 too, with a `NOTICE`. |
| WordNet 3.0 via NLTK data (optional theme tables) | https://wordnet.princeton.edu/ | WordNet 3.0 licence (permissive, keep the notice). |

## Optional lyric alignment (scripts/setup_align.sh)

Installs PyTorch and torchaudio (BSD-style), Demucs (MIT) and uroman into `.venv-align`. On first
use torchaudio downloads the **MMS_FA** forced-alignment model, whose weights Meta released under
**CC BY-NC 4.0 (non-commercial)**, and Demucs downloads `htdemucs` (MIT). Nothing here is
redistributed; if you need commercial use, leave alignment off (`"align": false`, the default in
`config/example.json`).

## Vendored in this repository

| Files | Source | Licence |
|---|---|---|
| `portal/data/vader_lexicon.txt` | VADER, C.J. Hutto and Eric Gilbert, https://github.com/cjhutto/vaderSentiment | MIT (`portal/data/VADER_LICENSE.txt`) |
| `portal/data/valence_sources/AFINN-en-165.txt` | Finn Årup Nielsen, https://github.com/fnielsen/afinn | Apache-2.0 (`AFINN-LICENSE.txt`); the 2011 AFINN-111 readme said ODbL 1.0, recorded in `portal/data/README.md` |
| `portal/data/valence_sources/labMT-1.0.txt` | Dodds et al., PLoS ONE 2011, Data Set S1 | Creative Commons Attribution (`labMT-LICENSE.txt`) |
| `portal/data/valence_sources/glasgow-norms.csv` | Scott et al., Behavior Research Methods 2019 | CC BY 4.0 (`glasgow-LICENSE.txt`) |
| `portal/data/valence.tsv` | Built from the four lists above by `scripts/build_valence.py` | Derived data; credit as above |
| `android/gradle/wrapper/gradle-wrapper.jar` | Gradle | Apache-2.0 |

## Python and Android dependencies (installed, not vendored)

Python (from `pyproject.toml`, with their own dependencies): moderngl and glcontext (MIT), numpy
(BSD-3-Clause and others), freetype-py (BSD; FreeType is FTL or GPLv2), uharfbuzz (Apache-2.0;
HarfBuzz is "Old MIT"), Pillow (MIT-CMU), aiohttp (Apache-2.0 and MIT), PyYAML (MIT), aiosendspin
(Apache-2.0; pulls in zeroconf, LGPL-2.1-or-later, used unmodified as a library), paho-mqtt
(EPL-2.0 or BSD-3-Clause, used under BSD-3-Clause), cryptography (Apache-2.0 or BSD-3-Clause),
orjson (Apache-2.0 or MIT, with MPL-2.0 parts). All are compatible with using them from MIT code.

Android: AndroidX and Jetpack Compose (Apache-2.0), OkHttp (Apache-2.0), kotlinx.coroutines
(Apache-2.0), JUnit 4 (EPL-1.0, tests only), org.json (public domain, tests only).

System tools the hub runs as separate programs: FFmpeg (LGPL or GPL depending on the build),
librsvg's `rsvg-convert` (LGPL-2.1+), Android platform tools' `adb` (Apache-2.0).

## Not included

No lyrics, song audio, album art, captured songs, preset-pack renders or trademarked logos are in
this repository. Lyrics are fetched at run time from Music Assistant or LRCLIB and cached locally
in `cache/` (git-ignored). The demo song in `vizengine/demo.py` is synthesised, with original lyric
text written for this project.

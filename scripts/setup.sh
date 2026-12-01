#!/usr/bin/env bash
# Idempotent setup: builds the pinned libprojectM, fetches presets, textures and OFL fonts.
#
#   third_party/projectm/{src,build,install}   libprojectM 4.2-dev at $PM_COMMIT (+ patches/*.patch)
#   third_party/presets/cream-of-the-crop      preset pack
#   third_party/presets/textures               MilkDrop texture pack
#   third_party/fonts/<family>/*.ttf + OFL.txt fonts (flat symlinks in third_party/fonts/ too)
#   third_party/models/semantics               theme tables for lyric emphasis (optional)
#
# Re-running is cheap: every step checks a stamp and skips when nothing changed.
# Force a projectM rebuild with:  FORCE=1 scripts/setup.sh
# Skip the optional theme tables (about 1 GB of downloads):  SKIP_SEMANTICS=1 scripts/setup.sh
#
# Nothing fetched here is committed: projectM (LGPL-2.1), the preset and texture packs (their own
# licences, see THIRD_PARTY_NOTICES.md), Google Fonts (SIL OFL 1.1) and the theme tables
# (CC BY-SA 4.0 / WordNet licence) all land in third_party/, which is git-ignored.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TP="$ROOT/third_party"
PM_REPO="https://github.com/projectM-visualizer/projectm"
PM_COMMIT="9e26f5b5bf89b015f197a16a61bcb21f4946d985"   # master, 4.2.0-dev, 2026-11-20
PRESETS_REPO="https://github.com/projectM-visualizer/presets-cream-of-the-crop"
PRESETS_COMMIT="0180df21f5e0bd39b9060cc5de420ed2f1f9e509"
TEXTURES_REPO="https://github.com/projectM-visualizer/presets-milkdrop-texture-pack"
TEXTURES_COMMIT="6368812f27bc747b517218fbf89d21d59afce4d9"
FONTS_REPO="https://github.com/google/fonts"
JOBS="${JOBS:-$(nproc)}"

log() { printf '\n== %s\n' "$*" >&2; }

mkdir -p "$TP/projectm" "$TP/presets" "$TP/fonts"

# --------------------------------------------------------------------------- projectM
build_projectm() {
  local src="$TP/projectm/src" build="$TP/projectm/build" inst="$TP/projectm/install"
  local stamp="$inst/.stamp"

  if [ ! -d "$src/.git" ]; then
    log "cloning projectM"
    git clone --no-checkout "$PM_REPO" "$src"
  fi
  if ! git -C "$src" cat-file -e "$PM_COMMIT^{commit}" 2>/dev/null; then
    git -C "$src" fetch origin "$PM_COMMIT" || git -C "$src" fetch origin
  fi

  # Signature of what the install should have been built from.
  local want="$PM_COMMIT"
  if compgen -G "$ROOT/patches/*.patch" >/dev/null; then
    want="$want $(cat "$ROOT"/patches/*.patch | sha256sum | cut -d' ' -f1)"
  fi
  if [ -z "${FORCE:-}" ] && [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$want" ] \
     && [ -e "$inst/lib/libprojectM-4.so" ]; then
    log "projectM up to date ($PM_COMMIT)"
    return
  fi

  log "checking out $PM_COMMIT and applying patches"
  git -C "$src" checkout -q --force --detach "$PM_COMMIT"
  git -C "$src" clean -qfd -e vendor/projectm-eval
  git -C "$src" submodule update --init --recursive
  if compgen -G "$ROOT/patches/*.patch" >/dev/null; then
    for p in "$ROOT"/patches/*.patch; do
      echo "  applying $(basename "$p")" >&2
      git -C "$src" apply --whitespace=nowarn "$p"
    done
  fi

  log "building projectM"
  cmake -S "$src" -B "$build" \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX="$inst" \
    -DBUILD_SHARED_LIBS=ON \
    -DENABLE_SDL_UI=OFF \
    -DBUILD_TESTING=OFF \
    -DBUILD_DOCS=OFF \
    -DENABLE_PLAYLIST=OFF \
    -DENABLE_SYSTEM_PROJECTM_EVAL=OFF \
    -DENABLE_SYSTEM_GLM=OFF >&2
  cmake --build "$build" -j "$JOBS" >&2
  rm -rf "$inst/lib" "$inst/include"
  cmake --install "$build" >&2
  echo "$want" > "$stamp"
}

# --------------------------------------------------------------------------- presets
clone_shallow() {  # url dest commit
  if [ ! -d "$2/.git" ]; then
    log "cloning $1"
    rm -rf "$2"
    git clone --depth 1 "$1" "$2"
  fi
  if [ -n "${3:-}" ] && [ "$(git -C "$2" rev-parse HEAD)" != "$3" ]; then
    log "pinning $(basename "$2") to $3"
    git -C "$2" fetch --depth 1 origin "$3" && git -C "$2" checkout -q --detach "$3"
  fi
}

# --------------------------------------------------------------------------- fonts
# google/fonts directory names (all under ofl/). Variable fonts unless noted.
FONT_DIRS=(robotoflex anton bigshouldersdisplay bigshoulders unbounded fraunces caveat archivo nunito notosans)
FONT_REQUIRED=(robotoflex anton unbounded fraunces caveat archivo nunito notosans)

fetch_fonts() {
  local dest="$TP/fonts" missing=0 d
  for d in "${FONT_REQUIRED[@]}"; do
    compgen -G "$dest/$d/*.ttf" >/dev/null && [ -f "$dest/$d/OFL.txt" ] || missing=1
  done
  compgen -G "$dest/bigshoulders*/*.ttf" >/dev/null || missing=1
  if [ "$missing" = 0 ]; then
    log "fonts present"
  else
    log "fetching fonts (sparse checkout of google/fonts)"
    local tmp="$TP/.fonts-src"
    rm -rf "$tmp"
    git clone --depth 1 --filter=blob:none --sparse "$FONTS_REPO" "$tmp" >&2
    git -C "$tmp" sparse-checkout set "${FONT_DIRS[@]/#/ofl/}" >&2
    for d in "${FONT_DIRS[@]}"; do
      [ -d "$tmp/ofl/$d" ] || continue
      mkdir -p "$dest/$d"
      # Upright + italic TTFs at the family root (skip static/ instances), plus the licence.
      find "$tmp/ofl/$d" -maxdepth 1 -name '*.ttf' -exec cp -f {} "$dest/$d/" \;
      cp -f "$tmp/ofl/$d/OFL.txt" "$dest/$d/OFL.txt"
    done
    rm -rf "$tmp"
  fi
  # Flat convenience symlinks: third_party/fonts/<File>.ttf -> <family>/<File>.ttf
  local f
  for f in "$dest"/*/*.ttf; do
    ln -sfn "$(basename "$(dirname "$f")")/$(basename "$f")" "$dest/$(basename "$f")"
  done
  for d in "${FONT_REQUIRED[@]}"; do
    compgen -G "$dest/$d/*.ttf" >/dev/null || { echo "missing font family: $d" >&2; exit 1; }
  done
  compgen -G "$dest/bigshoulders*/*.ttf" >/dev/null || { echo "missing font family: bigshoulders" >&2; exit 1; }
}

# --------------------------------------------------------------------------- theme tables
# Numberbatch + ConceptNet + WordNet, built into third_party/models/semantics.
# Optional: without the tables, emphasis falls back to the sung title, valence and held words.
# Raw downloads are deleted after a good build unless KEEP_SEMANTICS_SRC=1.
# BUILD must match scripts/build_semantics_data.py.
SEM_BUILD=1
SEM_NB_URL="https://conceptnet.s3.amazonaws.com/downloads/2019/numberbatch/numberbatch-en-19.08.txt.gz"
SEM_NB_SHA="90e57611eb71077ada9fd0b011fd0206de8ec13d035aced40b81b1a4d549c6a2"
SEM_CN_URL="https://s3.amazonaws.com/conceptnet/downloads/2019/edges/conceptnet-assertions-5.7.0.csv.gz"
SEM_CN_SHA="accd65fe94038584295574ddc26e1500c1919c8c4532bf771811cafd0948af7e"
SEM_WN_URL="https://raw.githubusercontent.com/nltk/nltk_data/gh-pages/packages/corpora/wordnet.zip"
SEM_WN_SHA="cbda5ea6eef7f36a97a43d4a75f85e07fccbb4f23657d27b4ccbc93e2646ab59"

fetch_semantics() {
  local dest="$TP/models/semantics" src="$TP/semantics-src" py="$ROOT/.venv/bin/python"
  if [ -f "$dest/STAMP.json" ] && [ -f "$dest/meta.json" ] && [ -f "$dest/vec.i8.npy" ] \
     && grep -q "\"build\": ${SEM_BUILD}" "$dest/STAMP.json"; then
    log "theme tables present"
    return 0
  fi
  if [ ! -x "$py" ]; then
    echo "warning: no .venv, theme tables not built (emphasis falls back to the title)" >&2
    return 0
  fi
  mkdir -p "$src" "$dest"
  _sem_get() {
    # $1 url  $2 sha  $3 filename
    local url="$1" sha="$2" name="$3"
    if [ -f "$src/$name" ] && echo "$sha  $src/$name" | sha256sum -c --status; then
      return 0
    fi
    curl -fsSL -A "tv-lyric-visualizer/0.1" -o "$src/$name.part" "$url" \
      && mv -f "$src/$name.part" "$src/$name" \
      || { rm -f "$src/$name.part"; return 1; }
    echo "$sha  $src/$name" | sha256sum -c --status || return 1
  }
  log "fetching theme sources (Numberbatch, ConceptNet, WordNet)"
  _sem_get "$SEM_NB_URL" "$SEM_NB_SHA" "numberbatch-en-19.08.txt.gz" \
    && _sem_get "$SEM_CN_URL" "$SEM_CN_SHA" "conceptnet-assertions-5.7.0.csv.gz" \
    && _sem_get "$SEM_WN_URL" "$SEM_WN_SHA" "wordnet.zip" \
    || { echo "warning: could not fetch theme sources (emphasis falls back to the title)" >&2; return 0; }
  log "building theme tables"
  "$py" -I "$ROOT/scripts/build_semantics_data.py" \
    || { echo "warning: theme build failed (emphasis falls back to the title)" >&2; return 0; }
  if [ "${KEEP_SEMANTICS_SRC:-0}" != "1" ]; then
    rm -f "$src/numberbatch-en-19.08.txt.gz" "$src/conceptnet-assertions-5.7.0.csv.gz" \
          "$src/wordnet.zip" "$src/numberbatch-en-19.08.txt.gz.part" \
          "$src/conceptnet-assertions-5.7.0.csv.gz.part" "$src/wordnet.zip.part"
  fi
}

build_projectm
clone_shallow "$PRESETS_REPO" "$TP/presets/cream-of-the-crop" "$PRESETS_COMMIT"
clone_shallow "$TEXTURES_REPO" "$TP/presets/textures" "$TEXTURES_COMMIT"
fetch_fonts
if [ "${SKIP_SEMANTICS:-0}" = "1" ]; then log "theme tables skipped (SKIP_SEMANTICS=1)"; else fetch_semantics; fi

log "done"
echo "libprojectM : $TP/projectm/install/lib/libprojectM-4.so" >&2
echo "presets     : $(find "$TP/presets/cream-of-the-crop" -name '*.milk' | wc -l) .milk files" >&2
echo "textures    : $(find "$TP/presets/textures" -type f \( -iname '*.jpg' -o -iname '*.png' -o -iname '*.bmp' -o -iname '*.tga' -o -iname '*.dds' \) | wc -l) files" >&2
echo "fonts       : $(find "$TP/fonts" -mindepth 2 -name '*.ttf' | wc -l) ttf files" >&2
echo "theme tables: $([ -f "$TP/models/semantics/meta.json" ] && echo present || echo missing)" >&2

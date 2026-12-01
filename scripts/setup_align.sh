#!/usr/bin/env bash
# The lyric alignment worker's own virtualenv (torch, torchaudio, Demucs, uroman): word times for
# line-timed lyrics from the live audio (portal/align.py, aligner/). About 6 GB with CUDA wheels;
# the models (MMS_FA 1.2 GB, htdemucs 80 MB) download on first use into ~/.cache/torch.
# Without this virtualenv the hub runs as before, with line timing.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
uv venv --python 3.12 .venv-align
uv pip install --python .venv-align/bin/python torch torchaudio demucs soundfile numpy uroman
.venv-align/bin/python -c "import torchaudio; torchaudio.pipelines.MMS_FA.get_model(with_star=True); from demucs.pretrained import get_model; get_model('htdemucs'); print('alignment models ready')"

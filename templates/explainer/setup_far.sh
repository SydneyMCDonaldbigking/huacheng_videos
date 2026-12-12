#!/usr/bin/env bash
# One-time setup of the 画城 explainer renderer on the Grok Bot computer (run by a job script from relay.py).
#
#   bash setup_far.sh [/workspace/huacheng_render]
#
# Installs under that folder only: micromamba, a Python 3.12 env with numpy/pillow/pyyaml/ffmpeg (conda-forge) and
# Playwright, and Playwright's Chromium (in $ROOT/ms-playwright). Chromium needs some system libraries; Playwright
# installs them with apt (root or sudo), and if Playwright does not know this Linux, Debian's own chromium package
# brings the same libraries. Writes env.json, which job scripts read to skip this step next time.
set -euo pipefail
ROOT="${1:-/workspace/huacheng_render}"
mkdir -p "$ROOT"/{bin,store,cache/shots,code,jobs,relay}
cd "$ROOT"
export PLAYWRIGHT_BROWSERS_PATH="$ROOT/ms-playwright"

SUDO=$([ "$(id -u)" = 0 ] || echo sudo)
if [ ! -x bin/micromamba ]; then
  # The download is a .tar.bz2: unpack it with bzip2, else with the system Python, else install bzip2 first.
  curl -fLs https://micro.mamba.pm/api/micromamba/linux-64/latest -o micromamba.tar.bz2
  if command -v bzip2 >/dev/null; then
    tar -xjf micromamba.tar.bz2 -C "$ROOT" bin/micromamba
  elif command -v python3 >/dev/null; then
    python3 -c "import sys, tarfile; tarfile.open(sys.argv[1]).extract('bin/micromamba', sys.argv[2])" micromamba.tar.bz2 "$ROOT"
  else
    $SUDO apt-get update && $SUDO apt-get install -y bzip2
    tar -xjf micromamba.tar.bz2 -C "$ROOT" bin/micromamba
  fi
  rm -f micromamba.tar.bz2
  chmod +x bin/micromamba
fi
[ -x env/bin/python ] || bin/micromamba create -y -p "$ROOT/env" -c conda-forge --override-channels \
  python=3.12 numpy pillow pyyaml ffmpeg pip
# Plain grep reads all of ffmpeg's output; grep -q would close the pipe early, and under pipefail the SIGPIPE fails it.
env/bin/ffmpeg -hide_banner -encoders 2>/dev/null | grep libx264 >/dev/null || { echo "ffmpeg has no libx264"; exit 1; }
env/bin/pip install --quiet "playwright==1.55.0"
if ! env/bin/python -m playwright install --with-deps chromium; then
  $SUDO apt-get update && $SUDO apt-get install -y chromium
  env/bin/python -m playwright install chromium
fi

cat > env.json <<JSON
{"python": "$(env/bin/python -c 'import platform; print(platform.python_version())')",
 "ffmpeg": "$(env/bin/ffmpeg -version | head -1)",
 "playwright": "$(env/bin/python -m playwright --version)",
 "cpus": $(nproc), "memory_gb": $(free -g | awk '/Mem:/ {print $2}'),
 "set_up": "$(date '+%Y-%m-%d %H:%M:%S')"}
JSON
cat env.json
echo "ok: $ROOT is ready"

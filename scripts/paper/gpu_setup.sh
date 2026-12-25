#!/usr/bin/env bash
# Set up a Linux GPU machine (or a Colab runtime) without sudo: Ollama, EnergyPlus,
# a Python venv and one Ollama server per GPU. Safe to run again.
#
# Usage: gpu_setup.sh ROOT [--servers N] [--models "tag tag ..."]
# Everything is written under ROOT. Afterwards: source ROOT/env.sh
# CORES_PER_SERVER=16 pins server i to cores 16i..16i+15.
set -euo pipefail

OLLAMA_VERSION=0.40.22
EPLUS_VERSION=25.1.0
EPLUS_BUILD=68a4a7c774
BASE_PORT=11434

usage() { sed -n '2,8p' "$0"; exit 2; }
[ $# -ge 1 ] || usage
ROOT=$1; shift
SERVERS=1
MODELS=""
while [ $# -gt 0 ]; do
  case $1 in
    --servers) SERVERS=$2; shift 2 ;;
    --models) MODELS=$2; shift 2 ;;
    *) usage ;;
  esac
done
REPO=$(cd "$(dirname "$0")/../.." && pwd)
mkdir -p "$ROOT"
ROOT=$(cd "$ROOT" && pwd)
mkdir -p "$ROOT"/{downloads,models,logs,run,home,uv-cache,cuda_cache}

need_tool() {  # need_tool name: install with apt only when running as root (Colab)
  command -v "$1" >/dev/null && return 0
  if [ "$(id -u)" = 0 ] && command -v apt-get >/dev/null; then
    apt-get update -qq && apt-get install -y -qq "$1" >/dev/null
  else
    echo "missing tool: $1" >&2; exit 1
  fi
}
fetch() {  # fetch url file
  [ -s "$2" ] && return 0
  curl -fL --retry 3 -sS -o "$2.part" "$1"
  mv "$2.part" "$2"
}

# Ollama standalone build, checked against the release's checksum file.
if [ "$("$ROOT/ollama/bin/ollama" -v 2>&1 | grep -c "$OLLAMA_VERSION")" = 0 ]; then
  need_tool zstd
  base=https://github.com/ollama/ollama/releases/download/v$OLLAMA_VERSION
  tarball=ollama-linux-amd64.tar.zst
  fetch "$base/$tarball" "$ROOT/downloads/$tarball"
  fetch "$base/sha256sum.txt" "$ROOT/downloads/ollama-sha256sum.txt"
  (cd "$ROOT/downloads" && grep " \(\./\)\?$tarball\$" ollama-sha256sum.txt | sha256sum -c -)
  rm -rf "$ROOT/ollama"; mkdir -p "$ROOT/ollama"
  zstd -dc "$ROOT/downloads/$tarball" | tar -x -C "$ROOT/ollama"
fi

# EnergyPlus: the Ubuntu 24.04 build on 24.04, otherwise the 22.04 one.
EPLUS_DIR=$ROOT/EnergyPlus-25-1-0
if [ ! -x "$EPLUS_DIR/energyplus" ]; then
  release=$(. /etc/os-release && echo "${VERSION_ID:-}")
  [ "$release" = 24.04 ] || release=22.04
  name=EnergyPlus-$EPLUS_VERSION-$EPLUS_BUILD-Linux-Ubuntu$release-x86_64
  fetch "https://github.com/NatLabRockies/EnergyPlus/releases/download/v$EPLUS_VERSION/$name.tar.gz" \
    "$ROOT/downloads/$name.tar.gz"
  rm -rf "$EPLUS_DIR" "$ROOT/eplus.tmp"; mkdir -p "$ROOT/eplus.tmp"
  tar -xzf "$ROOT/downloads/$name.tar.gz" -C "$ROOT/eplus.tmp"
  mv "$ROOT/eplus.tmp/$name" "$EPLUS_DIR"
  rmdir "$ROOT/eplus.tmp"
  echo "$name" > "$EPLUS_DIR/build.txt"
fi

# EnergyPlus links against libX11. On machines without it, unpack the Ubuntu
# packages under ROOT (apt with private state directories needs no root).
SYSLIBS=$ROOT/sysroot/usr/lib/x86_64-linux-gnu
eplus_missing() { LD_LIBRARY_PATH=$SYSLIBS ldd "$EPLUS_DIR/libenergyplusapi.so" | grep -q "not found"; }
if eplus_missing; then
  apt=(apt-get -q -o Dir::State::Lists="$ROOT/apt/lists" -o Dir::Cache="$ROOT/apt/cache" -o Debug::NoLocking=1)
  mkdir -p "$ROOT"/apt/{lists/partial,cache/archives/partial,debs} "$ROOT/sysroot"
  "${apt[@]}" update > "$ROOT/logs/apt.log" 2>&1
  (cd "$ROOT/apt/debs" && "${apt[@]}" download libx11-6 libxcb1 libxau6 libxdmcp6 libbsd0 libmd0 >> "$ROOT/logs/apt.log" 2>&1)
  for deb in "$ROOT"/apt/debs/*.deb; do dpkg-deb -x "$deb" "$ROOT/sysroot"; done
  if eplus_missing; then echo "EnergyPlus still has missing libraries" >&2; exit 1; fi
fi

export UV_CACHE_DIR=$ROOT/uv-cache
command -v uv >/dev/null || python3 -m pip install -q uv
[ -x "$ROOT/venv/bin/python" ] || uv venv -q --python "$(command -v python3)" "$ROOT/venv"
uv pip install -q --python "$ROOT/venv/bin/python" -r "$REPO/requirements-colab.txt"

cat > "$ROOT/env.sh" <<EOF
export HOME="$ROOT/home"
export PATH="$ROOT/venv/bin:$ROOT/ollama/bin:\$PATH"
export OLLAMA_MODELS="$ROOT/models"
export LD_LIBRARY_PATH="$SYSLIBS\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
export ENERGYPLUS_DIR="$EPLUS_DIR"
export EPLUS_PATH="$EPLUS_DIR"
export PYTHONPATH="$REPO/src:$EPLUS_DIR"
EOF

up() { curl -fsS -m 3 "http://127.0.0.1:$1/api/version" >/dev/null 2>&1; }
ours() { [ -f "$ROOT/run/ollama_$1.pid" ] && kill -0 "$(cat "$ROOT/run/ollama_$1.pid")" 2>/dev/null; }
for ((i = 0; i < SERVERS; i++)); do
  port=$((BASE_PORT + i))
  if up "$port"; then
    ours "$i" || { echo "port $port is served by a process this script did not start" >&2; exit 1; }
    continue
  fi
  pin=()
  if [ -n "${CORES_PER_SERVER:-}" ]; then
    pin=(taskset -c "$((i * CORES_PER_SERVER))-$(((i + 1) * CORES_PER_SERVER - 1))")
  fi
  # Without a kernel cache every model load compiles the GPU kernels again and
  # the first request after it is very slow. Some images switch the cache off.
  cache=(CUDA_CACHE_DISABLE=0 CUDA_CACHE_PATH="$ROOT/cuda_cache" CUDA_CACHE_MAXSIZE=4294967296)
  echo "$(date +%FT%T) server $i start: ${cache[*]}" | tee -a "$ROOT/logs/ollama_$i.log"
  env "${cache[@]}" HOME=$ROOT/home CUDA_VISIBLE_DEVICES=$i OLLAMA_HOST=127.0.0.1:$port OLLAMA_MODELS=$ROOT/models \
    OLLAMA_NUM_PARALLEL=1 OLLAMA_MAX_LOADED_MODELS=1 \
    nohup setsid ${pin[@]+"${pin[@]}"} "$ROOT/ollama/bin/ollama" serve >> "$ROOT/logs/ollama_$i.log" 2>&1 < /dev/null &
  echo $! > "$ROOT/run/ollama_$i.pid"
  for _ in $(seq 60); do up "$port" && break; sleep 1; done
  up "$port" || { echo "ollama server $i did not start, see $ROOT/logs/ollama_$i.log" >&2; exit 1; }
done

for model in $MODELS; do
  HOME=$ROOT/home OLLAMA_HOST=127.0.0.1:$BASE_PORT "$ROOT/ollama/bin/ollama" pull "$model" 2>&1 | tail -n 1
done

nvidia-smi
echo "python: $("$ROOT/venv/bin/python" --version 2>&1)"
echo "energyplus: $(cat "$EPLUS_DIR/build.txt" 2>/dev/null)"
echo "ollama: $(curl -fsS "http://127.0.0.1:$BASE_PORT/api/version")"
curl -fsS "http://127.0.0.1:$BASE_PORT/api/tags" | "$ROOT/venv/bin/python" -c '
import json, sys
for m in sorted(json.load(sys.stdin)["models"], key=lambda m: m["name"]):
    print("digest:", m["name"], m["digest"][:12], m["digest"])'

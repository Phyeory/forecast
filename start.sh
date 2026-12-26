#!/usr/bin/env bash
set -e
# macOS launchd default soft fd limit is 256 — live sessions (WS + RPC subs +
# per-insert SQLite conns) exhaust it under feed bursts, surfacing as
# sqlite3.OperationalError: unable to open database file (2026-11-06 20:35).
ulimit -n 65536
cd "$(dirname "$0")/backend"
# Isolated EVM recording corpus + feed telemetry DBs.  One server serves every
# enabled EVM market (Base / Robinhood / BSC adapters side by side) from this
# single corpus; the dashboard's default "unseen" selector maps to
# PUMPCHART_PRICE_DB, so without this a plain ./start.sh opens the empty
# default DB instead of the EVM tokens.
: "${PUMPCHART_PRICE_DB:=$PWD/data/autofeed_evm_price.db}"
: "${PUMPCHART_ORIGINAL_DB:=$PWD/data/autofeed_evm_original.db}"
: "${PUMPCHART_FEED_DB:=$PWD/data/autofeed_evm_feed.db}"
export PUMPCHART_PRICE_DB PUMPCHART_ORIGINAL_DB PUMPCHART_FEED_DB
if [ ! -d ".venv" ]; then
  echo "Creating virtual environment…"
  python3 -m venv .venv
fi
source .venv/bin/activate
# NixOS: PyPI wheels (numpy, numba/llvmlite, scipy, …) dlopen libstdc++.so.6,
# libgomp.so.1.0.0 and libz.so.1, which are not on NixOS's default loader path
# (an extension module's dependencies do not inherit the Nix Python
# interpreter's RUNPATH). Add the Nix store copies to LD_LIBRARY_PATH only
# when the venv Python can't already load them (macOS / regular distros are
# left untouched).
if [ -d /nix/store ] && ! python -c '
import ctypes
for _lib in ("libstdc++.so.6", "libgomp.so.1.0.0", "libz.so.1"):
    ctypes.CDLL(_lib)
' >/dev/null 2>&1; then
  for _lib in \
    /nix/store/*-gcc-*-lib/lib/libstdc++.so.6 \
    /nix/store/*-gcc-*-lib/lib/libgomp.so.1.0.0 \
    /nix/store/*-zlib-*/lib/libz.so.1; do
    [ -e "$_lib" ] || continue
    _dir=${_lib%/*}
    case ":${LD_LIBRARY_PATH:-}:" in
      *":$_dir:"*) ;;
      *) export LD_LIBRARY_PATH="${LD_LIBRARY_PATH:+$LD_LIBRARY_PATH:}$_dir" ;;
    esac
  done
fi
pip install -q --upgrade pip
pip install -q -r requirements.txt
echo ""
echo "  pump-chart → http://localhost:8000"
echo ""
python main.py

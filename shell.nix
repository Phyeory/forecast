{ pkgs ? import <nixpkgs> { } }:
let
  runtimeLibs = with pkgs; [
    stdenv.cc.cc.lib
    zlib
    openssl
    sqlite
  ];
  py = pkgs.python314;
in
pkgs.mkShell {
  name = "pump-chart-market";
  packages = [
    py
    pkgs.git
    pkgs.curl
    pkgs.gnumake
    pkgs.pkg-config
  ];
  shellHook = ''
    export PUMPCHART_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
    # NixOS: PyPI wheels (numpy/scipy/numba) dlopen libstdc++/libgomp/zlib,
    # which are not on the default loader path.  The Nix shell supplies them.
    export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath runtimeLibs}:''${LD_LIBRARY_PATH:-}"
    # Self-contained per-worktree virtualenv.  Reuse an existing one with
    # PUMPCHART_VENV=/path/to/venv (e.g. the main checkout's backend/.venv)
    # to avoid a fresh pip install in every worktree.
    VENV="''${PUMPCHART_VENV:-$PUMPCHART_ROOT/backend/.venv}"
    export PUMPCHART_VENV="$VENV"
    if [ ! -d "$VENV" ]; then
      echo "[nix-shell] creating self-contained venv at $VENV"
      python3 -m venv "$VENV"
      "$VENV/bin/pip" install -q --upgrade pip
      "$VENV/bin/pip" install -q -r "$PUMPCHART_ROOT/backend/requirements.txt"
    fi
    export PUMPCHART_PY="$VENV/bin/python"
    echo "[nix-shell] branch=$(git -C "$PUMPCHART_ROOT" branch --show-current 2>/dev/null || echo '?')  python=$PUMPCHART_PY"
    echo "[nix-shell] pytest: cd $PUMPCHART_ROOT/backend && $PUMPCHART_PY -m pytest <tests> -q"
  '';
}

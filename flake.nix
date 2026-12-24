{
  description = "pump-chart — market pipelines (one branch per venue, self-contained Nix dev environment)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "aarch64-linux" "x86_64-linux" "aarch64-darwin" "x86_64-darwin" ];
      forAll = (import nixpkgs.lib).genAttrs systems;
    in {
      devShells = forAll (system:
        let
          pkgs = import nixpkgs { inherit system; };
          runtimeLibs = with pkgs; [ stdenv.cc.cc.lib zlib openssl sqlite ];
          py = pkgs.python314;
        in {
          default = pkgs.mkShell {
            name = "pump-chart-market";
            packages = [ py pkgs.git pkgs.curl pkgs.gnumake pkgs.pkg-config ];
            shellHook = ''
              export PUMPCHART_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
              export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath runtimeLibs}:''${LD_LIBRARY_PATH:-}"
              VENV="''${PUMPCHART_VENV:-$PUMPCHART_ROOT/backend/.venv}"
              export PUMPCHART_VENV="$VENV"
              if [ ! -d "$VENV" ]; then
                echo "[nix] creating self-contained venv at $VENV"
                python3 -m venv "$VENV"
                "$VENV/bin/pip" install -q --upgrade pip
                "$VENV/bin/pip" install -q -r "$PUMPCHART_ROOT/backend/requirements.txt"
              fi
              export PUMPCHART_PY="$VENV/bin/python"
              echo "[nix] branch=$(git -C "$PUMPCHART_ROOT" branch --show-current 2>/dev/null || echo '?')  python=$PUMPCHART_PY"
            '';
          };
        });
    };
}

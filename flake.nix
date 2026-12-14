{
  description = "Dev shell for the kitchen lifecycle model (spock and z3); nothing shipped imports it";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { nixpkgs, ... }:
    let
      systems = [
        "aarch64-darwin"
        "x86_64-linux"
      ];
      spockVersion = "0.13.0";
      spockArchives = {
        aarch64-darwin = {
          asset = "spock-aarch64-apple-darwin.tar.gz";
          hash = "sha256-8/KVqTAoljhjepHNaHDxS76UxxiVfohYkFzIoRi08Uc=";
        };
        x86_64-linux = {
          asset = "spock-x86_64-unknown-linux-musl.tar.gz";
          hash = "sha256-OTdilPK+PZlBq/umO+ZXs1bIR1aH8DMP6ZQT5mqrqNI=";
        };
      };
    in
    {
      devShells = nixpkgs.lib.genAttrs systems (
        system:
        let
          pkgs = import nixpkgs { inherit system; };
          archive = spockArchives.${system};
          spock = pkgs.stdenvNoCC.mkDerivation {
            pname = "spock";
            version = spockVersion;
            src = pkgs.fetchurl {
              url = "https://github.com/leostera/spock/releases/download/v${spockVersion}/${archive.asset}";
              inherit (archive) hash;
            };
            # The archive holds the bare `spock` binary with no top-level directory.
            sourceRoot = ".";
            dontConfigure = true;
            dontBuild = true;
            dontStrip = true;
            installPhase = ''
              runHook preInstall
              install -Dm755 spock "$out/bin/spock"
              runHook postInstall
            '';
            meta.mainProgram = "spock";
          };
        in
        {
          default = pkgs.mkShell {
            packages = [
              spock
              pkgs.z3
            ];
          };
        }
      );
    };
}

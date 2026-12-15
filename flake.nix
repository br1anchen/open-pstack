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
      spockVersion = "0.18.0";
      spockArchives = {
        aarch64-darwin = {
          asset = "spock-aarch64-apple-darwin.tar.gz";
          hash = "sha256-yz/Qo57dmMHQQazg71r+3INuYHn3FF2IrqLOVdN+xMA=";
        };
        x86_64-linux = {
          asset = "spock-x86_64-unknown-linux-musl.tar.gz";
          hash = "sha256-965cp5pzhjYevDm2CSDtQ45qhnmGfP6q4ujvuoVvCO4=";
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

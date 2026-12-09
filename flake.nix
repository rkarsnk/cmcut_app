{
  description = "cmcut: EPGStation録画TSのCMカット＋エンコードを行う常駐WebUIコンテナ(NixOSモジュール)";

  inputs = {
    # NixOS-Server-configに合わせる(利用側では inputs.nixpkgs.follows = "nixpkgs" を推奨)。
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
  };

  outputs =
    { self, nixpkgs }:
    let
      lib = nixpkgs.lib;
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      # このflake自身のソースツリーから、コンテナに必要なもの(Dockerfile・comskip.ini・app/)
      # だけを取り出したストアパス。README等の変更でパスが変わらないよう絞り込んでいる。
      cmcutSrc = builtins.path {
        name = "cmcut-app-src";
        path = self;
        filter =
          path: type:
          let
            rel = lib.removePrefix (toString self + "/") (toString path);
            base = baseNameOf path;
          in
          (rel == "Dockerfile" || rel == "comskip.ini" || rel == "app" || lib.hasPrefix "app/" rel)
          && base != "__pycache__"
          && !(lib.hasSuffix ".pyc" base);
      };
    in
    {
      nixosModules.cmcut = import ./nixos-module.nix { inherit cmcutSrc; };
      nixosModules.default = self.nixosModules.cmcut;

      # アプリのソースツリー(Dockerfile・comskip.ini・app/)を参照するためのパッケージ。
      packages = forAllSystems (pkgs: {
        cmcut-app = pkgs.runCommand "cmcut-app" { } ''
          cp -r ${cmcutSrc} $out
        '';
        default = self.packages.${pkgs.stdenv.hostPlatform.system}.cmcut-app;
      });
    };
}

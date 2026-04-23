{
  description = "Development shell for the T02 printer service";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    { nixpkgs, ... }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in
    {
      devShells = forAllSystems (
        system:
        let
          pkgs = import nixpkgs { inherit system; };
          python = pkgs.python312.withPackages (
            ps: with ps; [
              bleak
              dbus-fast
              fastapi
              pillow
              python-multipart
              qrcode
              uvicorn
            ]
          );
        in
        {
          default = pkgs.mkShell {
            packages = [
              python
              pkgs.acl
              pkgs.bluez
            ];
          };
        }
      );
    };
}

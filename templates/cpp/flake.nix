{
  description = "cpp: clang/gcc, cmake, ninja, ccache, gdb, lldb (A.5)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";

  outputs =
    { nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
    in
    {
      devShells.${system}.default = pkgs.mkShell {
        packages = [
          # Обёртка clangd из clang-tools знает пути к заголовкам C++.
          # Она должна идти раньше одноимённого бинарника из clang.
          pkgs.clang-tools
          pkgs.clang
          pkgs.gcc
          pkgs.cmake
          pkgs.ninja
          pkgs.ccache
          pkgs.gdb
          pkgs.lldb
        ];
      };
    };
}

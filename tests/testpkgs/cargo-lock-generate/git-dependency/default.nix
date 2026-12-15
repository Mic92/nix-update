{
  rustPlatform,
  fetchFromGitHub,
}:

rustPlatform.buildRustPackage rec {
  pname = "hestia";
  version = "3.0.1";

  src = fetchFromGitHub {
    owner = "Mic92";
    repo = "hestia";
    rev = "v${version}";
    hash = "sha256-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=";
  };

  cargoLock = {
    lockFile = ./Cargo.lock;
    outputHashes = {
      "harmonia-file-core-3.0.1" = "sha256-EEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE=";
    };
  };
}

{
  stdenv,
  fetchFromBitbucket,
  isSnapshot,
}:

let
  # Why this package? No reason, I just found a small package that uses tags
  # for release by grepping through nixpkgs for fetchFromBitbucket.
  owner = "natemaia";
  repo = "dk";
  # The snapshot rev is an untagged commit on master.
  version = if (isSnapshot) then "1.9-unstable-2023-10-21" else "2.2";
  rev = if (isSnapshot) then "8112a2e658cc78d955b84e313995e4cecb9dec57" else "v2.2";
in
stdenv.mkDerivation rec {
  pname = repo;
  inherit version;
  src = fetchFromBitbucket {
    inherit
      owner
      repo
      version
      rev
      ;
    # dont care about hash
    hash = "sha256-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=";
  };
}

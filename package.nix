{
  lib,
  stdenv,
  python3,
  python315,
  pkg-config,
  runCommand,
  glib,
  packagekit,
  nix,
  nix-search,
  packagekitSrc,
}:
let
  backendName = "nix-profile";

  python = python315;

  # nixpkgs installs PackageKit's Python module only for its default python3.
  # It is pure Python, so copy it instead of building a second PackageKit.
  packagekitPython = python.pkgs.toPythonModule (
    runCommand "python-packagekit-${packagekit.version}" { } ''
      mkdir -p $out/${python.sitePackages}/packagekit
      cp ${packagekit}/${python3.sitePackages}/packagekit/*.py $out/${python.sitePackages}/packagekit/
    ''
  );

  # Python backend as a proper Python application
  pythonBackend = python.pkgs.buildPythonApplication {
    pname = "packagekit-backend-nix-profile";
    version = "1.0.0";
    pyproject = true;

    src = lib.cleanSourceWith {
      src = ./.;
      filter =
        path: type:
        let
          baseName = baseNameOf path;
        in
        baseName != ".git" && baseName != "result" && baseName != "__pycache__";
    };

    build-system = [ python.pkgs.setuptools ];

    dependencies = [ packagekitPython ];

    makeWrapperArgs = [
      "--prefix"
      "PATH"
      ":"
      "${lib.makeBinPath [
        nix
        nix-search
      ]}"
    ];

    meta.mainProgram = "nix_profile_backend";
  };

  # C shim library
  cBackend = stdenv.mkDerivation {
    pname = "packagekit-backend-nix-profile-shim";
    version = "1.0.0";

    src = lib.cleanSourceWith {
      src = ./.;
      filter = path: type: (baseNameOf path) == "pk-backend-nix-profile.c";
    };

    nativeBuildInputs = [ pkg-config ];
    buildInputs = [
      glib
      packagekit
    ];

    buildPhase = ''
      ${stdenv.cc}/bin/cc -shared -fPIC \
        $(pkg-config --cflags glib-2.0 packagekit-glib2) \
        -I${packagekitSrc}/src \
        -I$(pkg-config --variable=includedir packagekit-glib2)/packagekit/packagekit-glib2 \
        -DPK_COMPILATION \
        -DG_LOG_DOMAIN=\"PackageKit-Backend-nix-profile\" \
        -o libpk_backend_nix-profile.so \
        pk-backend-nix-profile.c \
        $(pkg-config --libs glib-2.0 packagekit-glib2)
    '';

    installPhase = ''
      mkdir -p $out/lib/packagekit-backend
      cp libpk_backend_nix-profile.so $out/lib/packagekit-backend/
    '';

    dontStrip = true;
  };
in
stdenv.mkDerivation {
  pname = "packagekit-backend-nix-profile";
  version = "1.0.0";

  dontUnpack = true;

  passthru = { inherit packagekitPython; };

  installPhase = ''
    mkdir -p $out/lib/packagekit-backend
    mkdir -p $out/share/PackageKit/helpers/${backendName}

    # Link C backend
    ln -s ${cBackend}/lib/packagekit-backend/*.so $out/lib/packagekit-backend/

    # Link Python backend (the wrapped executable)
    ln -s ${pythonBackend}/bin/nix_profile_backend $out/share/PackageKit/helpers/${backendName}/nix_profile_backend.py
  '';

  meta = with lib; {
    description = "PackageKit backend for Nix profile management";
    license = licenses.gpl2Plus;
    platforms = platforms.linux;
  };
}

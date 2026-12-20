"""Build and exercise the desktop application on the native OS. No release upload."""

import hashlib
import platform
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"


def run(*args, cwd=ROOT, timeout=900):
    subprocess.run(args, check=True, cwd=cwd, timeout=timeout)


def self_test(executable):
    # Launch from an unrelated directory, as Finder or Explorer would.
    with TemporaryDirectory(prefix="BioManager test ") as folder:
        run(executable, "--smoke-test", cwd=folder, timeout=120)
        run(executable, "--smoke-test", "--english", cwd=folder, timeout=120)
        if list(Path(folder).iterdir()):
            raise RuntimeError("Application wrote to the launch directory")
        print("Verified packaged launch in Chinese and English")


def mac_image():
    app = DIST / "BioManager.app"
    executable = app / "Contents/MacOS/BioManager"
    arch = platform.machine()
    run("lipo", executable, "-verify_arch", arch)
    run("codesign", "--verify", "--deep", "--strict", app)
    self_test(executable)
    image = DIST / f"BioManager-macOS-{arch}.dmg"
    with TemporaryDirectory() as folder:
        # ditto preserves the framework symlinks and the ad-hoc signature.
        run("ditto", app, Path(folder) / app.name)
        (Path(folder) / "Applications").symlink_to("/Applications")
        run("hdiutil", "create", "-ov", "-volname", "BioManager", "-fs", "HFS+",
            "-srcfolder", folder, "-format", "UDZO", image)
    run("hdiutil", "verify", image)
    return image


def main():
    run(sys.executable, "tools/prepare_ocr.py")
    run(sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "build.spec")
    if sys.platform == "darwin":
        package = mac_image()
    elif sys.platform == "win32":
        package = DIST / "BioManager.exe"
        self_test(package)
    else:
        # Linux can validate the shared spec locally without producing a Mac/Windows binary.
        self_test(DIST / "BioManager/BioManager")
        return
    digest = hashlib.sha256()
    with package.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    package.with_suffix(package.suffix + ".sha256").write_text(
        f"{digest.hexdigest()}  {package.name}\n", encoding="ascii", newline="\n",
    )
    print(f"Verified {package}")


if __name__ == "__main__":
    main()

# PyInstaller spec. Run from a clean build environment on the target OS.
import sys
from pathlib import Path

root = Path(SPECPATH)
sys.path.insert(0, str(root / "tools"))
from prepare_ocr import prepare

# Direct PyInstaller invocations must verify the same models as build_desktop.py.
ocr_files = prepare(offline=True)
analysis = Analysis(
    [str(root / "app/app.py")],
    pathex=[str(root)],
    datas=[
        ("db/schema.sql", "db"),
        ("resources/icons/app.png", "resources/icons"),
        *((str(file), "resources/tessdata") for file in ocr_files),
        ("csl/gb-t-7714-2015.csl", "csl"),
        ("LICENSE", "."),
    ],
)
pyz = PYZ(analysis.pure)

if sys.platform == "win32":
    exe = EXE(
        pyz, analysis.scripts, analysis.binaries, analysis.datas,
        name="BioManager", console=False, upx=False, icon="resources/icons/app.ico",
    )
else:
    exe = EXE(
        pyz, analysis.scripts, exclude_binaries=True, name="BioManager",
        console=False, upx=False,
    )
    dist = COLLECT(exe, analysis.binaries, analysis.datas, name="BioManager", upx=False)
    if sys.platform == "darwin":
        bundle = BUNDLE(
            dist, name="BioManager.app", icon="resources/icons/app.png",
            bundle_identifier="io.github.yliu-xjtu.biomanager",
            version="1.0.0",
            info_plist={
                "CFBundleDisplayName": "BioManager",
                "NSHighResolutionCapable": True,
                "LSMinimumSystemVersion": "14.0",
                "NSDocumentsFolderUsageDescription": "打开用户选择的文献库和论文附件。",
                "NSDownloadsFolderUsageDescription": "导入用户选择的 PDF 和证书。",
                "NSDesktopFolderUsageDescription": "打开用户选择的桌面文献库和附件。",
            },
        )

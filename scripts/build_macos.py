#!/usr/bin/env python3
"""Build the native macOS application with system tools; installs nothing."""

import argparse
import plistlib
import platform
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "dist" / "拾片社区版.app"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=APP)
    args = parser.parse_args()
    application = args.output.resolve()
    compiler = shutil.which("swiftc")
    if not compiler:
        raise SystemExit("未找到 Swift 编译器，无法构建原生 macOS 应用。")
    executable = application / "Contents" / "MacOS" / "Shipian"
    if executable.exists():
        result = subprocess.run(["/usr/bin/pgrep", "-f", "^" + re.escape(str(executable)) + "$"],
                                stdout=subprocess.DEVNULL)
        if result.returncode != 1:
            raise SystemExit("目标应用正在运行或无法确认运行状态。请使用 --output 构建到另一个 .app 路径。")
    executable.parent.mkdir(parents=True, exist_ok=True)
    resources = application / "Contents" / "Resources"
    resources.mkdir(exist_ok=True)
    engine = resources / "Engine"
    engine.mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "app.py", engine / "app.py")
    temporary = executable.with_suffix(".new")
    sources = sorted(str(path) for path in (ROOT / "native").glob("*.swift"))
    subprocess.run([compiler, "-O", "-parse-as-library", "-target", platform.machine() + "-apple-macosx14.0",
                    "-module-cache-path", str(ROOT / ".runtime" / "swift-cache"),
                    *sources, "-o", str(temporary),
                    "-framework", "AppKit", "-framework", "SwiftUI"], check=True)
    temporary.replace(executable)
    metadata = {
        "CFBundleName": "拾片社区版", "CFBundleDisplayName": "拾片 · 社区版",
        "CFBundleIdentifier": "local.shipian.community",
        "CFBundleExecutable": "Shipian", "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "0.1.0", "CFBundleVersion": "1",
        "NSHighResolutionCapable": True, "LSMinimumSystemVersion": "14.0",
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    }
    icon = ROOT / "native" / "AppIcon.icns"
    if icon.exists():
        shutil.copyfile(icon, resources / "AppIcon.icns")
        metadata["CFBundleIconFile"] = "AppIcon"
    for name in ["LICENSE", "NOTICE", "LUCIDE-LICENSE"]:
        shutil.copyfile(ROOT / name, resources / name)
    with (application / "Contents" / "Info.plist").open("wb") as stream:
        plistlib.dump(metadata, stream)
    subprocess.run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(application)], check=True)
    print(application)


if __name__ == "__main__":
    main()

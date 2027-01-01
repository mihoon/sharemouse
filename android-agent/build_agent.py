"""Compile AgentMain.java into sharemouse-agent.dex using javac + Android d8."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> int:
    agent_dir = Path(__file__).resolve().parent
    root_dir = agent_dir.parent
    sdk = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk"
    android_jar = sdk / "platforms" / "android-35" / "android.jar"
    d8_bat = sdk / "build-tools" / "35.0.0" / "d8.bat"

    if not android_jar.is_file() or not d8_bat.is_file():
        print(f"Android SDK android-35 or build-tools 35.0.0 not found under {sdk}")
        return 1

    out_classes = agent_dir / "build" / "classes"
    out_dex_dir = agent_dir / "build" / "dex"
    shutil.rmtree(agent_dir / "build", ignore_errors=True)
    out_classes.mkdir(parents=True, exist_ok=True)
    out_dex_dir.mkdir(parents=True, exist_ok=True)

    src_file = agent_dir / "src" / "com" / "sharemouse" / "agent" / "AgentMain.java"

    # 1. Compile with javac (Java 11 bytecode target for broad Android compatibility)
    cmd_javac = [
        "javac",
        "-source", "11",
        "-target", "11",
        "-encoding", "UTF-8",
        "-cp", str(android_jar),
        "-d", str(out_classes),
        str(src_file),
    ]
    print("Running javac...")
    rc = subprocess.call(cmd_javac)
    if rc != 0:
        return rc

    class_files = [str(p) for p in out_classes.rglob("*.class")]
    # 2. Convert to DEX with d8
    cmd_d8 = [
        str(d8_bat),
        "--min-api", "26",
        "--lib", str(android_jar),
        "--output", str(out_dex_dir),
        *class_files,
    ]
    print("Running d8...")
    rc = subprocess.call(cmd_d8)
    if rc != 0:
        return rc

    classes_dex = out_dex_dir / "classes.dex"
    target_dex = root_dir / "pc-app" / "sharemouse-agent.dex"
    shutil.copy2(classes_dex, target_dex)
    print(f"Built native ADB agent DEX: {target_dex} ({target_dex.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

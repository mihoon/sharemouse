"""Build standalone Windows GUI executable (ShareMouse.exe) via PyInstaller."""

from __future__ import annotations

import shutil
import struct
import subprocess
import sys
from pathlib import Path

from PyQt6.QtCore import QBuffer, QIODevice, QPointF, Qt
from PyQt6.QtGui import QColor, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap


def generate_ico(ico_path: Path) -> None:
    """Create a sleek 256x256 PNG-embedded Windows .ico matching the Android adaptive icon."""
    app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    _ = app

    size = 256
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0.0, QColor("#2563EB"))
    grad.setColorAt(0.55, QColor("#4F46E5"))
    grad.setColorAt(1.0, QColor("#7C3AED"))

    p.setBrush(grad)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(12, 12, size - 24, size - 24, 56, 56)

    # Subtle top-right glow
    p.setBrush(QColor(255, 255, 255, 24))
    p.drawEllipse(120, -20, 170, 170)

    # Wireless Direct arcs (top-right)
    p.setBrush(Qt.BrushStyle.NoBrush)
    for r, alpha, width in [(96, 175, 11), (62, 220, 11), (30, 255, 11)]:
        p.setPen(QPen(QColor(165, 243, 252, alpha), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(188 - r, 68, r * 2, r * 2, 0 * 16, 90 * 16)

    # Soft shadow under cursor
    def make_cursor(ox: float, oy: float) -> QPainterPath:
        c = QPainterPath()
        c.moveTo(QPointF(ox + 68, oy + 62))
        c.lineTo(QPointF(ox + 68, oy + 186))
        c.lineTo(QPointF(ox + 102, oy + 152))
        c.lineTo(QPointF(ox + 132, oy + 206))
        c.lineTo(QPointF(ox + 152, oy + 195))
        c.lineTo(QPointF(ox + 122, oy + 141))
        c.lineTo(QPointF(ox + 170, oy + 141))
        c.closeSubpath()
        return c

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(15, 23, 42, 90))
    p.drawPath(make_cursor(6, 8))

    p.setPen(QPen(QColor("#0F172A"), 5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.setBrush(QColor("#FFFFFF"))
    p.drawPath(make_cursor(0, 0))
    p.end()

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    pix.save(buf, "PNG")
    png_bytes = bytes(buf.data())
    buf.close()

    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png_bytes), 6 + 16)
    ico_path.write_bytes(header + entry + png_bytes)


def main() -> int:
    pc_dir = Path(__file__).resolve().parent
    root_dir = pc_dir.parent
    ico_path = pc_dir / "sharemouse.ico"
    dex_path = pc_dir / "sharemouse-agent.dex"
    generate_ico(ico_path)

    dist_dir = pc_dir / "dist"
    build_dir = pc_dir / "build"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "ShareMouse",
        "--icon",
        str(ico_path),
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_dir),
        "--specpath",
        str(pc_dir),
        "--collect-all",
        "winrt",
        "--hidden-import",
        "winrt.windows.devices.wifidirect",
        "--hidden-import",
        "winrt.windows.devices.enumeration",
        "--hidden-import",
        "winrt.windows.networking",
        "--hidden-import",
        "winrt.windows.foundation",
        "--hidden-import",
        "winrt.windows.foundation.collections",
        "--hidden-import",
        "winrt.windows.security.credentials",
        "--hidden-import",
        "win32com.client",
        "--hidden-import",
        "pythoncom",
    ]
    if dex_path.is_file():
        cmd.extend(["--add-data", f"{dex_path};."])

    cmd.append(str(pc_dir / "main.py"))

    print("Running PyInstaller...")
    rc = subprocess.call(cmd, cwd=str(pc_dir))
    if rc != 0:
        return rc

    built_exe = dist_dir / "ShareMouse.exe"
    target_exe = root_dir / "ShareMouse.exe"
    shutil.copy2(built_exe, target_exe)
    print(f"Created standalone executable: {target_exe} ({target_exe.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

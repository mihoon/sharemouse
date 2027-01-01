# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

datas = [('G:\\내 드라이브\\프로그램 프로젝트\\sharemouse\\pc-app\\sharemouse-agent.dex', '.')]
binaries = []
hiddenimports = ['winrt.windows.devices.wifidirect', 'winrt.windows.devices.enumeration', 'winrt.windows.networking', 'winrt.windows.foundation', 'winrt.windows.foundation.collections', 'winrt.windows.security.credentials', 'win32com.client', 'pythoncom']
tmp_ret = collect_all('winrt')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['G:\\내 드라이브\\프로그램 프로젝트\\sharemouse\\pc-app\\main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ShareMouse',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['G:\\내 드라이브\\프로그램 프로젝트\\sharemouse\\pc-app\\sharemouse.ico'],
)

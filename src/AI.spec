# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['AI.py'],
    pathex=[],
    binaries=[],
    # key.txt 不再打进 exe：否则任何拿到 AI.exe 的人都能解包读出百度密钥。
    # 运行时改为读取 AI.exe 同级目录下的 key.txt（见 AI.py 的 key_file_candidates）。
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['torch', 'cv2', 'transformers', 'numpy'],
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
    name='AI',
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
)

# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))
backend_data = collect_data_files(
    "model_factory",
    includes=[
        "core/migrations/*.sql",
        "mf0/config/*.json",
        "mf0/config/*.lock.txt",
        "mf0/prompts/*.txt",
    ],
)
webview_data, webview_binaries, webview_hidden = collect_all("webview")
keyring_data, keyring_binaries, keyring_hidden = collect_all("keyring")
paramiko_data, paramiko_binaries, paramiko_hidden = collect_all("paramiko")

datas = [
    (str(ROOT / "frontend" / "dist"), "frontend/dist"),
    (str(ROOT / "scripts" / "remote" / "mf0_preflight.py"), "remote"),
    (str(ROOT / "scripts" / "remote" / "mf0_toolchain_bootstrap.py"), "remote"),
    (str(ROOT / "scripts" / "remote" / "mf0_base_inference.py"), "remote"),
    (str(ROOT / "scripts" / "remote" / "mf0_qlora_runtime.py"), "remote"),
    *backend_data,
    *webview_data,
    *keyring_data,
    *paramiko_data,
]
hiddenimports = (
    collect_submodules("model_factory")
    + collect_submodules("keyring.backends")
    + webview_hidden
    + keyring_hidden
    + paramiko_hidden
)

a = Analysis(
    [str(ROOT / "desktop" / "main.py")],
    pathex=[str(ROOT / "desktop"), str(ROOT / "backend")],
    binaries=webview_binaries + keyring_binaries + paramiko_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "ruff"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="NovelModelFactory",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="NovelModelFactory",
)

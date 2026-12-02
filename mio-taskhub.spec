# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "apscheduler.schedulers.asyncio",
    "apscheduler.executors.asyncio",
    "sqlmodel",
    "sqlalchemy.dialects.sqlite",
]

all_hiddenimports = (
    hiddenimports
    + ["httpx", "mcp", "mcp.server.fastmcp", "pydantic",
       "pystray", "PIL", "PIL.Image",
       "PIL._imaging", "PIL._imagingft",
       "croniter", "dateutil", "dateutil.tz",
       "run_hub", "run_widget",
       "mio_taskhub.version"]
    + collect_submodules("mcp")
    + collect_submodules("pystray")
    + collect_submodules("PIL")
    + collect_submodules("mio_taskhub.update")
)

excludes = [
    "torch", "tensorflow", "torchvision", "keras", "pandas", "numpy",
    "scipy", "matplotlib", "cv2", "transformers", "onnxruntime", "timm",
    "sympy", "hypothesis", "IPython", "jupyter", "notebook", "sklearn",
    "skimage", "jax", "cupy", "PIL", "fsspec", "av", "sentry_sdk",
    "psycopg2", "psycopg2_binary", "psycopg",
    # 质量门禁工具只随源码/CI 使用，不进绿色版运行时（否则多打 70+ 个 .pyd）
    "mypy", "mypy_extensions", "native_internal",
]

widget_excludes = [x for x in excludes if x != "PIL"]

a_hub = Analysis(
    ["packaging/run.py"],
    pathex=[SPECPATH, os.path.join(SPECPATH, "packaging")],
    binaries=[],
    datas=[
        (os.path.join(SPECPATH, "web", "dist"), "web/dist"),
        (os.path.join(SPECPATH, "web", "public", "icon.ico"), "web/public"),
        (os.path.join(SPECPATH, "packaging", "run_hub.py"), "."),
        (os.path.join(SPECPATH, "packaging", "run_widget.py"), "."),
    ],
    hiddenimports=all_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=widget_excludes,
    noarchive=False,
    optimize=0,
)
pyz_hub = PYZ(a_hub.pure)

exe_hub = EXE(
    pyz_hub,
    a_hub.scripts,
    exclude_binaries=True,
    name="TaskHub",
    console=False,
    disable_windowed_traceback=True,
    icon=os.path.join(SPECPATH, "web", "public", "icon.ico"),
)

coll = COLLECT(
    exe_hub,
    a_hub.binaries,
    a_hub.datas,
    name="mio-taskhub-v3",
)

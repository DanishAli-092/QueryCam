# QueryCam.spec — PyInstaller build file (PB-16).
#
# Build (inside the activated venv):
#     pyinstaller QueryCam.spec --noconfirm
#
# Output: dist\QueryCam\QueryCam.exe (one folder, NOT one file: Streamlit and
# the CUDA DLLs are too large to unpack on every start).
#
# NOT bundled on purpose (large, copied next to the exe instead, see README):
#     dist\QueryCam\data\weights\    YOLO ONNX + Qwen GGUF
#     dist\QueryCam\data\hf_cache\   BLIP + MiniLM HuggingFace cache
#
# Status: built and tested on the project laptop (30-Dec-2026).
# TC-26 and TC-27 (a computer without Python) are pending.

from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs, collect_submodules, copy_metadata

datas = [
    ("app.py", "."),                                  # Streamlit runs this file as a script
    (".streamlit/config.toml", ".streamlit"),
    ("assets", "assets"),                             # logo.svg (pages) and logo.ico (window)
    ("core/storage/schema.sql", "core/storage"),      # read at start-up by SQLiteMetadataStore
]
binaries = []
hiddenimports = []

# Packages with data files, plugins or native libraries that PyInstaller
# cannot find by itself.
for package in ("streamlit", "chromadb", "llama_cpp", "imageio_ffmpeg", "webview"):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# CUDA runtime + cuBLAS DLLs used by llama-cpp-python (see qwen_llm._add_cuda_dlls).
binaries += collect_dynamic_libs("nvidia")

# Packages that read their own version at run time (importlib.metadata).
for package in ("streamlit", "transformers", "tokenizers", "huggingface-hub", "safetensors",
                "sentence-transformers", "torch", "tqdm", "regex", "requests", "filelock",
                "numpy", "packaging", "pyyaml", "chromadb", "onnxruntime-gpu"):
    datas += copy_metadata(package)

# app.py is started by Streamlit at run time, so PyInstaller never sees what
# it imports. List the project modules and their libraries here.
hiddenimports += collect_submodules("core") + collect_submodules("dto") + [
    "config", "pandas", "cv2", "bcrypt", "fpdf", "psutil", "PIL",
    "onnxruntime", "sentence_transformers", "transformers", "torch",
    "scipy._cyutility",   # used by scipy's compiled files, PyInstaller does not see it
]

a = Analysis(
    ["desktop_app.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter"],
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="QueryCam",
    icon="assets/logo.ico",
    console=False,          # windowed app: no black console box
)

coll = COLLECT(exe, a.binaries, a.datas, name="QueryCam")

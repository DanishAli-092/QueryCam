# Query-Cam

Offline, air-gapped Visual-RAG forensic video analysis desktop app
(BSCS FYP, UCP, group S26CS027). Upload CCTV footage, ask questions in
plain English, get answers with clickable video timestamps, export a PDF.

For a feature-by-feature check of the code against the Phase 3 document,
see [docs/ANALYSIS.md](docs/ANALYSIS.md).

## Pipeline

```
Ingestion (Shift 1):
  OpenCV motion filter (CPU) -> YOLOv11n ONNX, letterboxed (CPU)
  -> HSV colour + 3x3 grid (CPU) -> BLIP-Base caption (GPU, mutex-locked)
  -> MiniLM 384-d embedding (CPU) -> ChromaDB (cosine) + SQLite

Query (Shift 2):
  embed question (CPU) -> ChromaDB top-K with distance threshold and
  colour/position filter -> SQLite timestamps -> Qwen2.5-1.5B GGUF (GPU, mutex-locked)
```

BLIP and Qwen never share the GPU: one `threading.Lock` in
`core/orchestration/gpu_mutex.py`. The VRAM Sentinel polls every 500 ms
and runs emergency GC above 92%; the ingestion loop then pauses and tells
the user.

## Running it (Windows, Quadro M1200 4GB / 16GB RAM)

```powershell
python -m venv venv
venv\Scripts\activate
pip install torch==2.3.1 --index-url https://download.pytorch.org/whl/cu121
pip install -r requirements.txt
python desktop_app.py
```

`desktop_app.py` starts Streamlit on `127.0.0.1:8765` only (never the LAN)
and shows it in a native WebView2 window. For UI work only:
`streamlit run app.py`.

## Model files (one-time, ONLINE step)

| File | Where |
|---|---|
| Fine-tuned YOLOv11n ONNX (Fast) | `data/weights/querycam_main_n_960x544.onnx` |
| Fine-tuned YOLOv11s ONNX (Detailed, optional) | `data/weights/querycam_main_s_960x544.onnx` |
| Qwen2.5-1.5B-Instruct Q4_K_M GGUF | `data/weights/qwen2.5-1.5b-instruct-q4_k_m.gguf` |
| BLIP-Base, all-MiniLM-L6-v2 | HuggingFace cache |

The app runs in offline mode by default (`HF_HUB_OFFLINE=1`, set in
`config.py`), so BLIP and MiniLM must already be in the cache. To
download them the first time, with internet:

```powershell
$env:HF_HUB_OFFLINE="0"; python desktop_app.py
```

Ingest one short video so both models download, then close the app.
Every later run is offline.

## Building the .exe (PB-16, not yet tested)

```powershell
venv\Scripts\activate
pyinstaller QueryCam.spec --noconfirm
```

Then, next to `dist\QueryCam\QueryCam.exe`:

1. Copy `data\weights\` to `dist\QueryCam\data\weights\`.
2. Copy your HuggingFace cache (`%USERPROFILE%\.cache\huggingface`) to
   `dist\QueryCam\data\hf_cache\`. `config.py` uses it automatically.

Database, uploads and reports are created in `dist\QueryCam\data\`.
TC-26 / TC-27: run the exe on a machine without Python.

## Status

See `CLAUDE.md` (Status) and `docs/ANALYSIS.md`. In short:
PB-15 needs retraining (TC-20 failed); PB-16 exe is written but not
built or tested; TC-15, TC-26, TC-27 are pending.

## Architecture map

```
app.py (Streamlit UI)
    └── core/controller.py  (QueryCamController — the only class app.py talks to)
            ├── core/security/auth.py             bcrypt login, lockout
            ├── core/orchestration/               GPU Mutex + VRAM Sentinel
            ├── core/ingestion/motion_filter.py   keyframes + timestamps
            ├── core/ingestion/attributes.py      HSV colour + 3x3 grid (PB-17)
            ├── core/models/                      YOLO, BLIP, MiniLM, Qwen
            ├── core/rag/                         ChromaDB + RAG engine
            ├── core/storage/sqlite_store.py      the only SQL in the app
            └── core/export/pdf_exporter.py       PDF report
desktop_app.py   native window + exe entry point
QueryCam.spec    PyInstaller build
```

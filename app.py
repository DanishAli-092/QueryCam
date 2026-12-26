
"""
app.py
======
Streamlit entrypoint — SDS §7 UI/UX Design.
"""

from __future__ import annotations

import base64
import html
import logging
import math
import shutil
import time
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

import config
from core.controller import QueryCamController
from core.evidence_image import exhibit_frame
from core.ingestion.attributes import colour_text
from core.monitor import get_system_stats
from core.video_utils import ensure_browser_playable as _ensure_browser_playable
from core.video_utils import get_video_properties, format_duration

logger = logging.getLogger("querycam.app")

logging.basicConfig(level=logging.INFO)
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
LOGO_URI = "data:image/svg+xml;base64," + base64.b64encode((ASSETS_DIR / "logo.svg").read_bytes()).decode()
STATUS_REFRESH_SEC = 3  # how often the sidebar status updates by itself
KEYFRAMES_PER_PAGE = 20  # result pictures shown at one time in the ingestion tab
st.set_page_config(page_title="QueryCam", page_icon=str(ASSETS_DIR / "logo.ico"), layout="wide")

st.markdown(
    """
    <style>
        #MainMenu {visibility: hidden;}
        header {visibility: hidden;}
        footer {visibility: hidden;}
        [data-testid="stToolbar"] {visibility: hidden;}
        [data-testid="stDecoration"] {visibility: hidden;}

        /* Less empty space around the page, so the question box stays in view. */
        .block-container { padding: 1.5rem 2.5rem 2rem; }

        .qc-pill {
            display: inline-flex; align-items: center; gap: 5px;
            padding: 3px 10px; border-radius: 999px;
            font-size: 0.78rem; font-weight: 600; margin: 2px 4px 2px 0;
            white-space: nowrap;
        }
        .qc-pill-locked  { background: #4a3f14; color: #f7d86a; border: 1px solid #8a7526; }
        .qc-pill-loaded  { background: #2c4335; color: #a5d8b8; border: 1px solid #5a8a6c; }
        .qc-pill-idle    { background: #393c3f; color: #b7babc; border: 1px solid #54585c; }
        .qc-card-title { font-size: 0.85rem; color: #b7babc; margin: 6px 0; }

        /* Dark text on the yellow buttons (white on yellow is hard to read). */
        button[kind="primary"], button[kind="primaryFormSubmit"],
        button[kind="primary"] p, button[kind="primaryFormSubmit"] p { color: #1d1a08 !important; }
        [data-baseweb="tag"] span { color: #1d1a08 !important; }

        /* Logo and name: on the login page and at the top of the sidebar. */
        .qc-login { text-align: center; margin: 5vh 0 1rem; }
        .qc-login img { width: 84px; height: 84px; }
        .qc-login .qc-name { font-size: 2.2rem; font-weight: 700; line-height: 1.3; margin-top: 0.6rem; }
        .qc-login p { font-size: 1.1rem; margin: 0; }
        .qc-login small { color: #b7babc; font-size: 0.85rem; }
        .qc-brand { display: flex; align-items: center; gap: 10px; font-size: 1.25rem; font-weight: 600; }
        .qc-brand img { width: 32px; height: 32px; }

        /* Exhibits: number tag like the yellow markers at a crime scene. */
        .qc-num { display: inline-block; min-width: 24px; line-height: 24px; text-align: center;
                  background: #f4c430; color: #1d1a08; font-weight: 700; border-radius: 2px; }
        .qc-ex { position: relative; height: 120px; background: #8f9496; border-radius: 3px; overflow: hidden; }
        .qc-ex img { width: 100%; height: 100%; object-fit: contain; }
        .qc-ex .qc-num { position: absolute; top: 0; left: 0; border-radius: 3px 0 2px 0; }
        /* Up to 5 exhibits in a row, all the same size. In a small window the
           rest move to the next line, not get squeezed. */
        [data-testid="stChatMessage"] [data-testid="stHorizontalBlock"] {
            display: grid; grid-template-columns: repeat(auto-fill, minmax(max(76px, 15%), 1fr)); }
        [data-testid="stChatMessage"] [data-testid="column"] { width: 100%; min-width: 0; }
        [data-testid="stChatMessage"] button p { white-space: nowrap; }
        .qc-ex-text { font-size: 0.8rem; line-height: 1.35; color: #c9cccd; margin: 0 0 8px; }
        .qc-facts { display: flex; flex-wrap: wrap; gap: 4px 16px; margin: 4px 0 10px; }
        .qc-facts span { font-size: 0.8rem; color: #b7babc; }
        .qc-facts b { font-weight: 600; font-variant-numeric: tabular-nums; }
    </style>
    """,
    unsafe_allow_html=True,
)


def _pill(label: str, kind: str) -> str:
    return f'<span class="qc-pill qc-pill-{kind}">{label}</span>'


def _timestamp_to_seconds(ts_str: str) -> int:
    """Converts 'HH:MM:SS.mmm' or 'MM:SS' into integer seconds for st.video(start_time=...)."""
    clean = ts_str.strip().strip("[]")
    parts = clean.split(":")
    try:
        if len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
            return max(0, int(h * 3600 + m * 60 + s))
        if len(parts) == 2:
            m, s = int(parts[0]), float(parts[1])
            return max(0, int(m * 60 + s))
        return max(0, int(float(clean)))
    except ValueError:
        return 0


def _resolve_session_video(ctrl: QueryCamController, session_id: str) -> str | None:
    """Returns the processed (YOLO bounding-box) video if available; otherwise
    falls back to the browser-playable uploaded preview video."""
    processed = ctrl.get_processed_video_path(session_id)
    if processed:
        return processed
    # Preview of THIS session's own video (set by ingestion or the session
    # picker), not whatever file is currently sitting in the uploader.
    return st.session_state.get("_session_preview_path")


def _switch_session(session_id: str, video_path: str) -> None:
    """Makes another ingested video the active one and resets the chat and
    player state, so one video's chat never shows on another video."""
    st.session_state.active_session_id = session_id
    st.session_state["chat_display"] = []
    st.session_state["_query_video_seek_sec"] = 0
    st.session_state["_exhibit"] = None
    preview = None
    if Path(video_path).exists():
        with st.spinner("Preparing video preview..."):
            preview = _ensure_browser_playable(video_path)
    st.session_state["_session_preview_path"] = preview


def render_session_picker(ctrl: QueryCamController) -> None:
    """Sidebar dropdown to reopen any video this user already ingested,
    so a restart does not force a new ingestion."""
    sessions = ctrl.get_user_sessions(st.session_state.user_id)
    if not sessions:
        st.caption("No ingested videos yet.")
        return

    session_ids = [s["session_id"] for s in sessions]
    video_paths = {s["session_id"]: s["video_path"] for s in sessions}
    labels = {}
    for s in sessions:
        # "Fast" or "Detailed"; empty for videos ingested before the model name was saved.
        model = f" · {s['detector'].split()[0]}" if s["detector"] else ""
        labels[s["session_id"]] = f"{Path(s['video_path']).name}{model} · {s['upload_time']}"

    current = st.session_state.get("active_session_id")
    chosen = st.selectbox(
        "Active video session",
        session_ids,
        index=session_ids.index(current) if current in session_ids else None,
        format_func=lambda sid: labels[sid],
        placeholder="Select an ingested video...",
    )
    if chosen and chosen != current:
        _switch_session(chosen, video_paths[chosen])
        st.rerun()  # redraw the list with the new video, or the next choice is lost


def _draw_system_status(ctrl: QueryCamController) -> None:
    stats = get_system_stats()

    st.markdown('<div class="qc-card-title">VRAM (4GB budget)</div>', unsafe_allow_html=True)
    if stats["vram_used_mb"] is not None:
        used, total = stats["vram_used_mb"], stats["vram_total_mb"]
        pct = used / total if total else 0.0
        st.progress(min(pct, 1.0))
        st.caption(f"{used:,.0f} MB used · {total - used:,.0f} MB free · {total:,.0f} MB total "
                   f"({stats['gpu_util_pct']:.0f}% GPU util)")
    else:
        st.caption("No NVIDIA GPU detected on this host — running CPU-only.")

    if stats["cpu_pct"] is not None:
        st.markdown('<div class="qc-card-title">CPU / RAM (16GB budget)</div>', unsafe_allow_html=True)
        st.progress(min(stats["ram_used_gb"] / stats["ram_total_gb"], 1.0))
        st.caption(f"CPU {stats['cpu_pct']:.0f}%  ·  RAM {stats['ram_used_gb']:.1f}/{stats['ram_total_gb']:.1f} GB")

    model_status = ctrl.get_model_status()
    phase = model_status["gpu_lock_phase"]

    st.markdown('<div class="qc-card-title">Model status (GPU Mutex Lock)</div>', unsafe_allow_html=True)
    badges = []
    for m in model_status["models"]:
        if not m["gpu"]:
            kind = "loaded" if m["loaded"] else "idle"
            text = "Loaded" if m["loaded"] else "Idle"
        else:
            kind = "locked" if m["loaded"] else "idle"
            text = f"Locked ({phase})" if m["loaded"] else "Released"
        badges.append(_pill(f"{m['name']}: {text}", kind))
    st.markdown("".join(badges), unsafe_allow_html=True)


@st.fragment(run_every=STATUS_REFRESH_SEC)
def render_system_status_sidebar(ctrl: QueryCamController) -> None:
    """A fragment that re-runs by itself every few seconds, so the GPU, CPU and
    model status stay correct without a click. Streamlit pauses it while an
    ingestion is running; _update_status_during_ingestion() covers that time."""
    if st.button("Refresh status", use_container_width=True):
        st.rerun()
    slot = st.empty()  # one place that is replaced, not added to
    st.session_state["_status_slot"] = slot
    with slot.container():
        _draw_system_status(ctrl)


def _update_status_during_ingestion(ctrl: QueryCamController) -> None:
    """Called at every ingestion step, but redraws at most once per 2 seconds
    (one reading takes about 0.2 s). A display error must never stop the ingestion."""
    if time.monotonic() - st.session_state.get("_status_drawn_at", 0.0) < 2.0:
        return
    try:
        with st.session_state["_status_slot"].container():
            _draw_system_status(ctrl)
    except Exception:
        logger.exception("Could not update the sidebar status")
    st.session_state["_status_drawn_at"] = time.monotonic()


def render_hardware_proof(ctrl: QueryCamController, session_id: str) -> None:
    """
    Live proof of the two SDS §3.2 design targets, computed from the
    ACTUAL just-completed ingestion run — not claimed, measured:
      1. Motion filter keyframe reduction (target: >=60% discarded)
      2. Peak VRAM during ingestion (target: never breaches 3.20GB)
    Plus the VRAM-over-time chart that makes the BLIP-then-Qwen GPU
    Mutex handoff visually obvious instead of an invisible guarantee.
    """
    frame_stats = ctrl.get_frame_stats(session_id)
    peak_status = ctrl.get_peak_vram_status(session_id)
    history = ctrl.get_vram_history(session_id)

    if frame_stats is None and peak_status is None:
        return  # nothing recorded yet for this session (e.g. ingestion not run this app session)

    st.markdown("**Hardware constraint proof** (this run)")
    c1, c2 = st.columns(2)

    with c1:
        if frame_stats is not None:
            target_pct = config.PIPELINE.min_keyframe_reduction_pct * 100
            actual_pct = frame_stats["reduction_pct"] * 100
            met = actual_pct >= target_pct
            st.metric(
                "Motion filter reduction",
                f"{actual_pct:.1f}%",
                delta=f"{'meets' if met else 'below'} {target_pct:.0f}% target",
                delta_color="normal" if met else "inverse",
            )
            st.caption(
                f"{frame_stats['total_native_frames']:,} native frames → "
                f"{frame_stats['sampled_frame_count']:,} sampled (5 FPS) → "
                f"{frame_stats['keyframe_count']:,} keyframes kept"
            )

    with c2:
        if peak_status is not None:
            met = peak_status["within_budget"]
            st.metric(
                "Peak VRAM this run",
                f"{peak_status['peak_gb']:.2f} GB",
                delta=f"{'within' if met else 'exceeded'} {peak_status['budget_gb']:.2f}GB budget",
                delta_color="normal" if met else "inverse",
            )
            st.caption(f"Hard ceiling: {config.HARDWARE.total_vram_gb:.0f}GB total VRAM "
                       f"(Quadro M1200) · Safety cap: {config.HARDWARE.vram_safety_cap_pct*100:.0f}%")

    # total_mb == 0 is VRAMSentinel's explicit "no real GPU reading"
    # sentinel (CPU-only host / nvidia-smi unavailable) — exclude those
    # before deciding whether there's a real timeline to plot.
    real_readings = [h for h in history if h["total_mb"] > 0]
    if real_readings:
        df = pd.DataFrame(real_readings).set_index("t")[["used_mb"]]
        df.columns = ["VRAM Used (MB)"]
        st.line_chart(df, height=220)
        st.caption(
            "Timeline spans the full ingestion run — the dip after the peak is "
            "BLIP unloading (Mutex release + emergency_gc()) before the GPU is "
            "freed again."
        )
    else:
        st.caption("No VRAM samples recorded — likely a CPU-only host (no NVIDIA GPU detected).")


def get_controller() -> QueryCamController:
    if "controller" not in st.session_state:
        st.session_state.controller = QueryCamController()
    return st.session_state.controller


def is_authenticated() -> bool:
    return st.session_state.get("user_id") is not None


def render_login(ctrl: QueryCamController) -> None:
    # Middle column only, so the form is not stretched over the whole window.
    _, middle, _ = st.columns([1, 1.2, 1])
    with middle:
        st.markdown(
            f'<div class="qc-login"><img src="{LOGO_URI}" alt="QueryCam logo">'
            '<div class="qc-name">QueryCam</div><p>Ask the footage.</p>'
            '<small>Your videos stay on this computer.</small></div>',
            unsafe_allow_html=True,
        )
        tab_login, tab_register = st.tabs(["Login", "Create Account"])

        with tab_login:
            with st.form("login_form"):
                username = st.text_input("Username")
                password = st.text_input("Password", type="password")
                submitted = st.form_submit_button("Login", type="primary", use_container_width=True)
            if submitted:
                result = ctrl.auth.authenticate(username, password)
                if result.success:
                    st.session_state.user_id = result.user.user_id
                    st.session_state.username = result.user.username
                    st.session_state.session_token = result.token
                    ctrl.update_ui_display("login_success")
                    st.rerun()
                else:
                    st.error(result.message)

        with tab_register:
            with st.form("register_form"):
                new_username = st.text_input("Choose a username")
                new_password = st.text_input("Choose a password", type="password")
                reg_submitted = st.form_submit_button("Create Account", type="primary", use_container_width=True)
            if reg_submitted:
                result = ctrl.auth.register(new_username, new_password)
                (st.success if result.success else st.error)(result.message)


@st.fragment
def render_results_gallery(ctrl: QueryCamController, session_id: str) -> None:
    """Shows the keyframes with detections, one page at a time. A long video has
    thousands of pictures; drawing them all at once made the page lose its
    connection to the app. A fragment, so changing the page redraws only this part."""
    st.markdown("**Processed results** (keyframes with detections)")
    frames: dict[str, dict] = {}
    for d in ctrl.get_session_gallery(session_id):
        frames.setdefault(d["frame_id"], {
            "timestamp_sec": d["timestamp_sec"],
            "frame_image_path": d["frame_image_path"],
            "objects": [],
        })["objects"].append(d)
    if not frames:
        st.caption("No detections yet for the active session.")
        return

    blocks = list(frames.values())
    pages = math.ceil(len(blocks) / KEYFRAMES_PER_PAGE)
    page = 1
    if pages > 1:
        page = st.number_input(f"Page (1 to {pages})", min_value=1, max_value=pages,
                               key=f"gallery_page_{session_id}")
    start = (page - 1) * KEYFRAMES_PER_PAGE
    shown = blocks[start:start + KEYFRAMES_PER_PAGE]
    st.caption(f"Keyframes {start + 1} to {start + len(shown)} of {len(blocks)}")

    for block in shown:
        st.image(block["frame_image_path"], width=480)
        st.caption(f"{block['timestamp_sec']:.2f}s — {len(block['objects'])} detection(s)")

        obj_cols = st.columns(min(len(block["objects"]), 5))
        for i, obj in enumerate(block["objects"]):
            with obj_cols[i % len(obj_cols)]:
                st.image(obj["crop_image_path"], width=120)
                st.caption(f"{obj['yolo_label']} ({obj['confidence']:.2f})")
                if obj.get("dominant_colour"):
                    colour = colour_text(obj["dominant_colour"], obj.get("second_colour"),
                                         obj.get("colour_confirmed"))
                    st.caption(f"{colour} · {obj['grid_cell']}")
        st.divider()


def _on_stop_ingestion() -> None:
    """The click itself makes Streamlit end the running ingestion at its next
    progress message; the controller then frees the GPU. Here only the message."""
    st.session_state["_ingest_message"] = (
        "warning", "Ingestion stopped. This video was not added to the list. Start it again to index it.")


def render_ingestion_tab(ctrl: QueryCamController) -> None:
    st.subheader("Video Ingestion")
    st.caption("Upload local CCTV footage (MP4/AVI). Processing never leaves this machine.")

    uploaded = st.file_uploader("Select video file", type=["mp4", "avi"])
    if uploaded is not None:
        dest_path = config.UPLOAD_DIR / uploaded.name
        if not dest_path.exists() or st.session_state.get("_last_upload_name") != uploaded.name:
            with st.spinner(f"Saving {uploaded.name} to local disk..."):
                uploaded.seek(0)
                with open(dest_path, "wb") as f:
                    shutil.copyfileobj(uploaded, f, length=config.PIPELINE.upload_chunk_size_bytes)
            st.session_state["_last_upload_name"] = uploaded.name

        # Video properties — resolution, FPS, total frames, duration, file
        # size — shown immediately on upload, before any processing starts.
        props = get_video_properties(dest_path)
        st.markdown("**Video properties**")
        p1, p2, p3, p4, p5 = st.columns(5)
        p1.metric("Resolution", f"{props['width']}×{props['height']}" if props["width"] else "—")
        p2.metric("FPS", f"{props['fps']:.1f}" if props["fps"] else "—")
        p3.metric("Total Frames", f"{props['total_frames']:,}" if props["total_frames"] else "—")
        p4.metric("Duration", format_duration(props["duration_sec"]))
        p5.metric("File Size", f"{props['file_size_mb']:.1f} MB" if props["file_size_mb"] else "—")

        duration_sec = props.get("duration_sec") or 0.0
        file_size_mb = props.get("file_size_mb") or 0.0
        is_long_video = duration_sec >= config.PIPELINE.long_video_warning_sec or file_size_mb >= 200.0
        is_very_long = duration_sec > config.PIPELINE.annotated_video_max_duration_sec

        if is_long_video:
            st.warning(
                f"**Long-format footage detected** ({format_duration(duration_sec)}, {file_size_mb:.1f} MB). "
                f"5 FPS motion filtering and strided YOLO rendering are active to keep memory within the 16GB RAM / 4GB VRAM ceiling."
            )

        # Uploaded video preview — transcoded to browser-playable H.264
        # first (raw AVI/XVID uploads otherwise show a frozen 0:00 player).
        st.markdown("**Uploaded video**")
        with st.spinner("Preparing preview..."):
            preview_path = _ensure_browser_playable(dest_path)
        st.session_state["_active_preview_path"] = preview_path
        st.video(preview_path)

        render_full_video = st.checkbox(
            "Generate full bounding-box video preview (uncheck on 15+ min footage for faster RAG indexing)",
            value=not is_very_long,
        )

        detector_labels = {"Fast": "Fast (recommended)",
                           "Detailed": "Detailed (slower, better at finding bags)"}
        detector = st.selectbox("Detection model", ctrl.available_detectors(),
                                format_func=lambda name: detector_labels[name],
                                help="Used only while a video is ingested. To use the other model "
                                     "for this video later, ingest it again.")

        button_slot = st.empty()  # holds Start, and Stop while an ingestion is running
        if button_slot.button("Start Ingestion", type="primary"):
            button_slot.button("Stop Ingestion", on_click=_on_stop_ingestion,
                               help="Stops after the current keyframe. The video is not added to the list.")
            with st.status("Starting ingestion...", expanded=True) as status_box:
                def _on_progress(stage: str) -> None:
                    status_box.update(label=stage)
                    status_box.write(stage)
                    _update_status_during_ingestion(ctrl)

                result = ctrl.process_video_ingestion(
                    str(dest_path),
                    st.session_state.user_id,
                    progress_callback=_on_progress,
                    render_full_video=render_full_video,
                    detector=detector,
                )
                status_box.update(
                    label="Ingestion complete" if result.success else "Ingestion failed",
                    state="complete" if result.success else "error",
                )
            ctrl.update_ui_display(result.message)

            if result.success:
                st.session_state["_ingest_message"] = (
                    "success", f"{result.message} ({result.keyframe_count} keyframes indexed "
                               f"of {result.total_frames} sampled frames)")
                st.session_state.active_session_id = result.session_id
                st.session_state["chat_display"] = []
                st.session_state["_session_preview_path"] = st.session_state.get("_active_preview_path")
                st.session_state["_query_video_seek_sec"] = 0
                st.session_state["_exhibit"] = None
            else:
                st.session_state["_ingest_message"] = ("error", result.message)
            # Run the page again: the sidebar shows the new video, and Start is back.
            st.rerun()

        # Saved before the page ran again (above or by the Stop button), shown once.
        if "_ingest_message" in st.session_state:
            kind, text = st.session_state.pop("_ingest_message")
            {"success": st.success, "error": st.error, "warning": st.warning}[kind](text)

    # Everything below renders on EVERY rerun as long as a session is
    # active — not only right after the "Start Ingestion" button click.
    session_id = st.session_state.get("active_session_id")
    if session_id:
        render_hardware_proof(ctrl, session_id)

        processed_path = ctrl.get_processed_video_path(session_id)
        if processed_path:
            st.markdown("**Processed video** (bounding boxes drawn on frames)")
            st.video(processed_path)

        render_results_gallery(ctrl, session_id)


def render_query_tab(ctrl: QueryCamController) -> None:
    st.subheader("Forensic Query")

    if not st.session_state.get("active_session_id"):
        st.info("Ingest a video first (Video Ingestion tab) to enable querying.")
        return

    session_id = st.session_state.active_session_id
    video_name = next((Path(s["video_path"]).name for s in ctrl.get_user_sessions(st.session_state.user_id)
                       if s["session_id"] == session_id), session_id)
    st.markdown(f"**{html.escape(video_name)}**")

    # Load this session's saved chat from SQLite once (US-10 / TC-25), so an
    # old video reopened from the sidebar shows its past questions too.
    if st.session_state.get("_chat_loaded_for") != session_id:
        st.session_state["chat_display"] = _load_chat_from_db(ctrl, session_id)
        st.session_state["_chat_loaded_for"] = session_id

    _query_panel(ctrl, session_id)


def _load_chat_from_db(ctrl: QueryCamController, session_id: str) -> list[dict]:
    messages = []
    for record in ctrl.get_chat_history(session_id):
        messages.append({"role": "user", "content": record.query_text})
        messages.append({"role": "assistant", "content": record.answer_text,
                         "evidence": ctrl.get_evidence(record.retrieved_context_ids, record.query_text)})
    return messages


def _short_time(seconds: float) -> str:
    """27.6 -> "0:27", 1492 -> "24:52", 3725 -> "1:02:05" (for the small buttons)."""
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


@st.cache_data(max_entries=500, show_spinner=False)
def _image_data_uri(path: str) -> str:
    """A saved crop as text that can be placed inside HTML ("" if missing)."""
    file = Path(path)
    if not path or not file.exists():
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(file.read_bytes()).decode()


def _select_exhibit(msg_idx: int, number: int, exhibit: dict) -> None:
    """Makes one exhibit the current one: its frame is shown and the video
    jumps to its time. Used as a button callback, so the state is already
    updated when the panel is drawn again."""
    st.session_state["_exhibit"] = {"msg_idx": msg_idx, "number": number, **exhibit}
    st.session_state["_query_video_seek_sec"] = _timestamp_to_seconds(exhibit["timestamp"])
    st.session_state["_seek_count"] = st.session_state.get("_seek_count", 0) + 1


def _render_exhibits(session_id: str, msg_idx: int, evidence: list[dict]) -> None:
    """The numbered exhibits of one answer: picture, clickable time, and
    label / colour (only if asked) / position from SQLite."""
    current = st.session_state.get("_exhibit") or {}
    columns = st.columns(5, gap="small")
    for i, exhibit in enumerate(evidence):
        with columns[i % 5]:
            image = _image_data_uri(exhibit["crop_path"])
            picture = f'<img src="{image}" alt="Exhibit {i + 1}">' if image else ""
            st.markdown(f'<div class="qc-ex">{picture}<span class="qc-num">{i + 1}</span></div>',
                        unsafe_allow_html=True)
            selected = current.get("msg_idx") == msg_idx and current.get("number") == i + 1
            st.button(
                _short_time(exhibit["seconds"]),
                key=f"seek_{session_id}_{msg_idx}_{i}",
                help=f"Play from {exhibit['timestamp']}",
                type="primary" if selected else "secondary",
                use_container_width=True,
                on_click=_select_exhibit, args=(msg_idx, i + 1, exhibit),
            )
            facts = [exhibit["label"], exhibit["colour"], exhibit["cell"]]
            st.markdown('<div class="qc-ex-text">' + "<br>".join(html.escape(f) for f in facts if f) + "</div>",
                        unsafe_allow_html=True)


def _seek_video_exactly(seconds: float, click_no: int) -> None:
    """st.video can only start at a whole second (17.292 becomes 17), so the
    player showed a slightly earlier moment than the exhibit. This small
    script moves the player next to it to the exact time.

    For 10 seconds it also corrects the player if Streamlit puts it back on
    the whole second while the file is still loading. If the script cannot
    run, the video still opens at the whole second.
    click_no makes the script run again when the same exhibit is clicked."""
    # +0.01 s: the saved time is rounded to 1 ms, which can fall just before
    # the frame. This is less than one frame, so it never skips a frame.
    components.html(f"""<script>
        // click {click_no}
        const exact = {seconds + 0.01:.3f}, whole = {int(seconds)};
        function player() {{              // the nearest video above this script
            let box = window.frameElement;
            while (box && !box.querySelector("video")) box = box.parentElement;
            return box && box.querySelector("video");
        }}
        let first = true, tries = 0;
        const timer = setInterval(() => {{
            const video = player();
            if (video && (first || video.currentTime === whole)) {{
                video.currentTime = exact;
                first = false;
            }}
            if (++tries >= 100) clearInterval(timer);
        }}, 100);
    </script>""", height=0)


def _render_selected_exhibit() -> None:
    """Right side of the query page: the frame of the chosen exhibit with
    the 3x3 position grid, and its facts."""
    exhibit = st.session_state.get("_exhibit")
    if not exhibit:
        st.caption("Choose an exhibit to see its frame and play the video from there.")
        return

    title, switch = st.columns(2)
    title.markdown(f'<span class="qc-num">{exhibit["number"]}</span>&nbsp; <b>Exhibit {exhibit["number"]}</b>',
                   unsafe_allow_html=True)
    show_grid = switch.toggle("Grid", value=True, key="_show_grid")

    frame = None
    if exhibit["frame_path"]:
        frame = exhibit_frame(exhibit["frame_path"], exhibit["bbox"], exhibit["cell"], show_grid)
    if frame is None:
        st.caption("The saved frame of this exhibit is missing.")
    else:
        st.image(frame, use_column_width=True)

    facts = [("Time", exhibit["timestamp"]), ("Object", exhibit["label"]),
             ("Colour", exhibit["colour"]), ("Position", exhibit["cell"])]
    st.markdown('<div class="qc-facts">' + "".join(
        f"<div><span>{name}</span><br><b>{html.escape(value)}</b></div>" for name, value in facts if value
    ) + "</div>", unsafe_allow_html=True)


@st.fragment
def _query_panel(ctrl: QueryCamController, session_id: str) -> None:
    """PB-19. A fragment: a timestamp click or a new question re-runs ONLY
    this panel, not the whole page (sidebar, other tabs). The chat sits in a
    fixed-height scrolling box, so the video player next to it never moves."""
    # Left = chat with the exhibits of each answer | Right = chosen exhibit and video player
    col_chat, col_video = st.columns([1.35, 1], gap="large")

    with col_chat:
        chat_box = st.container(height=520)
        for msg_idx, msg in enumerate(st.session_state.get("chat_display", [])):
            with chat_box.chat_message(msg["role"]):
                st.write(msg["content"])
                if msg.get("evidence"):
                    _render_exhibits(session_id, msg_idx, msg["evidence"])

    with col_video:
        _render_selected_exhibit()
        video_path = _resolve_session_video(ctrl, session_id)
        if video_path:
            st.video(video_path, start_time=st.session_state.get("_query_video_seek_sec", 0))
            exhibit = st.session_state.get("_exhibit")
            if exhibit:
                _seek_video_exactly(exhibit["seconds"], st.session_state.get("_seek_count", 0))
        else:
            st.caption("No playable video found for this session.")

    # A form (not st.chat_input) because forms are fully supported inside
    # fragments. Pressing Enter submits it.
    with col_chat.form("query_form", clear_on_submit=True):
        query_text = st.text_input("Ask a question about this footage ...", label_visibility="collapsed",
                                   placeholder="Ask a question about this footage ...")
        submitted = st.form_submit_button("Ask", use_container_width=True)

    if submitted and query_text.strip():
        query_text = query_text.strip()
        st.session_state.setdefault("chat_display", []).append({"role": "user", "content": query_text})

        # Same live-progress pattern as ingestion's st.status() — this is
        # what actually lets you WATCH the GPU Mutex Lock acquire/release
        # for Qwen in real time, instead of a single opaque spinner that
        # hides the whole blocking call (and instead of the sidebar, which
        # only re-renders once per script run and therefore can never
        # catch a lock that's acquired-and-released within one blocking call).
        with st.status("Processing query...", expanded=True) as status_box:
            def _on_progress(stage: str) -> None:
                status_box.update(label=stage)
                status_box.write(stage)

            result = ctrl.handle_forensic_query(
                session_id, st.session_state.user_id, query_text, progress_callback=_on_progress,
            )
            status_box.update(
                label="Query complete" if result.success else "Query failed",
                state="complete" if result.success else "error",
            )
        ctrl.update_ui_display(result.answer)

        if result.success:
            st.session_state.chat_display.append(
                {"role": "assistant", "content": result.answer, "evidence": result.evidence}
            )
            if result.evidence:  # open the first exhibit of the new answer
                _select_exhibit(len(st.session_state.chat_display) - 1, 1, result.evidence[0])
        else:
            st.session_state.chat_display.append({"role": "assistant", "content": result.message})
        # Full rerun (not only this fragment): the new chat log must also
        # appear in the Chat History and Export PDF tabs, which are built
        # only when the whole page runs.
        st.rerun()


def render_history_tab(ctrl: QueryCamController) -> None:
    st.subheader("Chat History")

    if not st.session_state.get("active_session_id"):
        st.info("No active session yet.")
        return

    session_id = st.session_state.active_session_id
    history = ctrl.get_chat_history(session_id)

    if not history:
        st.caption("No interactions recorded for this session yet.")
    else:
        st.dataframe(
            [{"Time": r.timestamp, "Query": r.query_text, "Answer": r.answer_text} for r in history],
            use_container_width=True,
        )

    col1, col2 = st.columns(2)
    with col1:
        if st.button("Clear history for this session"):
            st.session_state["_confirm_clear"] = True
    with col2:
        if st.session_state.get("_confirm_clear"):
            if st.button("Confirm delete (irreversible)", type="primary"):
                ok = ctrl.clear_chat_history(session_id, st.session_state.user_id)
                st.session_state["_confirm_clear"] = False
                if ok:
                    st.session_state["_exhibit"] = None
                    st.session_state["_chat_loaded_for"] = None  # query tab reloads the (now empty) chat
                    st.success("All chat logs for this session were deleted.")
                    st.rerun()
                else:
                    st.error("Could not clear history — see application logs.")


def render_export_tab(ctrl: QueryCamController) -> None:
    st.subheader("Export PDF Report")

    if not st.session_state.get("active_session_id"):
        st.info("No active session yet.")
        return

    session_id = st.session_state.active_session_id
    history = ctrl.get_chat_history(session_id)
    if not history:
        st.caption("No interactions to export yet.")
        return

    options = {f"[{r.log_id}] {r.timestamp} — {r.query_text[:60]}": r.log_id for r in history}
    # Everything is selected at first, so no question is left out by mistake.
    selected_labels = st.multiselect("Questions in the report (remove the ones you do not need)",
                                     list(options), default=list(options))
    include_frames = st.checkbox("Embed annotated YOLO evidence frames", value=True)

    if st.button("Export PDF", type="primary"):
        # TC-19: export with nothing selected.
        if not selected_labels:
            st.error("Select at least one interaction.")
        else:
            log_ids = [options[label] for label in selected_labels]
            try:
                pdf_path = ctrl.export_pdf(session_id, st.session_state.user_id, log_ids, include_frames,
                                           username=st.session_state.username)
                st.session_state["last_pdf_path"] = pdf_path
                st.success(f"PDF report generated: {pdf_path}")
            except Exception as e:  # noqa: BLE001 — surfaced to the user, then re-logged
                st.error(f"Export failed: {e}")

    # Download button lives OUTSIDE the "Export PDF" button block so it
    # survives the rerun its own click triggers (Streamlit reruns the whole
    # script on every widget click — if this button were nested inside
    # `if st.button("Export PDF")`, that condition would be False on the
    # rerun caused by clicking "Download report" itself, making the
    # download button vanish before the browser could receive the file).
    last_pdf = st.session_state.get("last_pdf_path")
    if last_pdf:
        from pathlib import Path
        pdf_file = Path(last_pdf)
        if pdf_file.exists():
            with open(pdf_file, "rb") as f:
                st.download_button("Download report", f, file_name=pdf_file.name)
        else:
            st.warning("The previously generated report file is missing. Export again.")


def render_audit_logs(ctrl: QueryCamController) -> None:
    st.subheader("System Audit Logs")
    logs = ctrl.get_system_logs(st.session_state.user_id)

    action_types = sorted({log.action_type for log in logs}) or ["(none yet)"]
    selected_type = st.selectbox("Filter by action type", ["ALL"] + action_types)

    filtered = logs if selected_type == "ALL" else [l for l in logs if l.action_type == selected_type]
    rows = [{"Time": l.event_time, "Action": l.action_type, "Details": l.details} for l in filtered]
    st.dataframe(rows, use_container_width=True)

    if rows:
        import io
        import csv
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=["Time", "Action", "Details"])
        writer.writeheader()
        writer.writerows(rows)
        st.download_button("Export filtered logs as CSV", buf.getvalue(), file_name="querycam_audit_logs.csv")


def main() -> None:
    ctrl = get_controller()

    if not is_authenticated():
        render_login(ctrl)
        return

    with st.sidebar:
        st.markdown(f'<div class="qc-brand"><img src="{LOGO_URI}" alt="">QueryCam</div>', unsafe_allow_html=True)
        st.markdown(f"**Signed in as:** {st.session_state.username}")
        render_session_picker(ctrl)
        render_system_status_sidebar(ctrl)

        if st.button("Log out"):
            ctrl.auth.logout(st.session_state.get("session_token", ""))
            for key in (
                "user_id",
                "username",
                "session_token",
                "active_session_id",
                "chat_display",
                "_chat_loaded_for",
                "_active_preview_path",
                "_session_preview_path",
                "_query_video_seek_sec",
                "_exhibit",
            ):
                st.session_state.pop(key, None)
            st.rerun()

    tabs = st.tabs(["Video Ingestion", "Forensic Query", "Chat History", "Export PDF", "System Audit"])
    with tabs[0]:
        render_ingestion_tab(ctrl)
    with tabs[1]:
        render_query_tab(ctrl)
    with tabs[2]:
        render_history_tab(ctrl)
    with tabs[3]:
        render_export_tab(ctrl)
    with tabs[4]:
        render_audit_logs(ctrl)


if __name__ == "__main__":
    main()
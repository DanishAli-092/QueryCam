
"""
app.py
======
Streamlit entrypoint — SDS §7 UI/UX Design.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pandas as pd
import streamlit as st

import config
from core.controller import QueryCamController
from core.ingestion.attributes import colour_text
from core.monitor import get_system_stats
from core.video_utils import ensure_browser_playable as _ensure_browser_playable
from core.video_utils import get_video_properties, format_duration

logger = logging.getLogger("querycam.app")

logging.basicConfig(level=logging.INFO)
st.set_page_config(page_title="Query-Cam", page_icon="🎥", layout="wide")

st.markdown(
    """
    <style>
        #MainMenu {visibility: hidden;}
        header {visibility: hidden;}
        footer {visibility: hidden;}
        [data-testid="stToolbar"] {visibility: hidden;}
        [data-testid="stDecoration"] {visibility: hidden;}

        .qc-pill {
            display: inline-flex; align-items: center; gap: 5px;
            padding: 3px 10px; border-radius: 999px;
            font-size: 0.78rem; font-weight: 600; margin: 2px 4px 2px 0;
            white-space: nowrap;
        }
        .qc-pill-locked  { background: #3a1414; color: #ff8080; border: 1px solid #ff8080; }
        .qc-pill-loaded  { background: #123a1e; color: #4ade80; border: 1px solid #4ade80; }
        .qc-pill-idle    { background: #23262d; color: #9aa1ac; border: 1px solid #444a55; }

        .qc-card {
            border: 1px solid #333844; border-radius: 10px;
            padding: 10px 12px; margin-bottom: 10px; background: #14161b;
        }
        .qc-card-title { font-size: 0.72rem; text-transform: uppercase;
                         letter-spacing: 0.06em; color: #8b93a1; margin-bottom: 6px; }
    </style>
    """,
    unsafe_allow_html=True,
)


def _pill(label: str, kind: str) -> str:
    icon = {"locked": "🔒", "loaded": "🟢", "idle": "⚪"}[kind]
    return f'<span class="qc-pill qc-pill-{kind}">{icon} {label}</span>'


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
    st.session_state["_query_video_seek_label"] = None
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
    labels = {s["session_id"]: f"{Path(s['video_path']).name} · {s['upload_time']}" for s in sessions}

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


def render_system_status_sidebar(ctrl: QueryCamController) -> None:
    if st.button("🔄 Refresh status", use_container_width=True):
        st.rerun()

    stats = get_system_stats()

    st.markdown('<div class="qc-card">', unsafe_allow_html=True)
    st.markdown('<div class="qc-card-title">VRAM (4GB budget)</div>', unsafe_allow_html=True)
    if stats["vram_used_mb"] is not None:
        used, total = stats["vram_used_mb"], stats["vram_total_mb"]
        pct = used / total if total else 0.0
        st.progress(min(pct, 1.0))
        st.caption(f"{used:,.0f} MB used · {total - used:,.0f} MB free · {total:,.0f} MB total "
                   f"({stats['gpu_util_pct']:.0f}% GPU util)")
    else:
        st.caption("No NVIDIA GPU detected on this host — running CPU-only.")
    st.markdown('</div>', unsafe_allow_html=True)

    if stats["cpu_pct"] is not None:
        st.markdown('<div class="qc-card">', unsafe_allow_html=True)
        st.markdown('<div class="qc-card-title">CPU / RAM (16GB budget)</div>', unsafe_allow_html=True)
        st.progress(min(stats["ram_used_gb"] / stats["ram_total_gb"], 1.0))
        st.caption(f"CPU {stats['cpu_pct']:.0f}%  ·  RAM {stats['ram_used_gb']:.1f}/{stats['ram_total_gb']:.1f} GB")
        st.markdown('</div>', unsafe_allow_html=True)

    model_status = ctrl.get_model_status()
    phase = model_status["gpu_lock_phase"]

    st.markdown('<div class="qc-card">', unsafe_allow_html=True)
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
    st.markdown('</div>', unsafe_allow_html=True)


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
                delta=f"{'✅ meets' if met else '⚠️ below'} {target_pct:.0f}% target",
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
                delta=f"{'✅ within' if met else '⚠️ exceeded'} {peak_status['budget_gb']:.2f}GB budget",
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
    st.title("🎥 Query-Cam")
    st.caption("Offline Forensic Video Analysis — 100% air-gapped, no cloud dependency.")

    tab_login, tab_register = st.tabs(["Login", "Create Account"])

    with tab_login:
        with st.form("login_form"):
            username = st.text_input("Username")
            password = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Login", use_container_width=True)
        if submitted:
            result = ctrl.auth.authenticate(username, password)
            if result.success:
                st.session_state.user_id = result.user.user_id
                st.session_state.username = result.user.username
                st.session_state.session_token = result.token
                ctrl.update_ui_display("login_success")
                st.rerun()
            else:
                if "locked" in result.message.lower():
                    st.error("Account locked. Contact admin.")
                else:
                    st.error(result.message)

    with tab_register:
        with st.form("register_form"):
            new_username = st.text_input("Choose a username")
            new_password = st.text_input("Choose a password", type="password")
            reg_submitted = st.form_submit_button("Create Account", use_container_width=True)
        if reg_submitted:
            result = ctrl.auth.register(new_username, new_password)
            (st.success if result.success else st.error)(result.message)


def render_ingestion_tab(ctrl: QueryCamController) -> None:
    st.subheader("📤 Video Ingestion")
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
                f"⏱ **Long-format footage detected** ({format_duration(duration_sec)}, {file_size_mb:.1f} MB). "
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

        if st.button("Start Ingestion", type="primary"):
            with st.status("Starting ingestion...", expanded=True) as status_box:
                def _on_progress(stage: str) -> None:
                    status_box.update(label=stage)
                    status_box.write(stage)

                result = ctrl.process_video_ingestion(
                    str(dest_path),
                    st.session_state.user_id,
                    progress_callback=_on_progress,
                    render_full_video=render_full_video,
                )
                status_box.update(
                    label="Ingestion complete" if result.success else "Ingestion failed",
                    state="complete" if result.success else "error",
                )
            ctrl.update_ui_display(result.message)

            if result.success:
                st.success(f"{result.message} ({result.keyframe_count} keyframes indexed "
                           f"of {result.total_frames} sampled frames)")
                st.session_state.active_session_id = result.session_id
                st.session_state["chat_display"] = []
                st.session_state["_session_preview_path"] = st.session_state.get("_active_preview_path")
                st.session_state["_query_video_seek_sec"] = 0
                st.session_state["_query_video_seek_label"] = None
            else:
                st.error(result.message)

    # Everything below renders on EVERY rerun as long as a session is
    # active — not only right after the "Start Ingestion" button click.
    session_id = st.session_state.get("active_session_id")
    if session_id:
        render_hardware_proof(ctrl, session_id)

        processed_path = ctrl.get_processed_video_path(session_id)
        if processed_path:
            st.markdown("**Processed video** (bounding boxes drawn on frames)")
            st.video(processed_path)

        detections = ctrl.get_session_gallery(session_id)
        st.markdown("**Processed results** (keyframes with detections)")
        if not detections:
            st.caption("No detections yet for the active session.")
        else:
            frames: dict[str, dict] = {}
            for d in detections:
                frames.setdefault(d["frame_id"], {
                    "timestamp_sec": d["timestamp_sec"],
                    "frame_image_path": d["frame_image_path"],
                    "objects": [],
                })["objects"].append(d)

            for frame_id, block in frames.items():
                st.image(block["frame_image_path"], width=480)
                st.caption(f"⏱ {block['timestamp_sec']:.2f}s — {len(block['objects'])} detection(s)")

                obj_cols = st.columns(min(len(block["objects"]), 5))
                for i, obj in enumerate(block["objects"]):
                    with obj_cols[i % len(obj_cols)]:
                        st.image(obj["crop_image_path"], width=120)
                        st.caption(f"{obj['yolo_label']} ({obj['confidence']:.2f})")
                        if obj.get("dominant_colour"):
                            st.caption(f"{colour_text(obj['dominant_colour'])} · {obj['grid_cell']}")
                st.divider()


def render_query_tab(ctrl: QueryCamController) -> None:
    st.subheader("🔎 Forensic Query")

    if not st.session_state.get("active_session_id"):
        st.info("Ingest a video first (Video Ingestion tab) to enable querying.")
        return

    session_id = st.session_state.active_session_id
    st.caption(f"Active session: `{session_id}`")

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
                         "timestamps": ctrl.get_record_timestamps(record),
                         "details": ctrl.get_record_details(record)})
    return messages


@st.fragment
def _query_panel(ctrl: QueryCamController, session_id: str) -> None:
    """PB-19. A fragment: a timestamp click or a new question re-runs ONLY
    this panel, not the whole page (sidebar, other tabs). The chat sits in a
    fixed-height scrolling box, so the video player next to it never moves."""
    # Side-by-side layout: Left = Chat & Clickable Timestamps | Right = Evidence Video Player
    col_chat, col_video = st.columns([1.35, 1], gap="large")

    with col_chat:
        chat_box = st.container(height=520)
        for msg_idx, msg in enumerate(st.session_state.get("chat_display", [])):
            with chat_box.chat_message(msg["role"]):
                st.write(msg["content"])
                timestamps = msg.get("timestamps") or []
                details = msg.get("details") or []
                if timestamps:
                    st.caption("🎯 Click a timestamp to jump to that moment in the video:")
                    btn_cols = st.columns(min(len(timestamps), 4))
                    for t_idx, ts in enumerate(timestamps):
                        with btn_cols[t_idx % len(btn_cols)]:
                            if st.button(
                                f"▶ {ts}",
                                key=f"seek_{session_id}_{msg_idx}_{t_idx}_{ts}",
                                use_container_width=True,
                            ):
                                st.session_state["_query_video_seek_sec"] = _timestamp_to_seconds(ts)
                                st.session_state["_query_video_seek_label"] = ts
                            # Label and position (colour only if asked) straight
                            # from SQLite, so every timestamp is described even
                            # if the LLM's answer text leaves it out.
                            if t_idx < len(details):
                                st.caption(details[t_idx])

    with col_video:
        st.markdown("##### 🎬 Evidence Video Player")
        video_path = _resolve_session_video(ctrl, session_id)
        seek_sec = st.session_state.get("_query_video_seek_sec", 0)
        seek_label = st.session_state.get("_query_video_seek_label")

        if video_path:
            if seek_label:
                st.info(f"⏱ Jumped to timestamp **{seek_label}** ({seek_sec}s)")
            st.video(video_path, start_time=seek_sec)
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
                {"role": "assistant", "content": result.answer, "timestamps": result.timestamps,
                 "details": result.details}
            )
            if result.timestamps:
                st.session_state["_query_video_seek_sec"] = _timestamp_to_seconds(result.timestamps[0])
                st.session_state["_query_video_seek_label"] = result.timestamps[0]
        else:
            st.session_state.chat_display.append({"role": "assistant", "content": f"⚠️ {result.message}"})
        # Full rerun (not only this fragment): the new chat log must also
        # appear in the Chat History and Export PDF tabs, which are built
        # only when the whole page runs.
        st.rerun()


def render_history_tab(ctrl: QueryCamController) -> None:
    st.subheader("🕘 Chat History")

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
        if st.button("🗑️ Clear history for this session"):
            st.session_state["_confirm_clear"] = True
    with col2:
        if st.session_state.get("_confirm_clear"):
            if st.button("Confirm delete (irreversible)", type="primary"):
                ok = ctrl.clear_chat_history(session_id, st.session_state.user_id)
                st.session_state["_confirm_clear"] = False
                if ok:
                    st.session_state["_chat_loaded_for"] = None  # query tab reloads the (now empty) chat
                    st.success("All chat logs for this session were deleted.")
                    st.rerun()
                else:
                    st.error("Could not clear history — see application logs.")


def render_export_tab(ctrl: QueryCamController) -> None:
    st.subheader("📄 Export PDF Report")

    if not st.session_state.get("active_session_id"):
        st.info("No active session yet.")
        return

    session_id = st.session_state.active_session_id
    history = ctrl.get_chat_history(session_id)
    if not history:
        st.caption("No interactions to export yet.")
        return

    options = {f"[{r.log_id}] {r.timestamp} — {r.query_text[:60]}": r.log_id for r in history}
    selected_labels = st.multiselect("Select interactions to include", list(options.keys()))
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
    st.subheader("🛡️ System Audit Logs")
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
                "_query_video_seek_label",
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
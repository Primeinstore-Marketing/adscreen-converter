
import streamlit as st
import ui
import hashlib
import json
import subprocess
import datetime
import logging
import shutil
import zipfile
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

# Resolve ffmpeg binary path (no subprocess at startup — just find the binary)
def _resolve_ffmpeg() -> str:
    # 1. System install (packages.txt installs this on Streamlit Cloud)
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    # 2. imageio-ffmpeg bundled binary
    try:
        import imageio_ffmpeg as _iio
        return _iio.get_ffmpeg_exe()
    except Exception:
        pass
    return "ffmpeg"

_FFMPEG_BIN = _resolve_ffmpeg()


# ── Keep folder paths on folder uploads ───────────────────────────────────────
# For a folder upload the browser reports each file as "Campaign/Menlyn/ad.jpg"
# in the widget state, but Streamlit's server stores only the multipart file
# name ("ad.jpg") and UploadedFile.name comes from that — so the folder and its
# subfolders were lost before the app ever saw them. Restore the reported path.
# Wrapped defensively: if Streamlit's internals change, uploads still work and
# simply arrive without their folder path.
def _keep_upload_paths() -> None:
    try:
        import streamlit.elements.widgets.file_uploader as _fu
        from streamlit.runtime.uploaded_file_manager import UploadedFile as _UF
    except Exception:
        return
    _orig = getattr(_fu, "_get_upload_files", None)
    if _orig is None or getattr(_orig, "_keeps_paths", False):
        return

    def _get_upload_files(widget_value):
        files = _orig(widget_value)
        try:
            names = {i.file_id: i.name for i in widget_value.uploaded_file_info}
            for f in files:
                if isinstance(f, _UF) and "/" in names.get(f.file_id, ""):
                    f.name = names[f.file_id]
        except Exception:
            pass
        return files

    _get_upload_files._keeps_paths = True
    _fu._get_upload_files = _get_upload_files

_keep_upload_paths()

# ──────────────────────────────────────────────
# CONFIG & LOGGING
# ──────────────────────────────────────────────

import sys as _sys

_frozen = getattr(_sys, "frozen", False)

if _frozen:
    import platform
    if platform.system() == "Darwin":
        # macOS: use ~/Library/Application Support/ — always writable, no sandbox issues
        _user_dir = Path.home() / "Library" / "Application Support" / "AdScreen Converter"
    else:
        # Windows: use %APPDATA%
        _user_dir = Path.home() / "AppData" / "Roaming" / "AdScreen Converter"
else:
    _user_dir = Path(__file__).parent

_user_dir.mkdir(parents=True, exist_ok=True)
_log_path = _user_dir / "app.log"

# Build log handlers — fall back to stream-only if the file can't be created
_handlers: list[logging.Handler] = [logging.StreamHandler()]
try:
    _handlers.insert(0, logging.FileHandler(_log_path))
except OSError:
    pass  # Can't write log file — stream only

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=_handlers,
)
log = logging.getLogger(__name__)

BASE_DIR     = Path(_sys._MEIPASS) if _frozen else Path(__file__).parent
TEMPLATE_DIR = BASE_DIR / "templates"
_BASE_IO_DIR = _user_dir  # per-session subdirs created after st.set_page_config

st.set_page_config(
    page_title="Video Converter",
    page_icon="🎬",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# ── Per-session isolated directories (prevents multi-user file conflicts) ──────
import uuid as _uuid
if "session_id" not in st.session_state:
    st.session_state.session_id = _uuid.uuid4().hex[:12]
if "upload_key" not in st.session_state:
    st.session_state.upload_key = 0
if "compress_key" not in st.session_state:
    st.session_state.compress_key = 0
_sess = st.session_state.session_id
INPUT_DIR   = _BASE_IO_DIR / "sessions" / _sess / "input"
OUTPUT_DIR  = _BASE_IO_DIR / "sessions" / _sess / "output"
PREVIEW_DIR = _BASE_IO_DIR / "sessions" / _sess / "previews"
for _d in (INPUT_DIR, OUTPUT_DIR, PREVIEW_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ── Static file serving: files written here are served at /app/static/… ─────
# This lets downloads bypass Streamlit's Python process RAM entirely.
STATIC_SESS_DIR = BASE_DIR / "static" / "sessions" / _sess
STATIC_SESS_DIR.mkdir(parents=True, exist_ok=True)

# Sweep old session static dirs (> 2 h) to keep disk usage low
import time as _time
_static_sessions_root = BASE_DIR / "static" / "sessions"
try:
    _now_ts = _time.time()
    for _old_sdir in _static_sessions_root.iterdir():
        if _old_sdir.name != _sess and _old_sdir.is_dir():
            try:
                if _now_ts - _old_sdir.stat().st_mtime > 7200:
                    shutil.rmtree(_old_sdir, ignore_errors=True)
            except Exception:
                pass
except Exception:
    pass

# ── Keepalive: ping Streamlit's health endpoint every 30 s to prevent sleep ───
import streamlit.components.v1 as _stc
_stc.html("""
<script>
(function() {
    function ping() {
        fetch('/_stcore/health').catch(function(){});
    }
    ping();
    setInterval(ping, 30000);
})();
</script>
""", height=1)

# ── Global colour theme ────────────────────────────────────────────────────────
ui.inject_theme()

# ──────────────────────────────────────────────
# DATA CLASSES
# ──────────────────────────────────────────────

@dataclass
class Template:
    name: str
    formats: list[tuple[int, int]]
    description: str = ""
    tags: list[str] = field(default_factory=list)
    safe_zones: list[dict] = field(default_factory=list)
    # "Malls", "Outdoor" or "Rest of Africa"; mall files predate the field.
    network: str = "Malls"
    # Sub-group in the picker (e.g. "FDN Freeway Network", "Zambia"). Malls
    # are grouped by name instead, so it is empty for them.
    group: str = ""
    slot_seconds: Optional[int] = None
    # Position in the spec sheet, so Outdoor / ROA list in the sheet's order.
    order: int = 0
    # Screens that only take JPEG/PNG artwork (no animation).
    static_only: bool = False

    @property
    def primary_resolution(self) -> str:
        if self.formats:
            w, h = self.formats[0][0], self.formats[0][1]
            return f"{w}×{h}"
        return "—"

    @classmethod
    def from_file(cls, path: Path) -> "Template":
        with open(path) as f:
            data = json.load(f)
        return cls(
            name=data["name"],
            formats=[tuple(fmt) for fmt in data["formats"]],
            description=data.get("description", ""),
            tags=data.get("tags", []),
            safe_zones=data.get("safe_zones", []),
            network=data.get("network", "Malls"),
            group=data.get("group", ""),
            slot_seconds=data.get("slot_seconds"),
            order=int(data.get("order", 0)),
            static_only=bool(data.get("static_only", False)),
        )


# ──────────────────────────────────────────────
# FFMPEG UTILITIES
# ──────────────────────────────────────────────

@st.cache_data(ttl=300)
def ffmpeg_available() -> bool:
    try:
        r = subprocess.run([_FFMPEG_BIN, "-version"], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def probe_video(path: Path) -> tuple[int, int, float]:
    """Return (width, height, duration_seconds) using OpenCV (no ffprobe needed)."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video: {path.name}")
    w   = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h   = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    frames = cap.get(cv2.CAP_PROP_FRAME_COUNT)
    dur = frames / fps if frames > 0 else 0.0
    cap.release()
    if w == 0 or h == 0:
        raise RuntimeError(f"Could not read video metadata for {path.name}")
    return w, h, dur


def image_to_video(src: Path, dst: Path, duration: int = 10) -> None:
    """Convert a still image to a looping MP4."""
    cmd = [
        _FFMPEG_BIN, "-y",
        "-loop", "1",
        "-i", str(src),
        "-t", str(duration),
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=25,format=yuv420p",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        str(dst),
    ]
    _run(cmd)


def generate_thumbnail(src: Path, dst: Path, timestamp: float = 0.5) -> None:
    """Extract a JPEG thumbnail from a video."""
    cmd = [
        _FFMPEG_BIN, "-y",
        "-ss", str(timestamp),
        "-i", str(src),
        "-vframes", "1",
        "-q:v", "3",
        str(dst),
    ]
    _run(cmd, check=False)


def export_format(
    src: Path,
    dst: Path,
    width: int,
    height: int,
    crf: int = 18,
    preset: str = "slow",
    max_duration: "int | None" = None,
) -> subprocess.CompletedProcess:
    """Export a video to the target resolution.

    Only ever a uniform resize. The caller must only send screens whose shape
    matches the ad (see plan_exports): nothing is cropped, padded, stretched
    or squashed here. A mismatched ad goes back to the client instead.

    max_duration:
      Hard cap in seconds. DOOH playout slots are fixed, so anything longer is
      trimmed to fit. Sources already under the cap are left untouched — padding
      them would alter the creative. Previously no cap existed at all and
      uploaded videos exported at their original length.
    """
    vf = f"scale={width}:{height}:flags=lanczos,setsar=1"
    cmd = [_FFMPEG_BIN, "-y", "-i", str(src)]
    if max_duration:
        cmd += ["-t", str(max_duration)]
    cmd += [
        "-vf", vf,
        "-c:v", "libx264",
        "-crf", str(crf),
        "-preset", preset,
        # Without this, 4:2:2 / 4:4:4 masters (ProRes, PNG) produced High 4:2:2
        # profile files that many screen players refuse to decode.
        "-pix_fmt", "yuv420p",
        "-an",
        "-movflags", "+faststart",
        str(dst),
    ]
    return _run(cmd)


def export_still(src: Path, dst: Path, width: int, height: int) -> None:
    """Resize a still (JPEG/PNG) as a whole for a static-only screen. Like
    export_format, only ever a uniform resize of a shape-matched ad."""
    cmd = [_FFMPEG_BIN, "-y", "-i", str(src),
           "-vf", f"scale={width}:{height}:flags=lanczos,setsar=1",
           "-frames:v", "1"]
    if dst.suffix.lower() in (".jpg", ".jpeg"):
        cmd += ["-q:v", "2"]
    _run(cmd + [str(dst)])


def _mime(path: Path) -> str:
    return {".png": "image/png", ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg"}.get(path.suffix.lower(), "video/mp4")


def _run(cmd: list, check: bool = True) -> subprocess.CompletedProcess:
    log.info("Running: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if check and result.returncode != 0:
        log.error("stderr: %s", result.stderr)
        raise RuntimeError(result.stderr[-500:])
    return result


# ──────────────────────────────────────────────
# TEMPLATE LOADER
# ──────────────────────────────────────────────

@st.cache_data(ttl=60)
def load_templates() -> dict[str, Template]:
    templates = {}
    for p in sorted(TEMPLATE_DIR.glob("*.json")):
        try:
            t = Template.from_file(p)
            display = f"{t.name}  —  {t.primary_resolution}  ({len(t.formats)} formats)"
            templates[display] = t
        except Exception as exc:
            log.warning("Skipping %s: %s", p.name, exc)
    return templates


# ──────────────────────────────────────────────
# EXPORT PLANNING
# ──────────────────────────────────────────────

# How far an ad's shape may differ from a screen's and still be resized onto
# it. 1% is below what the eye can see (a 1366×768 ad on a 1920×1080 screen is
# 0.05% off); anything more would visibly squash or stretch the creative.
RATIO_TOLERANCE = 0.01


@dataclass
class FormatPlan:
    """Export plan for one target resolution."""
    width: int
    height: int
    label: str = ""
    fits: bool = True
    static_only: bool = False


def shapes_match(src_w: int, src_h: int, dst_w: int, dst_h: int) -> bool:
    return abs((src_w / src_h) / (dst_w / dst_h) - 1) <= RATIO_TOLERANCE


def ratio_label(w: int, h: int) -> str:
    """'16:9' for 1920×1080; falls back to a decimal for odd sizes."""
    from math import gcd
    g = gcd(w, h)
    rw, rh = w // g, h // g
    return f"{rw}:{rh}" if max(rw, rh) <= 64 else f"{w / h:.2f}:1"


def plan_exports(template: Template, video_w: int, video_h: int) -> list[FormatPlan]:
    """One plan per screen size, marking whether the ad's shape fits it.

    Ads are never cropped, padded, stretched or squashed. A screen whose shape
    differs from the ad's is marked fits=False: the creative has to go back to
    the client for a version made at that size.
    """
    plans = []
    for fmt in template.formats:
        target_w, target_h = fmt[0], fmt[1]
        label = fmt[2] if len(fmt) > 2 else ""
        plans.append(FormatPlan(width=target_w, height=target_h, label=label,
                                fits=shapes_match(video_w, video_h, target_w, target_h),
                                static_only=template.static_only))
    return plans


@st.cache_data(show_spinner=False, max_entries=512)
def screen_preview(thumb: str, _mtime: float, width: int, height: int,
                   max_side: int = 360) -> Optional[bytes]:
    """JPEG of the ad resized to one screen — the whole frame, uniformly.
    _mtime only busts the cache when the thumbnail is regenerated."""
    try:
        from PIL import Image
        import io
        with Image.open(thumb) as img:
            img = img.convert("RGB")
            k = max_side / max(width, height)
            img = img.resize((max(1, round(width * k)), max(1, round(height * k))),
                             Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=85)
            return buf.getvalue()
    except Exception as exc:
        log.warning("screen_preview failed for %s: %s", thumb, exc)
        return None


def _keep_name(text: str) -> str:
    """The user's own file name, kept as typed (spaces, case, punctuation) —
    only characters that are invalid in file names on Windows or macOS go."""
    import re
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", text).strip(" .") or "export"


def _safe_name(text: str) -> str:
    """Filesystem-safe file stem: no path separators or shell-hostile characters."""
    import re
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._") or "export"


# ──────────────────────────────────────────────
# ZIP HELPER
# ──────────────────────────────────────────────

def zip_outputs(files: list[Path], output_dir: Path, root: Optional[Path] = None,
                name: str = "export") -> Path:
    """Bundle files into a ZIP. With `root`, entries keep their folder path
    relative to it; otherwise they are stored flat by file name.

    Entries are stored, not deflated: MP4/JPEG/PNG are already compressed, so
    deflate only burned CPU time for a ~1% gain."""
    # Named after the user's own files, without a timestamp suffix. Each
    # export/compress run writes into a freshly cleared directory, so this
    # cannot collide with a previous run's ZIP.
    zip_path = output_dir / f"{name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for f in files:
            zf.write(f, str(f.relative_to(root)) if root else f.name)
    return zip_path


# ──────────────────────────────────────────────
# UI  ─  SHARED
# ──────────────────────────────────────────────

def _bind(key: str) -> dict:
    """Widget kwargs that keep a setting under `key` across tab switches.

    Streamlit drops a widget's own session_state entry on any run where the
    widget isn't drawn — switching to Compress and back used to reset every
    setting. The value therefore lives under `key`; the widget gets a shadow
    key that is re-seeded from it on each draw.
    """
    wkey = f"_w_{key}"
    st.session_state[wkey] = st.session_state[key]
    return {"key": wkey,
            "on_change": lambda: st.session_state.__setitem__(key, st.session_state[wkey])}


def _go(tab: str) -> None:
    st.session_state.active_tab = tab
    st.rerun()


def _start_over() -> None:
    for _k in ["selected_keys", "custom_formats", "ae_template",
               "compress_queued_files", "comp_results", "export_results",
               "source_sig", "source_path", "source_name", "importance_boxes"]:
        st.session_state.pop(_k, None)
    st.session_state.upload_key += 1
    st.session_state.compress_key += 1
    _go("convert")


_TABS = {"convert": "Convert to screens", "compress": "Compress files"}

# ── Header: brand on the left, the two jobs on the right ──────────────────────
# A horizontal container (not columns) so it wraps cleanly on a phone.
with st.container(horizontal=True, horizontal_alignment="distribute",
                  vertical_alignment="center", key="app_header"):
    ui.app_header(BASE_DIR / "img" / "logo_header.png", "Video Converter",
                  "One master file → every screen format")
    ui.segmented("Task", list(_TABS), key="active_tab", default="convert",
                 format_func=_TABS.get, label_visibility="collapsed")

st.write("")

# ══════════════════════════════════════════════
# PAGE 2 — COMPRESS
# ══════════════════════════════════════════════

_IMG_EXT   = {".jpg", ".jpeg", ".png", ".webp"}
_VID_EXT   = {".mp4", ".mov", ".m4v"}
_GIF_EXT   = {".gif"}
_MEDIA_EXT = _IMG_EXT | _VID_EXT | _GIF_EXT

# level: (video CRF, JPEG/WebP quality, GIF colours, GIF fps)
# Resolution is never changed. The old CRF ladder (22/28/34/40) went well past
# the point of visible blocking; this one tops out where H.264 still holds up
# on a large screen.
COMPRESS_LEVELS = {
    "Light":   (20, 92, 256, 25),
    "Medium":  (23, 86, 192, 20),
    "High":    (26, 80, 128, 15),
    "Maximum": (30, 72, 64, 12),
}

COMPRESS_ROOT = _BASE_IO_DIR / "sessions" / _sess / "compress"

import os as _os
_COMPRESS_WORKERS = max(1, min(4, (_os.cpu_count() or 2) // 2))
_FFMPEG_THREADS   = max(1, (_os.cpu_count() or 2) // _COMPRESS_WORKERS)


def _clean_relpath(name: str) -> Optional[Path]:
    """Turn an uploaded name ("Campaign/Rosebank/ad.jpg") into a safe relative
    path, dropping anything that could climb out of the work directory."""
    from pathlib import PurePosixPath
    parts = [p for p in PurePosixPath(name.replace("\\", "/")).parts
             if p not in ("", ".", "..", "/")]
    # __MACOSX/ and ._name are Finder metadata inside ZIPs, not media.
    if not parts or parts[0] == "__MACOSX" or parts[-1].startswith("."):
        return None
    return Path(*parts)


def _batch_name(rel_paths: list[str]) -> str:
    """ZIP name for a compress batch, taken from the user's own names:
    the uploaded folder if everything came from one; otherwise the part the
    file names share ("Summer Sale 1080x1920", "Summer Sale 600x720" →
    "Summer Sale"); otherwise the first file's name."""
    import os.path
    paths = [Path(p) for p in rel_paths]
    tops = {p.parts[0] for p in paths if len(p.parts) > 1}
    if len(tops) == 1 and all(len(p.parts) > 1 for p in paths):
        return _keep_name(tops.pop())
    stems = sorted(p.stem for p in paths)
    shared = os.path.commonprefix(stems).rstrip(" _-.(")
    if len(paths) > 1 and len(shared) >= 3:
        return _keep_name(shared)
    return _keep_name(stems[0])


def compress_one(src: Path, dst: Path, level: str) -> tuple[Path, bool]:
    """Compress one file at its original resolution.

    Returns (written_path, kept_original). If the re-encode comes out no
    smaller than the source — common for files that were already exported
    efficiently — the original is copied through instead.
    """
    v_crf, img_q, gif_colours, gif_fps = COMPRESS_LEVELS[level]
    ext = src.suffix.lower()
    dst.parent.mkdir(parents=True, exist_ok=True)

    if ext in _IMG_EXT:
        from PIL import Image
        out = dst.with_suffix(ext)
        with Image.open(src) as im:
            extra = {k: im.info[k] for k in ("icc_profile", "exif") if im.info.get(k)}
            if ext in (".jpg", ".jpeg"):
                if im.mode not in ("RGB", "L", "CMYK"):
                    im = im.convert("RGB")
                im.save(out, "JPEG", quality=img_q, optimize=True, progressive=True,
                        subsampling=0 if level == "Light" else 2, **extra)
            elif ext == ".webp":
                im.save(out, "WEBP", quality=img_q, method=6, **extra)
            else:  # PNG — lossless at Light/Medium, palette at High/Maximum
                if level in ("High", "Maximum"):
                    colours = 256 if level == "High" else 128
                    method = (Image.Quantize.FASTOCTREE if im.mode == "RGBA"
                              else Image.Quantize.MEDIANCUT)
                    im = im.convert("RGBA" if "A" in im.mode else "RGB")
                    im = im.quantize(colors=colours, method=method,
                                     dither=Image.Dither.FLOYDSTEINBERG)
                im.save(out, "PNG", optimize=True,
                        **{k: v for k, v in extra.items() if k == "icc_profile"})
    elif ext in _GIF_EXT:
        out = dst.with_suffix(".gif")
        palette = out.with_name(f"_palette_{out.stem}.png")
        _run([_FFMPEG_BIN, "-y", "-i", str(src),
              "-vf", f"fps={gif_fps},palettegen=max_colors={gif_colours}:stats_mode=diff",
              str(palette)])
        _run([_FFMPEG_BIN, "-y", "-i", str(src), "-i", str(palette),
              "-filter_complex", f"fps={gif_fps}[x];[x][1:v]paletteuse=dither=bayer",
              str(out)])
        palette.unlink(missing_ok=True)
    else:
        out = dst.with_suffix(".mp4")
        _run([_FFMPEG_BIN, "-y", "-i", str(src),
              "-c:v", "libx264", "-crf", str(v_crf), "-preset", "medium",
              "-pix_fmt", "yuv420p", "-threads", str(_FFMPEG_THREADS),
              "-an", "-movflags", "+faststart",
              str(out)])

    if out.stat().st_size >= src.stat().st_size:
        out.unlink(missing_ok=True)
        out = dst.with_suffix(src.suffix)
        shutil.copyfile(src, out)
        return out, True
    return out, False


_LEVEL_HINT = {
    "Light":   "Best quality — a modest saving.",
    "Medium":  "Recommended — smaller files, no visible difference on screen.",
    "High":    "Much smaller — fine detail may soften slightly.",
    "Maximum": "Smallest files — use only when a size limit forces it.",
}


if st.session_state.active_tab == "compress":
    # Converted files handed over from the Convert tab
    _queued = st.session_state.get("compress_queued_files", [])
    _queued = [p for p in _queued if Path(p).exists()]  # drop any stale paths

    # ════════════════════════════════════
    # STEP 1 — Add files
    # ════════════════════════════════════
    with ui.card("comp_files"):
        _c_hdr = st.empty()

        if _queued:
            _qa, _qb = st.columns([4, 1], vertical_alignment="center")
            with _qa:
                st.info(f"{len(_queued)} converted file(s) from your last export are "
                        "ready to compress. You can add more below.")
            with _qb:
                if st.button("Remove", type="secondary", key="clear_queued",
                             use_container_width=True):
                    st.session_state.compress_queued_files = []
                    st.rerun()

        _src_mode = ui.segmented(
            "Upload", ["Files", "Folder"], key="comp_src_mode", default="Files",
            format_func={"Files": "Files or ZIPs", "Folder": "A whole folder"}.get,
            label_visibility="collapsed",
        )
        if _src_mode == "Folder":
            comp_uploaded = st.file_uploader(
                "Choose a folder — every image and video inside it (including "
                "subfolders) is compressed and the folder structure is kept.",
                type=sorted(e.lstrip(".") for e in _MEDIA_EXT),
                key=f"compress_dir_{st.session_state.compress_key}",
                accept_multiple_files="directory",
            )
        else:
            comp_uploaded = st.file_uploader(
                "Drop images, videos or ZIP archives — JPG, PNG, WEBP, GIF, MP4, MOV.",
                type=sorted(e.lstrip(".") for e in _MEDIA_EXT) + ["zip"],
                key=f"compress_upload_{st.session_state.compress_key}",
                accept_multiple_files=True,
            )
        comp_uploaded = comp_uploaded or []

        with _c_hdr.container():
            ui.step_header(1, "Add files",
                           "Resolution never changes and nothing is cropped.",
                           done=bool(comp_uploaded or _queued))

    # ════════════════════════════════════
    # STEP 2 — Compress
    # ════════════════════════════════════
    with ui.card("comp_run"):
        ui.step_header(2, "Choose how small")
        st.session_state.setdefault("comp_level", "Medium")
        comp_level = st.select_slider(
            "Compression level",
            options=list(COMPRESS_LEVELS),
            label_visibility="collapsed",
            **_bind("comp_level"),
        )
        st.caption(_LEVEL_HINT[comp_level])

        # File list from metadata only — no f.read() here, runs on every render
        total_orig_mb = 0.0
        file_meta = []   # (display_name, size_mb, is_queued, source)
        for f in comp_uploaded:
            mb = (getattr(f, "size", None) or 0) / 1_000_000
            total_orig_mb += mb
            file_meta.append((f.name, mb, False, f))
        for p in _queued:
            p = Path(p)
            mb = p.stat().st_size / 1_000_000
            total_orig_mb += mb
            file_meta.append((p.name, mb, True, p))

        if file_meta:
            with st.expander(f"{len(file_meta)} item(s) · {total_orig_mb:.1f} MB in total"):
                for name, mb, _, _ in file_meta:
                    st.caption(f"{name}  —  {mb:.1f} MB")

        with ui.cta("compress"):
            _comp_clicked = st.button(
                f"Compress {len(file_meta)} item(s)" if file_meta else "Compress",
                type="primary", key="compress_btn", use_container_width=True,
                disabled=not file_meta,
            )
        if not file_meta:
            st.caption("Add at least one file in step 1.")

        if _comp_clicked:
            st.session_state.pop("comp_results", None)

            # Fresh work area per run: earlier runs' files never leak into this ZIP.
            shutil.rmtree(COMPRESS_ROOT, ignore_errors=True)
            _run_dir = COMPRESS_ROOT / _uuid.uuid4().hex[:8]
            _in_dir, _out_dir = _run_dir / "in", _run_dir / "out"
            _in_dir.mkdir(parents=True)
            _out_dir.mkdir(parents=True)

            # Gather (relative path, source file) for every media file.
            jobs: list[tuple[Path, Path]] = []
            _taken: set[Path] = set()

            def _claim(rel: Path) -> Path:
                cand, n = rel, 1
                while cand.with_suffix("") in _taken:
                    n += 1
                    cand = rel.with_name(f"{rel.stem}_{n}{rel.suffix}")
                _taken.add(cand.with_suffix(""))
                return cand

            with st.spinner("Reading files…"):
                for name, mb, is_queued, src in file_meta:
                    try:
                        if is_queued:
                            jobs.append((_claim(Path(src.name)), Path(src)))
                            continue
                        rel = _clean_relpath(src.name)
                        if rel is None:
                            continue
                        if rel.suffix.lower() == ".zip":
                            import io
                            with zipfile.ZipFile(io.BytesIO(src.getvalue())) as zf:
                                for info in zf.infolist():
                                    member = _clean_relpath(info.filename)
                                    if (info.is_dir() or member is None
                                            or member.suffix.lower() not in _MEDIA_EXT):
                                        continue
                                    member = _claim(Path(rel.stem) / member)
                                    dest = _in_dir / member
                                    dest.parent.mkdir(parents=True, exist_ok=True)
                                    with zf.open(info) as zsrc, open(dest, "wb") as zdst:
                                        shutil.copyfileobj(zsrc, zdst)
                                    jobs.append((member, dest))
                        elif rel.suffix.lower() in _MEDIA_EXT:
                            rel = _claim(rel)
                            dest = _in_dir / rel
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(src.getvalue())
                            jobs.append((rel, dest))
                    except Exception as exc:
                        st.error(f"Could not read {name}: {exc}")
                        log.error("Compress intake failed for %s: %s", name, exc)

            if not jobs:
                st.warning("No images or videos found to compress.")
                st.stop()

            # Encode in parallel. Each ffmpeg gets a share of the cores, so a
            # batch of short clips or stills no longer queues behind one file.
            from concurrent.futures import ThreadPoolExecutor, as_completed
            _comp_outputs = []   # (out_path, rel_out, orig_mb, new_mb, kept_original)
            _failures = []
            progress = st.progress(0.0, text=f"Compressing 0 of {len(jobs)}…")
            with ThreadPoolExecutor(max_workers=_COMPRESS_WORKERS) as pool:
                futs = {pool.submit(compress_one, src, _out_dir / rel, comp_level): (rel, src)
                        for rel, src in jobs}
                for done_n, fut in enumerate(as_completed(futs), 1):
                    rel, src = futs[fut]
                    try:
                        out, kept = fut.result()
                        _comp_outputs.append((
                            str(out), str(out.relative_to(_out_dir)),
                            src.stat().st_size / 1_000_000,
                            out.stat().st_size / 1_000_000, kept,
                        ))
                    except Exception as exc:
                        _failures.append(f"{rel}: {str(exc)[-300:]}")
                        log.error("Compress failed for %s: %s", rel, exc)
                    progress.progress(done_n / len(jobs),
                                      text=f"Compressing {done_n} of {len(jobs)}…")
            progress.empty()
            _comp_outputs.sort(key=lambda r: r[1])

            _zip_path_str = None
            if len(_comp_outputs) > 1:
                try:
                    _zp = zip_outputs([Path(r[0]) for r in _comp_outputs], _run_dir,
                                      root=_out_dir,
                                      name=_batch_name([r[1] for r in _comp_outputs]))
                    _zip_path_str = str(_zp)
                except Exception as _exc:
                    log.error("ZIP creation failed: %s", _exc)

            st.session_state.comp_results = {
                "outputs":       _comp_outputs,
                "failures":      _failures,
                "total_orig_mb": sum(r[2] for r in _comp_outputs),
                "total_new_mb":  sum(r[3] for r in _comp_outputs),
                "zip_path":      _zip_path_str,
            }
            st.rerun()

    # ── Results — driven by session state, survives all reruns ───────────────
    _res = st.session_state.get("comp_results")
    if _res:
        with ui.card("comp_results"):
            _outputs = _res["outputs"]
            _t_orig  = _res["total_orig_mb"]
            _t_new   = _res["total_new_mb"]
            _pct     = ((_t_orig - _t_new) / _t_orig * 100) if _t_orig else 0

            if _outputs:
                ui.done_banner(f"{len(_outputs)} file(s) compressed — {_pct:.0f}% smaller",
                               f"{_t_orig:.1f} MB → {_t_new:.1f} MB")
            _kept = sum(1 for r in _outputs if r[4])
            if _kept:
                st.caption(f"{_kept} file(s) were already as small as a re-encode would "
                           "make them, so they are included unchanged.")
            if _res.get("failures"):
                with st.expander(f"{len(_res['failures'])} file(s) failed — see why"):
                    for _f in _res["failures"]:
                        st.error(_f)

            _valid = [r for r in _outputs if Path(r[0]).exists()]
            if _outputs and not _valid:
                st.warning("These files are no longer available. Please compress again.")
            elif _valid:
                _mimes = {".gif": "image/gif", ".png": "image/png", ".webp": "image/webp",
                          ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".mov": "video/quicktime"}
                # ZIP first — for a folder batch it is the only sensible download.
                _zip_path = _res.get("zip_path")
                with ui.cta("comp_dl"):
                    if _zip_path and Path(_zip_path).exists():
                        st.download_button(
                            label=f"Download all as ZIP · "
                                  f"{Path(_zip_path).stat().st_size / 1_000_000:.1f} MB",
                            data=open(_zip_path, "rb"),
                            file_name=Path(_zip_path).name,
                            mime="application/zip",
                            key="comp_dl_zip", type="primary",
                            icon=":material/download:",
                            use_container_width=True,
                        )
                    elif len(_valid) == 1:
                        _vp = Path(_valid[0][0])
                        st.download_button(
                            label=f"Download {_vp.name} · {_valid[0][3]:.1f} MB",
                            data=open(_vp, "rb"), file_name=_vp.name,
                            mime=_mimes.get(_vp.suffix.lower(), "video/mp4"),
                            key="comp_dl_0", type="primary",
                            icon=":material/download:",
                            use_container_width=True,
                        )

                with st.expander("File-by-file details", expanded=len(_valid) <= 6):
                    st.dataframe(
                        [{"File": rel, "Before (MB)": round(o, 2), "After (MB)": round(n, 2),
                          "Saved": "unchanged" if kept else f"−{((o - n) / o * 100) if o else 0:.0f}%"}
                         for _, rel, o, n, kept in _outputs],
                        hide_index=True, use_container_width=True,
                        height=min(38 + 35 * len(_outputs), 400),
                    )
                    # Single-file buttons only for small batches; a folder of
                    # hundreds would bury the page in buttons.
                    if 1 < len(_valid) <= 6:
                        _dl_cols = st.columns(3)
                        for _vi, (_vp, _rel, _vo, _vn, _vk) in enumerate(_valid):
                            _vp = Path(_vp)
                            with _dl_cols[_vi % 3]:
                                st.download_button(
                                    label=f"{_vp.name} · {_vn:.1f} MB",
                                    data=open(_vp, "rb"),
                                    file_name=_vp.name,
                                    mime=_mimes.get(_vp.suffix.lower(), "video/mp4"),
                                    key=f"comp_dl_{_vi}",
                                    use_container_width=True,
                                )

            st.caption("What next?")
            _ca, _cb, _cc = st.columns(3)
            with _ca:
                if st.button("Compress more files", icon=":material/add:",
                             use_container_width=True, key="comp_next_more"):
                    st.session_state.compress_key += 1
                    st.session_state.pop("comp_results", None)
                    st.session_state.compress_queued_files = []
                    st.rerun()
            with _cb:
                if st.button("Convert an ad", icon=":material/devices:",
                             use_container_width=True, key="comp_next_convert"):
                    _go("convert")
            with _cc:
                if st.button("Start over", icon=":material/restart_alt:",
                             use_container_width=True, key="comp_next_fresh"):
                    _start_over()


# ══════════════════════════════════════════════
# CONVERT
# ══════════════════════════════════════════════

_DURATIONS = {10: "10 sec", 15: "15 sec", 30: "30 sec", "custom": "Custom"}
_NETWORKS = ["Malls", "Outdoor", "Rest of Africa"]
_NET_ALL = {"Malls": "All malls", "Outdoor": "All outdoor networks",
            "Rest of Africa": "All countries"}
_NET_GROUP = {"Malls": "Mall", "Outdoor": "Network", "Rest of Africa": "Country"}
_NET_GROUP_PLURAL = {"Malls": "malls", "Outdoor": "networks",
                     "Rest of Africa": "countries"}
_NET_SEARCH = {
    "Malls": "Search or pick screens — type a mall, screen or size…",
    "Outdoor": "Search or pick sites — type a site code (UDN003, RTV015), place or size…",
    "Rest of Africa": "Search or pick screens — type a country, city, code or size…",
}
_SETTING_DEFAULTS = {
    "set_duration": 10, "set_custom_secs": 20,
    "set_crf": 18, "set_preset": "slow",
}


def _load_master(name: str, _payload: bytes, slot_duration: int) -> Optional[dict]:
    """Write the upload to disk, convert stills, probe and analyse it.

    Streamlit re-runs this whole script on every widget interaction. Without a
    guard, each click re-wrote the upload to disk, re-encoded stills to video,
    and re-probed metadata — several seconds of ffmpeg per
    click. Everything here is therefore keyed on a hash of the file's contents.
    Returns None (after showing the reason) if the file can't be used.
    """
    _sig = hashlib.sha256(_payload).hexdigest()[:16] + f"-{slot_duration}"

    file_ext   = Path(name).suffix.lower()
    input_path = INPUT_DIR / name

    if st.session_state.get("source_sig") != _sig:
        # A new master invalidates everything derived from the old one —
        # thumbnails and the previous export results.
        for _dir in (INPUT_DIR, PREVIEW_DIR):
            for _old in _dir.iterdir():
                try:
                    _old.unlink()
                except Exception:
                    pass
        st.session_state.pop("export_results", None)
        st.session_state.pop("importance_boxes", None)
        input_path.write_bytes(_payload)

        if file_ext in (".jpg", ".jpeg", ".png"):
            video_path = INPUT_DIR / "converted_video.mp4"
            with st.spinner(f"Turning your image into a {slot_duration}s video…"):
                try:
                    image_to_video(input_path, video_path, slot_duration)
                    input_path = video_path
                except RuntimeError as exc:
                    st.error(f"Couldn't convert this image: {exc}")
                    return None

        st.session_state.source_sig  = _sig
        st.session_state.source_path = str(input_path)
    else:
        input_path = Path(st.session_state.source_path)
        if not input_path.exists():
            # Session scratch was swept — force a clean re-ingest next run
            st.session_state.pop("source_sig", None)
            st.rerun()

    try:
        video_w, video_h, duration = probe_video(input_path)
    except RuntimeError as exc:
        st.error(f"Couldn't read this file: {exc}")
        return None

    thumb_path = PREVIEW_DIR / "thumb.jpg"
    if not thumb_path.exists():
        generate_thumbnail(input_path, thumb_path)

    return {
        "name": name, "ext": file_ext, "path": input_path,
        "w": video_w, "h": video_h, "duration": duration,
        "thumb": thumb_path,
    }


if st.session_state.active_tab == "convert":
    templates = load_templates()

    if not templates:
        st.warning(
            "No templates found in `templates/`. "
            "Add a JSON file like the example below to get started."
        )
        st.code(
            json.dumps(
                {
                    "name": "Mall Atrium",
                    "description": "Landscape + portrait screens at main entrance",
                    "tags": ["mall", "atrium"],
                    "formats": [[1920, 1080], [1080, 1920], [1080, 1080]],
                    "safe_zones": [{"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8}],
                },
                indent=2,
            ),
            language="json",
        )
        st.stop()

    # ── Session state ──────────────────────────────
    st.session_state.setdefault("selected_keys", [])
    st.session_state.setdefault("custom_formats", [])
    for _k, _v in _SETTING_DEFAULTS.items():
        st.session_state.setdefault(_k, _v)

    # Settings are drawn in step 3 but needed from step 1 on (a still image is
    # rendered to the slot length as soon as it is uploaded). Widget callbacks
    # update these keys before the script re-runs, so reading them here is
    # always current.
    slot_duration   = (int(st.session_state.set_custom_secs)
                       if st.session_state.set_duration == "custom"
                       else int(st.session_state.set_duration))
    crf             = int(st.session_state.set_crf)
    preset          = st.session_state.set_preset

    all_keys = sorted(templates.keys())

    # ════════════════════════════════════
    # STEP 1 — Upload
    # ════════════════════════════════════
    source: Optional[dict] = None
    with ui.card("upload"):
        _hdr1 = st.empty()
        _up_key = f"master_upload_{st.session_state.upload_key}"

        def _on_upload_change():
            # Only a deliberate remove (✕) forgets the ad. Streamlit also empties
            # the uploader when the user visits the Compress tab, which used to
            # silently drop their ad; that case keeps the saved copy below.
            if st.session_state.get(_up_key) is None:
                st.session_state.pop("source_name", None)

        uploaded = st.file_uploader(
            "Upload your ad",
            type=["mp4", "mov", "jpg", "jpeg", "png"],
            label_visibility="collapsed",
            key=_up_key, on_change=_on_upload_change,
        )
        if uploaded:
            st.session_state.source_name = uploaded.name
            source = _load_master(uploaded.name, uploaded.getvalue(), slot_duration)
        elif st.session_state.get("source_name"):
            _kept = INPUT_DIR / st.session_state.source_name
            if _kept.exists():
                st.caption(f"Using **{_kept.name}** from earlier. Drop a new file "
                           "above to replace it.")
                source = _load_master(_kept.name, _kept.read_bytes(), slot_duration)
            else:
                st.session_state.pop("source_name", None)

        # A clip made for a 10, 15 or 30s slot sets the ad length itself, once
        # per file. The default 10s used to cut every 15s ad short unless the
        # user remembered to change it in step 3.
        if (source and source["ext"] not in (".jpg", ".jpeg", ".png")
                and source["duration"]):
            _tag = f"{source['name']}|{source['duration']:.2f}"
            if st.session_state.get("_len_matched") != _tag:
                st.session_state._len_matched = _tag
                _match = next((d for d in (10, 15, 30)
                               if abs(source["duration"] - d) <= 0.5), None)
                if _match and _match != slot_duration:
                    st.session_state.set_duration = _match
                    st.session_state._len_note = (f"Ad length set to **{_match}s** "
                                                  "to match this clip.")
                    st.rerun()

        if source:
            _pa, _pb = st.columns([1, 1.3], gap="medium")
            with _pa:
                # Show the ad itself — the original image, or the video
                # playing — not just one frame of it.
                _is_still = source["ext"] in (".jpg", ".jpeg", ".png")
                _orig = INPUT_DIR / source["name"]
                if _is_still and _orig.exists():
                    st.image(str(_orig), use_container_width=True)
                elif source["path"].exists():
                    st.video(str(source["path"]), muted=True)
                elif source["thumb"].exists():
                    st.image(str(source["thumb"]), use_container_width=True)
            with _pb:
                _dur = source["duration"]
                _len = (f"{_dur:.1f}s → {min(_dur, slot_duration):.0f}s"
                        if _dur else "—")
                ui.facts([
                    ("Size", f"{source['w']}×{source['h']}"),
                    ("Length", _len),
                    ("Type", "Still image" if source["ext"] in (".jpg", ".jpeg", ".png")
                             else "Video"),
                    ("Shape", ratio_label(source["w"], source["h"])),
                ])
                if st.session_state.get("_len_note"):
                    st.success(st.session_state.pop("_len_note"),
                               icon=":material/timer:")
                # Say plainly what the slot length does to this specific file,
                # before the user spends time on an export.
                if _dur and _dur > slot_duration + 0.05:
                    st.warning(f"This clip is {_dur:.1f}s, so only the **first "
                               f"{slot_duration}s** will be used. Change the ad "
                               "length in step 3 if that's wrong.")
                elif _dur and _dur < slot_duration - 0.05:
                    st.info(f"This clip is {_dur:.1f}s — shorter than the "
                            f"{slot_duration}s slot. It exports at its own length "
                            "and isn't padded or looped.")

        with _hdr1.container():
            ui.step_header(1, "Upload your ad",
                           "A video (MP4, MOV) or an image (JPG, PNG). Images become "
                           "a video of the ad length.",
                           done=source is not None)

    # ════════════════════════════════════
    # STEP 2 — Screens
    # ════════════════════════════════════
    with ui.card("screens"):
        _hdr2 = st.empty()

        # Network first (Malls / Outdoor / Rest of Africa), then a group
        # within it. Selections in one network survive switching to another.
        _networks = [n for n in _NETWORKS if any(t.network == n for t in templates.values())]
        _net = ui.segmented("Network", _networks, key="tmpl_network",
                            default=_networks[0], label_visibility="collapsed")
        _net_keys = sorted((k for k in all_keys if templates[k].network == _net),
                           key=lambda k: (templates[k].order, k))

        # Outdoor and ROA files name their group (network or country). Mall
        # grouping is derived from the template name ("Menlyn Sky", "Monte
        # Casino Piazza") — the label is the longest run of shared leading words.
        _groups: dict[str, list[str]] = {}
        for _k in _net_keys:
            _groups.setdefault(templates[_k].group or templates[_k].name.split()[0],
                               []).append(_k)

        def _group_label(keys: list[str]) -> str:
            words = [templates[k].name.split() for k in keys]
            shared: list[str] = []
            for i in range(min(len(w) for w in words)):
                if all(w[i] == words[0][i] for w in words):
                    shared.append(words[0][i])
                else:
                    break
            return (" ".join(shared)).rstrip(" -—·") or templates[keys[0]].name

        if _net == "Malls":
            _labelled = sorted(
                ((_group_label(ks), ks) for ks in _groups.values()),
                key=lambda pair: (-len(pair[1]), pair[0]),
            )
        else:  # keep the spec sheet's order of networks / countries
            _labelled = list(_groups.items())

        # With an ad loaded, every screen says up front whether the ad can go
        # on it. Users used to pick screens blind and only learn in step 4
        # that most had to go back to the client.
        _is_still = bool(source and source["ext"] in (".jpg", ".jpeg", ".png"))

        def _fit(key: str) -> Optional[str]:
            """None without an ad; else "fits", "shape" or "still"."""
            if not source:
                return None
            t = templates[key]
            if not all(shapes_match(source["w"], source["h"], f[0], f[1])
                       for f in t.formats):
                return "shape"
            if t.static_only and not _is_still:
                return "still"
            return "fits"

        _FIT_MARK = {"fits": "✓ fits", "shape": "✗ wrong shape",
                     "still": "✗ static only"}

        def _option_label(key: str) -> str:
            t = templates[key]
            detail = (f"{len(t.formats)} formats" if len(t.formats) > 1
                      else t.primary_resolution)
            fit = _fit(key)
            extra = [x for x in (t.description if t.network != "Malls" else "",
                                 "static only" if t.static_only and fit != "still" else "")
                     if x]
            mark = f"{_FIT_MARK[fit]}  ·  " if fit else ""
            return mark + f"{t.name}  ·  {detail}" + "".join(f"  ·  {x}" for x in extra)

        # Narrow by venue first, then pick screens; the multiselect itself
        # accepts typing, so searching by mall, screen or size still works.
        c_venue, c_all = st.columns([3, 1], vertical_alignment="bottom")
        with c_venue:
            _all_label = _NET_ALL[_net]
            _venue_pick = st.selectbox(
                _NET_GROUP[_net],
                [_all_label] + [f"{lbl}  ({len(ks)})" for lbl, ks in _labelled],
                key=f"tmpl_venue_{_net}",
            )
        _venue_name = _venue_pick.split("  (")[0]
        _option_keys = ([k for lbl, ks in _labelled if lbl == _venue_name for k in ks]
                        if _venue_pick != _all_label
                        else [k for _, ks in _labelled for k in ks])
        # With an ad loaded the bulk button adds only the screens it fits —
        # adding ones it can't go on would just fill the return list.
        _fitting = [k for k in _option_keys if _fit(k) == "fits"]
        _bulk = _fitting if source else (_option_keys if _venue_pick != _all_label else [])
        with c_all:
            if _bulk:
                if st.button(f"Add {len(_bulk)} that fit" if source else f"Add all {len(_bulk)}",
                             use_container_width=True, key="add_all_venue",
                             icon=":material/done_all:"):
                    for k in _bulk:
                        if k not in st.session_state.selected_keys:
                            st.session_state.selected_keys.append(k)
                    st.rerun()

        # Selections made under a different mall filter must survive the
        # switch, so they are held aside and merged back after the widget.
        # The widget gets a fixed key and is fed through session state, not
        # `default=`: a changing default gives it a new identity each pick,
        # which rebuilds it and snaps the dropdown shut after every click.
        _held = [k for k in st.session_state.selected_keys if k not in _option_keys]
        _ms_key = f"ms_{_net}_{_venue_pick}"

        def _on_pick(held=_held, key=_ms_key) -> None:
            st.session_state.selected_keys = held + list(st.session_state[key])

        st.session_state[_ms_key] = [k for k in st.session_state.selected_keys
                                     if k in _option_keys]
        st.multiselect(
            "Screens",
            options=_option_keys,
            key=_ms_key,
            on_change=_on_pick,
            format_func=_option_label,
            placeholder=_NET_SEARCH[_net],
        )

        if source:
            _ad_shape = (f"{source['w']}×{source['h']} "
                         f"({ratio_label(source['w'], source['h'])}) "
                         f"{'image' if _is_still else 'video'}")
            st.caption(f"**{len(_fitting)} of {len(_option_keys)}** screens here can "
                       f"take this {_ad_shape}." if _fitting else
                       f"None of the screens here can take this {_ad_shape}.")

        # Picks outside the current filter (another network, or another mall
        # in this one) aren't shown in the box above; list them so they can't
        # be forgotten — they will still be exported.
        _elsewhere: dict[str, list[str]] = {}
        for k in _held:
            if k in templates:
                _where = (templates[k].network if templates[k].network != _net
                          else f"other {_NET_GROUP_PLURAL[_net]}")
                _elsewhere.setdefault(_where, []).append(templates[k].name)
        for _n, _names in _elsewhere.items():
            st.caption(f"Also selected in **{_n}**: " + ", ".join(_names[:6])
                       + (f" and {len(_names) - 6} more" if len(_names) > 6 else ""))

        # ── Optional: custom sizes & After Effects ────
        _RATIOS = {
            "16:9  (Landscape HD)":     (16, 9),
            "9:16  (Portrait HD)":      (9, 16),
            "4:3   (Classic)":          (4, 3),
            "3:4   (Portrait classic)": (3, 4),
            "21:9  (Ultrawide)":        (21, 9),
            "32:9  (Super ultrawide)":  (32, 9),
            "2:1   (Slim landscape)":   (2, 1),
            "1:2   (Slim portrait)":    (1, 2),
            "1:1   (Square)":           (1, 1),
            "Custom ratio":             None,
        }

        _x1, _x2 = st.columns(2)
        with _x1.expander("Add a custom size", icon=":material/aspect_ratio:"):
            mode = ui.segmented("Enter size by", ["By Dimensions", "By Ratio"],
                                key="custom_mode", default="By Dimensions",
                                format_func={"By Dimensions": "Pixels",
                                             "By Ratio": "Aspect ratio"}.get)

            if mode == "By Dimensions":
                cc1, cc2 = st.columns(2)
                with cc1:
                    custom_w = st.number_input("Width (px)", min_value=1, max_value=7680,
                                               value=1920, step=1, key="custom_w")
                with cc2:
                    custom_h = st.number_input("Height (px)", min_value=1, max_value=4320,
                                               value=1080, step=1, key="custom_h")
                custom_label = st.text_input("Name (optional)", placeholder="e.g. Lobby screen",
                                             key="custom_label")
                final_w, final_h = int(custom_w), int(custom_h)
                final_label = custom_label.strip() or f"{final_w}×{final_h}"
                if st.button(f"Add {final_w}×{final_h}", key="add_custom_dim",
                             icon=":material/add:", use_container_width=True):
                    entry = (final_w, final_h, final_label)
                    if entry not in st.session_state.custom_formats:
                        st.session_state.custom_formats.append(entry)
                        st.rerun()

            else:  # By Ratio
                ratio_choice = st.selectbox("Aspect ratio", list(_RATIOS.keys()),
                                            key="custom_ratio")
                ratio_val = _RATIOS[ratio_choice]
                if ratio_val is None:
                    cr1, cr2 = st.columns(2)
                    with cr1:
                        rw_in = st.number_input("Ratio W", min_value=1, value=16, key="cratio_w")
                    with cr2:
                        rh_in = st.number_input("Ratio H", min_value=1, value=9, key="cratio_h")
                    ratio_val = (int(rw_in), int(rh_in))

                rc2, rc3 = st.columns(2)
                with rc2:
                    anchor = st.selectbox("Fix the", ["Width", "Height"], key="custom_anchor")
                with rc3:
                    anchor_px = st.number_input(f"{anchor} (px)", min_value=8, max_value=7680,
                                                value=1920, step=8, key="custom_anchor_px")

                rw, rh = ratio_val
                if anchor == "Width":
                    final_w = int(anchor_px)
                    final_h = int(round(anchor_px * rh / rw / 2) * 2)
                else:
                    final_h = int(anchor_px)
                    final_w = int(round(anchor_px * rw / rh / 2) * 2)

                ratio_label_str = f"{rw}:{rh}"
                custom_label_r = st.text_input("Name (optional)",
                                               placeholder=f"e.g. {ratio_label_str} screen",
                                               key="custom_label_r")
                final_label = custom_label_r.strip() or f"{ratio_label_str} — {final_w}×{final_h}"
                if st.button(f"Add {final_w}×{final_h}", key="add_custom_ratio",
                             icon=":material/add:", use_container_width=True):
                    entry = (final_w, final_h, final_label)
                    if entry not in st.session_state.custom_formats:
                        st.session_state.custom_formats.append(entry)
                        st.rerun()

        with _x2.expander("Import from After Effects", icon=":material/movie:"):
            st.caption(
                "In After Effects run **export_comps.jsx** "
                "(File → Scripts → Run Script File…), then upload the `_comps.json` it makes."
            )
            ae_json_file = st.file_uploader(
                "Upload AE compositions JSON", type=["json"],
                key="ae_json_upload", label_visibility="collapsed",
            )
            if ae_json_file:
                try:
                    ae_data = json.loads(ae_json_file.read())
                    if ae_data.get("source") != "AfterEffects" or "compositions" not in ae_data:
                        st.error("This doesn't look like a file made by export_comps.jsx.")
                    else:
                        comps = ae_data["compositions"]
                        project_name = ae_data.get("project", "AfterEffects")
                        ae_formats = [
                            (int(c["width"]), int(c["height"]), c["name"])
                            for c in comps
                            if c.get("width") and c.get("height") and c.get("name")
                        ]
                        if not ae_formats:
                            st.warning("No usable compositions found in this file.")
                        else:
                            st.session_state["ae_template"] = Template(
                                name=project_name,
                                formats=ae_formats,
                                description=f"Imported from After Effects — {ae_data.get('exported', '')}",
                                tags=["aftereffects"],
                            )
                            st.success(f"Loaded {len(ae_formats)} composition(s) from "
                                       f"**{project_name}**")
                            st.dataframe(
                                [{"Composition": c["name"],
                                  "Size": f"{c['width']}×{c['height']}",
                                  "FPS": round(c.get("frameRate", 0), 2),
                                  "Length (s)": round(c.get("duration", 0), 2)}
                                 for c in comps],
                                hide_index=True, use_container_width=True,
                            )
                except Exception as exc:
                    st.error(f"Couldn't read this file: {exc}")

        ae_tmpl_extra: Optional[Template] = st.session_state.get("ae_template")

        # ── Custom sizes queued — visible without opening the expander ──
        for i, (cw, ch, cl) in enumerate(list(st.session_state.custom_formats)):
            _ci, _cd = st.columns([6, 1], vertical_alignment="center")
            with _ci:
                ui.badges(ui.badge("Custom", "info"), ui.badge(f"{cl} · {cw}×{ch}", "neutral"))
            with _cd:
                if st.button("Remove", key=f"del_custom_{i}", type="tertiary",
                             use_container_width=True):
                    st.session_state.custom_formats.pop(i)
                    st.rerun()

        selected_keys = st.session_state.selected_keys
        selected_templates: list[Template] = [templates[k] for k in selected_keys]
        custom_tmpl: Optional[Template] = None
        if st.session_state.custom_formats:
            custom_tmpl = Template(
                name="Custom",
                formats=list(st.session_state.custom_formats),
                description="User-defined custom screen sizes",
                tags=["custom"],
            )
        has_screens = bool(selected_keys or st.session_state.custom_formats or ae_tmpl_extra)

        # ── Selection summary ─────────────────────────
        if selected_keys:
            _sum_a, _sum_b = st.columns([5, 1], vertical_alignment="center")
            with _sum_a:
                _n_files = sum(len(templates[k].formats) for k in selected_keys)
                _per_net = {n: c for n in _NETWORKS
                            if (c := sum(templates[k].network == n for k in selected_keys))}
                # Picks can span networks; say where they are when they do.
                _split = ([ui.badge(f"{n}: {c}", "neutral") for n, c in _per_net.items()]
                          if len(_per_net) > 1 else [])
                ui.badges(ui.badge(f"{len(selected_keys)} screen(s) selected", "info"),
                          ui.badge(f"{_n_files} file(s)", "neutral"), *_split)
            with _sum_b:
                if st.button("Clear all", key="clear_all_tmpl", type="tertiary",
                             use_container_width=True):
                    st.session_state.selected_keys = []
                    st.rerun()

        with _hdr2.container():
            ui.step_header(2, "Choose screens",
                           f"{len(_net_keys)} {_net} screens across {len(_labelled)} "
                           f"{_NET_GROUP_PLURAL[_net]}. Pick one, or just start typing.",
                           done=has_screens)

    # ════════════════════════════════════
    # STEP 3 — Settings
    # ════════════════════════════════════
    with ui.card("settings"):
        ui.step_header(3, "Check the settings",
                       "The defaults suit most ads.",
                       done=source is not None and has_screens)
        _s1, _s2 = st.columns(2, gap="medium")
        with _s1:
            _d = ui.segmented("Ad length", list(_DURATIONS), key="set_duration",
                              default=10, format_func=_DURATIONS.get,
                              help="The screen slot length. Longer videos are "
                                   "trimmed to fit; images are rendered to exactly "
                                   "this length.")
            if _d == "custom":
                st.number_input("Seconds", min_value=1, max_value=300, step=1,
                                **_bind("set_custom_secs"))
            # Outdoor / ROA screens state their slot (Rank TV 30s, Nigeria
            # 10s); flag any chosen screen whose slot differs from this length.
            _slots: dict[int, list[str]] = {}
            for _t in selected_templates:
                if _t.slot_seconds and _t.slot_seconds != slot_duration:
                    _slots.setdefault(_t.slot_seconds, []).append(_t.group or _t.name)
            for _secs, _who in sorted(_slots.items()):
                _who = sorted(set(_who))
                st.info(f"{', '.join(_who[:3])}{' and others' if len(_who) > 3 else ''} "
                        f"play{'s' if len(_who) == 1 else ''} **{_secs}s** slots, "
                        f"but the ad length is {slot_duration}s.",
                        icon=":material/timer:")
                if _secs in _DURATIONS and st.button(
                        f"Use {_secs}s", key=f"use_slot_{_secs}", type="tertiary",
                        icon=":material/timer:"):
                    st.session_state.set_duration = _secs
                    st.rerun()
        with _s2:
            st.caption("**Fit to each screen**  \nThe ad is only ever resized "
                       "as a whole — never cropped, padded, stretched or squashed. "
                       "Screens with a different shape are listed in step 4 so "
                       "the ad can be returned to the client for that size.")

        with st.expander("Advanced encoding", icon=":material/tune:"):
            st.slider("Quality (CRF — lower is better)", 12, 28,
                      help="18 looks identical to the original for H.264.",
                      **_bind("set_crf"))
            _presets = ["ultrafast", "fast", "medium", "slow", "veryslow"]
            st.selectbox("Encoding speed", _presets,
                         help="Slower gives smaller files at the same quality.",
                         **_bind("set_preset"))

    # ════════════════════════════════════
    # STEP 4 — Export
    # ════════════════════════════════════
    effective_templates = list(selected_templates)
    if ae_tmpl_extra and ae_tmpl_extra not in effective_templates:
        effective_templates.append(ae_tmpl_extra)
    if custom_tmpl:
        effective_templates.append(custom_tmpl)

    # Each job gets its output file name up front. Names were previously built
    # as "<label>_<WxH>.mp4" at export time, and ten of them collide across
    # templates (e.g. "Boardwalk_600x720" from both Boardwalk and Portrait
    # Screens). Identical name + size is the identical file, so those are
    # exported once.
    #
    # Screens whose shape differs from the ad's are never exported: the ad
    # would have to be cropped, padded or distorted. They are collected in
    # returned_jobs so the creative can go back to the client for that size.
    #
    # Static-only screens (no animation) get the still itself, resized, in its
    # own format; a video can't go on them, so it is returned too.
    all_export_jobs: list[tuple[Template, FormatPlan, str]] = []
    returned_jobs:   list[tuple[Template, FormatPlan, str]] = []   # wrong shape
    static_jobs:     list[tuple[Template, FormatPlan, str]] = []   # needs a still
    _source_stem = _keep_name(Path(source["name"]).stem) if source else ""
    _src_is_still = bool(source and source["ext"] in (".jpg", ".jpeg", ".png"))
    if source:
        _seen_names: set[str] = set()
        for tmpl in effective_templates:
            for plan in plan_exports(tmpl, source["w"], source["h"]):
                # "Summer Sale_Boardwalk_600x720.mp4"
                _stem = _safe_name(plan.label or tmpl.name)
                _ext = source["ext"] if plan.static_only and _src_is_still else ".mp4"
                _fname = f"{_source_stem}_{_stem}_{plan.width}x{plan.height}{_ext}"
                if _fname in _seen_names:
                    continue
                _seen_names.add(_fname)
                if not plan.fits:
                    returned_jobs.append((tmpl, plan, _fname))
                elif plan.static_only and not _src_is_still:
                    static_jobs.append((tmpl, plan, _fname))
                else:
                    all_export_jobs.append((tmpl, plan, _fname))

    # Results are only valid for the exact source + jobs + settings that made
    # them; any change hides the stale results until the next export.
    _export_sig = hashlib.sha256(json.dumps([
        st.session_state.get("source_sig"),
        [(f, p.width, p.height) for _, p, f in all_export_jobs],
        crf, preset, slot_duration,
    ]).encode()).hexdigest()[:16]

    _ready = bool(source and all_export_jobs)
    output_files: list[Path] = []
    errors: list[str] = []
    total = 0

    with ui.card("export"):
        ui.step_header(4, "Export")
        ui.checklist([
            ("Ad uploaded", source is not None),
            ("Screens chosen", has_screens),
            (f"{_DURATIONS.get(st.session_state.set_duration, f'{slot_duration} sec')}"
             " · resized as a whole, never cropped or distorted", True),
        ])

        # Screens the ad doesn't fit: say so plainly, with what to ask for.
        if source and returned_jobs:
            _ad_ratio = ratio_label(source["w"], source["h"])
            _sizes: dict[tuple[int, int], list[str]] = {}
            for _tmpl, _plan, _ in returned_jobs:
                _sizes.setdefault((_plan.width, _plan.height), []).append(
                    _plan.label or _tmpl.name)
            st.error(
                f"**Return to client — {len(returned_jobs)} screen(s) don't match "
                f"this ad's shape ({source['w']}×{source['h']}, {_ad_ratio}).** "
                "They won't be exported: the ad would have to be cropped, "
                "stretched or squashed. Ask for a version made at these sizes:\n\n"
                + "\n".join(f"- **{w}×{h}** ({ratio_label(w, h)}) — {', '.join(names)}"
                            for (w, h), names in sorted(_sizes.items())),
                icon=":material/assignment_return:",
            )

        if source and static_jobs:
            st.error(
                f"**Return to client — {len(static_jobs)} screen(s) take static "
                "artwork only (JPEG or PNG, no animation).** This ad is a video, so "
                "they won't be exported. Ask for a still at these sizes:\n\n"
                + "\n".join(f"- **{_p.width}×{_p.height}** — {_p.label or _t.name}"
                            for _t, _p, _ in static_jobs),
                icon=":material/assignment_return:",
            )

        # A ready-to-send note for the client, with a copy button.
        if source and (returned_jobs or static_jobs):
            _lines = [f"Hi,\n\nThank you for the artwork \"{source['name']}\" "
                      f"({source['w']}x{source['h']}). It can't be used as supplied on "
                      "the screens below — their size or format is different, and we "
                      "never crop, stretch or squash artwork. Please supply artwork "
                      "made at these sizes:\n"]
            _lines += [f"- {_p.width}x{_p.height} px — {_p.label or _t.name}"
                       for _t, _p, _ in returned_jobs]
            _lines += [f"- {_p.width}x{_p.height} px, static JPEG or PNG only (no "
                       f"animation) — {_p.label or _t.name}" for _t, _p, _ in static_jobs]
            _lines += ["\nThank you."]
            with st.expander("Message for the client", icon=":material/mail:"):
                st.caption("Copy with the button at the top-right of the box.")
                st.code("\n".join(_lines), language=None, wrap_lines=True)

        with ui.cta("export"):
            _export_clicked = st.button(
                f"Export {len(all_export_jobs)} file(s)" if _ready else "Export",
                type="primary", use_container_width=True, disabled=not _ready,
                icon=":material/rocket_launch:", key="export_btn",
            )
        if not _ready:
            _missing = [t for t, ok in (("upload your ad", source is not None),
                                        ("choose at least one screen", has_screens))
                        if not ok]
            st.caption(("To export, " + " and ".join(_missing) + ".") if _missing
                       else "None of the chosen screens can take this ad, "
                            "so there is nothing to export." if returned_jobs or static_jobs
                       else "Nothing to export yet.")

        # What each screen will actually show, before anything is encoded.
        if _ready and source["thumb"].exists():
            _n = len(all_export_jobs)
            with st.expander(f"Preview on {_n} screen(s)", icon=":material/visibility:",
                             expanded=_n <= 8):
                st.caption("A still from your ad on each screen — the whole frame, "
                           "resized only.")
                _thumb_s, _thumb_m = str(source["thumb"]), source["thumb"].stat().st_mtime
                _cols = st.columns(4)
                for _i, (_tmpl, _plan, _fname) in enumerate(all_export_jobs):
                    _jpg = screen_preview(_thumb_s, _thumb_m, _plan.width, _plan.height)
                    with _cols[_i % 4]:
                        if _jpg:
                            st.image(_jpg, use_container_width=True)
                        _title = _plan.label or _tmpl.name
                        _where = f"{_tmpl.name} · " if _tmpl.name != _title else ""
                        st.markdown(f"**{_title}**  \n<small>{_where}"
                                    f"{_plan.width}×{_plan.height}</small>",
                                    unsafe_allow_html=True)

        # st.button() is only True on the rerun right after its click, and a
        # download click also reruns. Results therefore live in session_state
        # so the download widgets survive those reruns.
        if _export_clicked:
            for _dir in (OUTPUT_DIR, PREVIEW_DIR):
                for _old in _dir.iterdir():
                    if _dir is PREVIEW_DIR and _old.name == "thumb.jpg":
                        continue
                    try:
                        _old.unlink()
                    except Exception:
                        pass

            total = len(all_export_jobs)
            progress_bar = st.progress(0.0, text="Starting…")
            for i, (tmpl, plan, fname) in enumerate(all_export_jobs):
                out = OUTPUT_DIR / fname
                progress_bar.progress(
                    i / total,
                    text=f"Exporting {tmpl.name} — {plan.width}×{plan.height}  ({i + 1} of {total})",
                )
                try:
                    if out.suffix != ".mp4":
                        # Static-only screen: the original still, resized.
                        export_still(INPUT_DIR / source["name"], out,
                                     plan.width, plan.height)
                        output_files.append(out)
                        log.info("Exported %s", out.name)
                        continue
                    export_format(
                        src=source["path"],
                        dst=out,
                        width=plan.width,
                        height=plan.height,
                        crf=crf,
                        preset=preset,
                        max_duration=slot_duration,
                    )
                    output_files.append(out)
                    log.info("Exported %s", out.name)
                except RuntimeError as exc:
                    err_msg = f"{tmpl.name} {plan.width}×{plan.height}: {exc}"
                    errors.append(err_msg)
                    log.error(err_msg)
            progress_bar.empty()

            st.session_state.export_results = {
                "files":  [str(p) for p in output_files],
                "errors": errors,
                "total":  total,
                "zip":    None,
                "sig":    _export_sig,
            }
        else:
            _prev = st.session_state.get("export_results")
            if _prev and _prev.get("sig") == _export_sig:
                output_files = [Path(p) for p in _prev["files"] if Path(p).exists()]
                errors       = list(_prev["errors"])
                total        = _prev["total"]

    # ── Results ────────────────────────────────────
    if output_files or errors:
        with ui.card("results"):
            if output_files:
                _total_mb = sum(p.stat().st_size for p in output_files) / 1_000_000
                ui.done_banner(f"{len(output_files)} of {total} file(s) ready",
                               f"{_total_mb:.1f} MB in total")

                with ui.cta("download"):
                    if len(output_files) > 1:
                        # Build the ZIP once per export. zip_outputs() timestamps
                        # its name, so rebuilding on every rerun moved the target
                        # out from under the download token.
                        _res = st.session_state.get("export_results") or {}
                        _cached_zip = _res.get("zip")
                        if _cached_zip and Path(_cached_zip).exists():
                            zip_path = Path(_cached_zip)
                        else:
                            zip_path = zip_outputs(output_files, OUTPUT_DIR, name=_source_stem)
                            _res["zip"] = str(zip_path)
                            st.session_state.export_results = _res
                        st.download_button(
                            label=f"Download all {len(output_files)} as ZIP",
                            data=zip_path.read_bytes(),
                            file_name=zip_path.name,
                            mime="application/zip",
                            type="primary", icon=":material/download:",
                            use_container_width=True, key="dl_zip",
                        )
                    else:
                        _only = output_files[0]
                        st.download_button(
                            label=f"Download {_only.name}",
                            data=_only.read_bytes(), file_name=_only.name,
                            mime=_mime(_only), type="primary",
                            icon=":material/download:",
                            use_container_width=True, key="dl_0",
                        )

                # Every file as a preview tile with its own download
                if len(output_files) > 1:
                    with st.expander("Preview & download single files",
                                     expanded=len(output_files) <= 6):
                        _tiles = st.columns(3)
                        for idx, out_file in enumerate(output_files):
                            if out_file.suffix != ".mp4":
                                thumb = out_file
                            else:
                                thumb = PREVIEW_DIR / f"thumb_{out_file.stem}.jpg"
                                if not thumb.exists():
                                    generate_thumbnail(out_file, thumb)
                            _rest = out_file.stem[len(_source_stem) + 1:] or out_file.stem
                            _screen, _, _size = _rest.rpartition("_")
                            _size = _size.replace("x", "×")
                            _mb = out_file.stat().st_size / 1_000_000
                            with _tiles[idx % 3]:
                                if thumb.exists():
                                    st.image(str(thumb), use_container_width=True)
                                st.markdown(f"**{_screen.replace('_', ' ') or _size}**  \n"
                                            f"<small>{_size} · {_mb:.1f} MB</small>",
                                            unsafe_allow_html=True)
                                st.download_button(
                                    label="Download",
                                    data=out_file.read_bytes(),
                                    file_name=out_file.name,
                                    mime=_mime(out_file),
                                    key=f"dl_{idx}",
                                    icon=":material/download:",
                                    use_container_width=True,
                                )

            if errors:
                with st.expander(f"{len(errors)} file(s) failed — see why",
                                 icon=":material/error:"):
                    for e in errors:
                        st.error(e)

            st.caption("What next?")
            _na, _nb, _nc = st.columns(3)
            with _na:
                if st.button("Convert another ad", icon=":material/upload:",
                             use_container_width=True, key="next_convert_another"):
                    for _k in ["export_results", "source_sig", "source_path",
                               "source_name", "importance_boxes"]:
                        st.session_state.pop(_k, None)
                    st.session_state.upload_key += 1
                    st.rerun()
            with _nb:
                if st.button("Compress these", icon=":material/compress:",
                             use_container_width=True, key="next_compress_these",
                             disabled=not output_files):
                    st.session_state.compress_queued_files = [str(p) for p in output_files]
                    _go("compress")
            with _nc:
                if st.button("Start over", icon=":material/restart_alt:",
                             use_container_width=True, key="next_start_fresh"):
                    _start_over()


# ──────────────────────────────────────────────
# FOOTER — diagnostics, out of the way
# ──────────────────────────────────────────────
st.write("")
with st.expander("Help & diagnostics", icon=":material/help:"):
    st.markdown(
        "**Convert** — upload one ad, pick the mall, outdoor or Rest of Africa screens, "
        "and export a correctly "
        "sized file for each.  \n"
        "**Compress** — shrink finished files without changing their size on screen."
    )
    if ffmpeg_available():
        st.caption(f"FFmpeg ready — `{_FFMPEG_BIN}`")
    else:
        st.error(f"FFmpeg not found (tried `{_FFMPEG_BIN}`). Exports will fail.")
    if st.button("Show recent log", key="show_log"):
        try:
            st.text_area("Recent log output", _log_path.read_text()[-3000:],
                         height=200, label_visibility="collapsed")
        except FileNotFoundError:
            st.caption("No log file yet.")
ui.footer("Primedia Out of Home · Video Converter")

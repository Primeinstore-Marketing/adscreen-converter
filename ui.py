"""
Design system for AdScreen Converter.

Single source of truth for colour, type, spacing, radius and the small set of
reusable UI helpers the app renders with. Nothing in here knows about ffmpeg or
templates — it is presentation only.

Look: light, card-based, one brand accent (Primedia blue). Each task is a
numbered card that turns green when it is done, so the user always knows what
is left before they can export. Streamlit's own theme (.streamlit/config.toml)
carries the same colours, so native widgets match without CSS overrides.

Why `st.container(key=...)`: Streamlit renders `st.markdown('<div class="x">')`
as a *sibling* of the widget that follows it, not a parent, so the wrapper never
wraps. A keyed container emits a real `.st-key-<key>` wrapper class, so card
styles can be scoped properly.
"""

import base64
from pathlib import Path
from typing import Callable, Optional

import streamlit as st

# ──────────────────────────────────────────────────────────────────────────────
# TOKENS  — keep in step with .streamlit/config.toml [theme]
# ──────────────────────────────────────────────────────────────────────────────

COLOR = {
    # Surfaces
    "bg":            "#F4F6FB",
    "surface":       "#FFFFFF",
    "surface_2":     "#F7F9FC",
    "surface_3":     "#EEF2F8",
    # Lines
    "border":        "#E2E8F0",
    "border_strong": "#CBD5E1",
    # Text
    "text":          "#0C1F4A",   # brand navy — 15.4:1 on white
    "text_secondary":"#3B4A66",   # 9.1:1
    "text_muted":    "#5B6B85",   # 5.4:1 (AA)
    # Brand / interactive
    "primary":       "#2A45D8",   # white on this = 6.6:1
    "primary_hover": "#1F36B5",
    "primary_soft":  "#EBEFFF",
    "primary_fg":    "#FFFFFF",
    # Semantic (text-safe on white and on their soft backgrounds)
    "success":       "#15803D",
    "success_soft":  "#E7F6EC",
    "warning":       "#A15C07",
    "warning_soft":  "#FDF3E1",
    "error":         "#B42318",
    "error_soft":    "#FDECEA",
}

SPACE  = {"1": "4px", "2": "8px", "3": "12px", "4": "16px",
          "5": "24px", "6": "32px", "7": "48px", "8": "64px"}

RADIUS = {"control": "10px", "card": "16px", "pill": "999px"}

SHADOW = {
    "card":  "0 1px 2px rgba(12,31,74,.04), 0 4px 16px rgba(12,31,74,.05)",
    "focus": "0 0 0 3px rgba(42,69,216,.25)",
}

FONT_STACK = ('"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", '
              'Roboto, Helvetica, Arial, sans-serif')


def _css_vars() -> str:
    parts = [f"--c-{k.replace('_','-')}: {v};" for k, v in COLOR.items()]
    parts += [f"--s-{k}: {v};" for k, v in SPACE.items()]
    parts += [f"--r-{k}: {v};" for k, v in RADIUS.items()]
    parts += [f"--sh-{k}: {v};" for k, v in SHADOW.items()]
    return "\n    ".join(parts)


# ──────────────────────────────────────────────────────────────────────────────
# THEME
# ──────────────────────────────────────────────────────────────────────────────

def inject_theme() -> None:
    """Emit the single stylesheet for the app. Call once, early."""
    # The <style> tag MUST be the first thing in this string. A markdown HTML
    # block opened by anything else (e.g. <link>) ends at the first blank line,
    # after which the rest of the stylesheet is parsed as markdown and rendered
    # as visible text. The font is therefore pulled in with @import.
    st.markdown(f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
:root {{
    {_css_vars()}
}}

/* ── Base ──────────────────────────────────────────────────────────────── */
html, body, [data-testid="stAppViewContainer"], [class*="st-emotion"] {{
    font-family: {FONT_STACK};
}}
/* Streamlit draws icons as Material Symbols ligatures — the span's text is
   literally "keyboard_arrow_right". The font rule above reaches those spans,
   so restore the icon font or the raw name prints over the label. */
[data-testid="stIconMaterial"],
[data-testid="stExpanderIcon"],
span[class*="material-symbols"],
span[translate="no"] {{
    font-family: "Material Symbols Rounded" !important;
    font-feature-settings: "liga" !important;
    font-weight: normal !important;
    letter-spacing: normal !important;
    text-transform: none !important;
    white-space: nowrap !important;
    direction: ltr !important;
}}
[data-testid="stAppViewContainer"] {{ background: var(--c-bg); }}
[data-testid="stHeader"] {{ background: transparent; height: 0; }}
[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"] {{ display: none; }}
[data-testid="stMainBlockContainer"] {{
    max-width: 920px;
    padding-top: var(--s-6);
    padding-bottom: var(--s-8);
}}
[data-testid="stToolbar"] {{ right: var(--s-3); }}

h1, h2, h3, h4 {{ color: var(--c-text); letter-spacing: -0.015em; }}
small, .ds-caption {{ color: var(--c-text-muted); font-size: .84rem; }}

/* ── Header ────────────────────────────────────────────────────────────── */
.ds-brand {{ display: flex; align-items: center; gap: var(--s-4); }}
.st-key-app_header {{ flex-wrap: wrap; row-gap: var(--s-3); }}
.st-key-app_header > div {{ width: auto !important; flex: 0 0 auto; }}
/* Streamlit gives each markdown container margin-bottom:-1rem. In the header
   row that knocked the logo off-centre, and once the row wraps on a phone it
   pulled the tabs up over the logo. */
.st-key-app_header [data-testid="stMarkdownContainer"] {{ margin-bottom: 0 !important; }}
.ds-brand img {{ height: 40px; width: auto; display: block; }}
.ds-brand-divider {{ width: 1px; height: 32px; background: var(--c-border-strong); }}
.ds-brand-title {{ color: var(--c-text); font-weight: 700; font-size: 1.15rem; letter-spacing: -.01em; line-height: 1.2; }}
.ds-brand-sub   {{ color: var(--c-text-muted); font-size: .82rem; line-height: 1.3; }}

/* ── Cards — one per task ─────────────────────────────────────────────── */
[class*="st-key-card_"] {{
    background: var(--c-surface);
    border: 1px solid var(--c-border);
    border-radius: var(--r-card);
    box-shadow: var(--sh-card);
    padding: var(--s-5) var(--s-5) var(--s-5);
    gap: var(--s-3);
}}

/* ── Step header ───────────────────────────────────────────────────────── */
.ds-step {{ display: flex; align-items: flex-start; gap: var(--s-3); margin-bottom: var(--s-2); }}
.ds-step-num {{
    width: 30px; height: 30px; border-radius: 50%; flex: 0 0 30px;
    display: inline-flex; align-items: center; justify-content: center;
    font-size: .85rem; font-weight: 700;
    background: var(--c-primary-soft); color: var(--c-primary);
}}
.ds-step-num[data-done="1"] {{ background: var(--c-success); color: #fff; }}
.ds-step-title {{ font-size: 1.08rem; font-weight: 650; color: var(--c-text); line-height: 30px; }}
.ds-step-sub   {{ font-size: .88rem; color: var(--c-text-muted); margin-top: -2px; }}

/* ── Buttons ───────────────────────────────────────────────────────────── */
[data-testid="stBaseButton-primary"],
[data-testid="stBaseButton-secondary"],
[data-testid="stDownloadButton"] button {{
    border-radius: var(--r-control);
    font-weight: 600;
    min-height: 42px;
    transition: background .12s ease, border-color .12s ease, box-shadow .12s ease;
}}
[data-testid="stBaseButton-primary"]:hover {{ background: var(--c-primary-hover); border-color: var(--c-primary-hover); }}
[data-testid="stBaseButton-primary"]:disabled {{
    background: var(--c-surface-3); border-color: var(--c-surface-3); color: var(--c-text-muted);
}}
/* The one big call to action per screen */
[class*="st-key-cta_"] button {{ min-height: 52px; font-size: 1rem; }}
button:focus-visible, input:focus-visible, textarea:focus-visible {{
    outline: none; box-shadow: var(--sh-focus) !important;
}}

/* ── Segmented controls read as tabs/pills ─────────────────────────────── */
[data-testid="stButtonGroup"] button {{ min-height: 40px; font-weight: 600; }}

/* ── File uploader — a big obvious drop zone ──────────────────────────── */
[data-testid="stFileUploaderDropzone"] {{
    background: var(--c-surface-2);
    border: 2px dashed var(--c-border-strong);
    border-radius: var(--r-card);
    padding: var(--s-6) var(--s-5);
    transition: border-color .12s ease, background .12s ease;
}}
[data-testid="stFileUploaderDropzone"]:hover {{
    border-color: var(--c-primary); background: var(--c-primary-soft);
}}

/* ── Multiselect chips ─────────────────────────────────────────────────── */
[data-testid="stMultiSelect"] span[data-baseweb="tag"] {{
    background: var(--c-primary-soft); color: var(--c-primary); font-weight: 500;
}}
[data-testid="stMultiSelect"] span[data-baseweb="tag"],
[data-testid="stMultiSelect"] span[data-baseweb="tag"] span {{ max-width: none !important; }}
[data-testid="stMultiSelect"] span[data-baseweb="tag"] span {{ color: var(--c-primary); }}

/* ── Expanders — optional extras, quiet until opened ──────────────────── */
[data-testid="stExpander"] details {{
    border: 1px solid var(--c-border); border-radius: var(--r-control);
    background: var(--c-surface);
}}
[data-testid="stExpander"] summary {{ font-weight: 500; color: var(--c-text-secondary); }}
[data-testid="stExpander"] summary:hover {{ color: var(--c-primary); }}

/* ── Alerts ────────────────────────────────────────────────────────────── */
[data-testid="stAlert"] > div {{ border-radius: var(--r-control); }}

/* ── Preview image ─────────────────────────────────────────────────────── */
[data-testid="stImage"] img {{ border-radius: var(--r-control); border: 1px solid var(--c-border); }}

/* ── Badges & facts ────────────────────────────────────────────────────── */
.ds-badges {{ display: flex; flex-wrap: wrap; gap: var(--s-2); align-items: center; }}
.ds-badge {{
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: var(--r-pill);
    font-size: .78rem; font-weight: 600; line-height: 1.4;
}}
.ds-badge[data-kind="neutral"] {{ background: var(--c-surface-3); color: var(--c-text-secondary); }}
.ds-badge[data-kind="info"]    {{ background: var(--c-primary-soft); color: var(--c-primary); }}
.ds-badge[data-kind="success"] {{ background: var(--c-success-soft); color: var(--c-success); }}
.ds-badge[data-kind="warning"] {{ background: var(--c-warning-soft); color: var(--c-warning); }}
.ds-badge[data-kind="error"]   {{ background: var(--c-error-soft); color: var(--c-error); }}

.ds-facts {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--s-3); }}
.ds-fact {{ background: var(--c-surface-2); border: 1px solid var(--c-border); border-radius: var(--r-control); padding: var(--s-3) var(--s-4); }}
.ds-fact-lbl {{ color: var(--c-text-muted); font-size: .74rem; font-weight: 600; text-transform: uppercase; letter-spacing: .06em; }}
.ds-fact-val {{ color: var(--c-text); font-size: 1rem; font-weight: 650; margin-top: 2px; overflow-wrap: anywhere; }}

/* ── Checklist above the export button ───────────────────────────────── */
.ds-check {{ display: flex; flex-wrap: wrap; gap: var(--s-2) var(--s-5); margin-bottom: var(--s-2); }}
.ds-check-item {{ display: flex; align-items: center; gap: var(--s-2); font-size: .9rem; color: var(--c-text-muted); }}
.ds-check-item::before {{
    content: ""; width: 18px; height: 18px; border-radius: 50%;
    border: 2px solid var(--c-border-strong); box-sizing: border-box;
}}
.ds-check-item[data-done="1"] {{ color: var(--c-text); font-weight: 500; }}
.ds-check-item[data-done="1"]::before {{
    border-color: var(--c-success); background: var(--c-success)
        url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Cpath d='M4 8.5l2.5 2.5L12 5.5' stroke='white' stroke-width='2' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E")
        center/14px no-repeat;
}}

/* ── Results — success banner ─────────────────────────────────────────── */
.ds-done {{
    display: flex; align-items: center; gap: var(--s-3);
    background: var(--c-success-soft); border-radius: var(--r-control);
    padding: var(--s-3) var(--s-4); color: var(--c-success); font-weight: 600;
    margin-bottom: var(--s-2);
}}
.ds-done span {{ color: var(--c-success); }}
.ds-done-sub {{ color: var(--c-text-secondary) !important; font-weight: 400; }}

.ds-empty {{
    border: 1px dashed var(--c-border-strong); border-radius: var(--r-control);
    padding: var(--s-4); text-align: center; color: var(--c-text-muted); font-size: .9rem;
}}

/* ── Footer ────────────────────────────────────────────────────────────── */
.ds-footer {{ color: var(--c-text-muted); font-size: .8rem; text-align: center; margin-top: var(--s-5); }}

/* ── Responsive ────────────────────────────────────────────────────────── */
@media (max-width: 768px) {{
    [data-testid="stMainBlockContainer"] {{ padding: var(--s-4) var(--s-3) var(--s-7); }}
    [class*="st-key-card_"] {{ padding: var(--s-4); }}
    .ds-brand img {{ height: 32px; }}
    .ds-brand-divider, .ds-brand-sub {{ display: none; }}
    /* Stack columns top-to-bottom rather than squeezing them side by side */
    [data-testid="stHorizontalBlock"]:not(.st-key-app_header) {{ flex-direction: column; align-items: stretch !important; gap: var(--s-3); }}
    /* A column's flex-basis is a width; once stacked it would size the height */
    [data-testid="stHorizontalBlock"]:not(.st-key-app_header) > div {{ flex: 0 0 auto !important; width: 100% !important; min-width: 100% !important; height: auto !important; }}
    button {{ min-height: 44px; }}
}}

@media (prefers-reduced-motion: reduce) {{
    * {{ transition: none !important; animation: none !important; }}
}}
</style>
""", unsafe_allow_html=True)


# ──────────────────────────────────────────────────────────────────────────────
# COMPONENTS
# ──────────────────────────────────────────────────────────────────────────────

def app_header(logo: Path, title: str, subtitle: str) -> None:
    img = ""
    if logo.exists():
        b64 = base64.b64encode(logo.read_bytes()).decode()
        img = (f'<img src="data:image/png;base64,{b64}" alt="Primedia Out of Home" />'
               '<span class="ds-brand-divider"></span>')
    st.markdown(
        f'<div class="ds-brand">{img}<div>'
        f'<div class="ds-brand-title">{title}</div>'
        f'<div class="ds-brand-sub">{subtitle}</div>'
        f'</div></div>',
        unsafe_allow_html=True,
    )


def card(key: str):
    """A white task card. Use as a context manager."""
    return st.container(key=f"card_{key}")


def cta(key: str):
    """Wrapper that makes the button inside it the large primary action."""
    return st.container(key=f"cta_{key}")


def step_header(num: int, title: str, subtitle: str = "", done: bool = False) -> None:
    sub = f'<div class="ds-step-sub">{subtitle}</div>' if subtitle else ""
    st.markdown(
        f'<div class="ds-step">'
        f'<span class="ds-step-num" data-done="{1 if done else 0}">'
        f'{"✓" if done else num}</span>'
        f'<div><div class="ds-step-title">{title}</div>{sub}</div>'
        f'</div>',
        unsafe_allow_html=True,
    )


def segmented(label: str, options: list, key: str, default,
              format_func: Optional[Callable] = None, help: Optional[str] = None,
              label_visibility: str = "visible"):
    """Single-choice segmented control that can't be left empty.

    st.segmented_control lets a second click deselect the active option and
    return None; for a required setting that just leaves the user confused, so
    a deselect snaps straight back to the previous choice.

    The value lives in st.session_state[key], which is safe to set from code at
    any time (e.g. a "go to Compress" button). The widget itself uses a shadow
    key, because Streamlit drops a widget's own key on runs where it isn't drawn.
    """
    st.session_state.setdefault(key, default)
    wkey = f"_w_{key}"
    st.session_state[wkey] = st.session_state[key]

    def _sync():
        if st.session_state.get(wkey) is None:
            st.session_state[wkey] = st.session_state[key]
        else:
            st.session_state[key] = st.session_state[wkey]

    kwargs = {"format_func": format_func} if format_func else {}
    st.segmented_control(
        label, options, key=wkey, selection_mode="single", on_change=_sync,
        help=help, label_visibility=label_visibility, **kwargs,
    )
    return st.session_state[key]


def badge(text: str, kind: str = "neutral") -> str:
    """Returns markup — embed inside another markdown call."""
    return f'<span class="ds-badge" data-kind="{kind}">{text}</span>'


def badges(*items: str) -> None:
    st.markdown(f'<div class="ds-badges">{"".join(items)}</div>', unsafe_allow_html=True)


def facts(pairs: list[tuple[str, str]]) -> None:
    """A compact grid of label / value tiles."""
    cells = "".join(
        f'<div class="ds-fact"><div class="ds-fact-lbl">{k}</div>'
        f'<div class="ds-fact-val">{v}</div></div>'
        for k, v in pairs
    )
    st.markdown(f'<div class="ds-facts">{cells}</div>', unsafe_allow_html=True)


def checklist(items: list[tuple[str, bool]]) -> None:
    cells = "".join(
        f'<span class="ds-check-item" data-done="{1 if done else 0}">{text}</span>'
        for text, done in items
    )
    st.markdown(f'<div class="ds-check">{cells}</div>', unsafe_allow_html=True)


def done_banner(title: str, subtitle: str = "") -> None:
    sub = f' <span class="ds-done-sub">· {subtitle}</span>' if subtitle else ""
    st.markdown(f'<div class="ds-done"><span>✓ {title}</span>{sub}</div>',
                unsafe_allow_html=True)


def empty_state(text: str) -> None:
    st.markdown(f'<div class="ds-empty">{text}</div>', unsafe_allow_html=True)


def footer(text: str) -> None:
    st.markdown(f'<div class="ds-footer">{text}</div>', unsafe_allow_html=True)

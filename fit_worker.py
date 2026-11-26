#!/usr/bin/env python3
r"""
fit_worker.py — Local CPU-lightweight font metrics & text-wrapping optimizer
for the Aegisub Box Fitter Automation 4 macro (box_fitter.lua).

Reads subtitle text, font metadata, rectangular \clip(x1,y1,x2,y2) bounds,
padding, line-break strategy, and max font size limit; finds the largest integer
font size in [min_fs, max_fs] and optimal \N line breaks so the rendered text
block fits within (W_max, H_max), and prints a JSON payload to stdout.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import ImageFont

STRATEGY_BALANCED = "Balanced Lines (Equal Widths)"
STRATEGY_MAX_FILL = "Max Fill (Maximize Font Size)"
STRATEGY_NO_BREAKS = "No New Breaks (Only Resize Font)"

STRATEGY_ALIASES = {
    "balanced": STRATEGY_BALANCED,
    "balanced lines": STRATEGY_BALANCED,
    "balanced lines (equal widths)": STRATEGY_BALANCED,
    "max_fill": STRATEGY_MAX_FILL,
    "max fill": STRATEGY_MAX_FILL,
    "max fill (maximize font size)": STRATEGY_MAX_FILL,
    "no_breaks": STRATEGY_NO_BREAKS,
    "no new breaks": STRATEGY_NO_BREAKS,
    "no new breaks (only resize font)": STRATEGY_NO_BREAKS,
}

FONT_EXTENSIONS = (".ttf", ".otf", ".ttc")

COMMON_FONT_FALLBACKS = (
    "arial.ttf",
    "segoeui.ttf",
    "tahoma.ttf",
    "DejaVuSans.ttf",
    "LiberationSans-Regular.ttf",
    "NotoSans-Regular.ttf",
)

# Regex matching ASS override blocks {...}
_TAG_BLOCK_RE = re.compile(r"\{([^}]*)\}")
# Regex matching \fs<num> or \q<num> inside an override block
_STRIP_FS_Q_RE = re.compile(r"\\(?:fs\d*(?:\.\d+)?|q\d+)")


@dataclass(frozen=True)
class WordToken:
    """A single non-whitespace word token with attached non-printing ASS tags."""

    raw_text: str
    visible_text: str


def _str_to_bool(val: object) -> bool:
    """Parse flexible CLI / JSON boolean representations."""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    v = str(val).strip().lower()
    if v in ("1", "true", "yes", "y", "on"):
        return True
    if v in ("0", "false", "no", "n", "off", ""):
        return False
    raise argparse.ArgumentTypeError(f"Invalid boolean value: {val!r}")


def normalize_strategy(raw: str) -> str:
    """Normalize strategy label or shorthand into a canonical strategy name."""
    key = (raw or "").strip().lower()
    if key in STRATEGY_ALIASES:
        return STRATEGY_ALIASES[key]
    return STRATEGY_BALANCED


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Optimize ASS subtitle wrapping and font size to fit a clip rectangle."
    )
    parser.add_argument(
        "--payload-file",
        default=None,
        help="Optional path to a UTF-8 JSON payload file containing all parameters.",
    )
    parser.add_argument("--text", default="", help="Subtitle text (with or without ASS tags).")
    parser.add_argument("--font-name", default="Arial", help="Active font family name.")
    parser.add_argument("--bold", type=_str_to_bool, default=False, help="Bold state (0/1).")
    parser.add_argument("--italic", type=_str_to_bool, default=False, help="Italic state (0/1).")
    parser.add_argument("--playresx", type=float, default=1920.0, help="Script PlayResX.")
    parser.add_argument("--playresy", type=float, default=1080.0, help="Script PlayResY.")
    parser.add_argument("--x1", type=float, default=0.0, help="Clip X1.")
    parser.add_argument("--y1", type=float, default=0.0, help="Clip Y1.")
    parser.add_argument("--x2", type=float, default=0.0, help="Clip X2.")
    parser.add_argument("--y2", type=float, default=0.0, help="Clip Y2.")
    parser.add_argument("--padding", type=int, default=4, help="Padding in pixels (0..30).")
    parser.add_argument(
        "--strategy",
        default=STRATEGY_BALANCED,
        help="Line-break strategy.",
    )
    parser.add_argument("--max-fs", type=int, default=70, help="Maximum font size limit.")
    parser.add_argument("--min-fs", type=int, default=10, help="Minimum font size limit.")
    return parser.parse_args(argv)


def load_effective_params(args: argparse.Namespace) -> Dict[str, object]:
    """Merge CLI arguments with optional --payload-file JSON."""
    params: Dict[str, object] = {
        "text": args.text,
        "font_name": args.font_name,
        "bold": bool(args.bold),
        "italic": bool(args.italic),
        "playresx": float(args.playresx),
        "playresy": float(args.playresy),
        "x1": float(args.x1),
        "y1": float(args.y1),
        "x2": float(args.x2),
        "y2": float(args.y2),
        "padding": int(args.padding),
        "strategy": args.strategy,
        "max_fs": int(args.max_fs),
        "min_fs": int(args.min_fs),
    }

    if args.payload_file:
        with open(args.payload_file, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        if not isinstance(payload, dict):
            raise ValueError("Payload file must contain a JSON object.")
        for key in (
            "text",
            "font_name",
            "bold",
            "italic",
            "playresx",
            "playresy",
            "x1",
            "y1",
            "x2",
            "y2",
            "padding",
            "strategy",
            "max_fs",
            "min_fs",
        ):
            if key in payload and payload[key] is not None:
                params[key] = payload[key]

    params["bold"] = _str_to_bool(params["bold"])
    params["italic"] = _str_to_bool(params["italic"])
    params["padding"] = max(0, min(30, int(round(float(params["padding"])))))
    params["min_fs"] = max(4, int(round(float(params["min_fs"]))))
    params["max_fs"] = max(params["min_fs"], int(round(float(params["max_fs"]))))
    params["strategy"] = normalize_strategy(str(params["strategy"]))
    params["font_name"] = str(params["font_name"] or "Arial").strip() or "Arial"
    params["text"] = str(params["text"] or "")
    return params


# ---------------------------------------------------------------------------
# System Font Discovery & PIL.ImageFont Loading
# ---------------------------------------------------------------------------
def _clean_registry_font_title(title: str) -> str:
    """Strip '(TrueType)', '(OpenType)', '& ...' suffixes from registry font titles."""
    cleaned = re.sub(r"\s*\((?:TrueType|OpenType|All res)\)\s*$", "", title, flags=re.IGNORECASE)
    return cleaned.strip()


def _extract_style_flags(label: str) -> Tuple[str, bool, bool]:
    """Extract normalized base family name and bold/italic flags from a font title."""
    s = label.strip()
    lower = s.lower()
    is_bold = bool(re.search(r"\b(?:bold|semibold|demibold|extrabold|heavy|black)\b", lower))
    is_italic = bool(re.search(r"\b(?:italic|oblique)\b", lower))

    base = re.sub(
        r"\b(?:bold|semibold|demibold|extrabold|heavy|black|italic|oblique|regular|normal|roman)\b",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    base = re.sub(r"[-_]+", " ", base)
    base = re.sub(r"\s+", " ", base).strip()
    return base.lower(), is_bold, is_italic


def _collect_windows_registry_fonts() -> List[Tuple[str, str]]:
    """Return list of (registry_title, full_file_path) from Windows Registry."""
    if sys.platform != "win32":
        return []

    try:
        import winreg
    except ImportError:
        return []

    windir = os.environ.get("WINDIR", r"C:\Windows")
    sys_fonts_dir = os.path.join(windir, "Fonts")
    user_fonts_dir = os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        "Microsoft",
        "Windows",
        "Fonts",
    )

    entries: List[Tuple[str, str]] = []
    reg_locations = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
    ]

    for hive, subkey in reg_locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                count = winreg.QueryInfoKey(key)[1]
                for idx in range(count):
                    name, value, _ = winreg.EnumValue(key, idx)
                    if not isinstance(value, str):
                        continue
                    ext = os.path.splitext(value)[1].lower()
                    if ext not in FONT_EXTENSIONS:
                        continue
                    if os.path.isabs(value) and os.path.isfile(value):
                        entries.append((name, value))
                    else:
                        for base_dir in (user_fonts_dir, sys_fonts_dir):
                            if base_dir:
                                candidate = os.path.join(base_dir, value)
                                if os.path.isfile(candidate):
                                    entries.append((name, candidate))
                                    break
        except OSError:
            continue

    return entries


def _font_search_dirs() -> List[str]:
    """Return standard font directories for the current platform."""
    dirs: List[str] = []
    if sys.platform == "win32":
        windir = os.environ.get("WINDIR", r"C:\Windows")
        dirs.append(os.path.join(windir, "Fonts"))
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            dirs.append(os.path.join(local_app, "Microsoft", "Windows", "Fonts"))
    elif sys.platform == "darwin":
        dirs.extend(
            [
                "/Library/Fonts",
                "/System/Library/Fonts",
                os.path.expanduser("~/Library/Fonts"),
            ]
        )
    else:
        dirs.extend(
            [
                "/usr/share/fonts",
                "/usr/local/share/fonts",
                os.path.expanduser("~/.local/share/fonts"),
                os.path.expanduser("~/.fonts"),
            ]
        )
    return [d for d in dirs if d and os.path.isdir(d)]


def _score_font_candidate(
    target_family_lower: str,
    target_bold: bool,
    target_italic: bool,
    cand_family_lower: str,
    cand_bold: bool,
    cand_italic: bool,
) -> Optional[int]:
    """Score how closely a font candidate matches requested (family, bold, italic)."""
    if not cand_family_lower:
        return None

    if cand_family_lower == target_family_lower:
        score = 1000
    elif cand_family_lower.replace(" ", "") == target_family_lower.replace(" ", ""):
        score = 950
    elif cand_family_lower.startswith(target_family_lower + " "):
        score = 700
    elif target_family_lower in cand_family_lower:
        score = 500
    else:
        return None

    if cand_bold == target_bold:
        score += 120
    else:
        score -= 40

    if cand_italic == target_italic:
        score += 120
    else:
        score -= 40

    return score


def _probe_ttc_index(path: str, bold: bool, italic: bool) -> int:
    """Select the best subfont index inside a .ttc collection using PIL.ImageFont."""
    if os.path.splitext(path)[1].lower() != ".ttc":
        return 0
    best_idx = 0
    best_score = -1
    for idx in range(8):
        try:
            f = ImageFont.truetype(path, size=20, index=idx)
            _, style_name = f.getname()
            s_lower = (style_name or "").lower()
            c_bold = "bold" in s_lower
            c_italic = "italic" in s_lower or "oblique" in s_lower
            sc = (2 if c_bold == bold else 0) + (2 if c_italic == italic else 0)
            if sc > best_score:
                best_score = sc
                best_idx = idx
            if sc == 4:
                break
        except Exception:
            break
    return best_idx


@lru_cache(maxsize=32)
def resolve_font_path(font_name: str, bold: bool, italic: bool) -> Tuple[Optional[str], int]:
    """
    Locate the best matching .ttf / .otf / .ttc file on the system for
    (font_name, bold, italic). Returns (path_or_none, ttc_index).
    """
    requested = (font_name or "Arial").strip()
    # If caller passed an explicit path to a font file
    if os.path.isfile(requested):
        return requested, _probe_ttc_index(requested, bold, italic)

    target_lower = requested.lower()
    best_path: Optional[str] = None
    best_score = -10**9

    # 1. Windows Registry match (fast & accurate for installed display names)
    if sys.platform == "win32":
        for reg_title, file_path in _collect_windows_registry_fonts():
            clean_title = _clean_registry_font_title(reg_title)
            # Handle multi-font TTC titles like "Cambria & Cambria Math"
            for part in clean_title.split("&"):
                cand_family, cand_bold, cand_italic = _extract_style_flags(part)
                sc = _score_font_candidate(
                    target_lower, bold, italic, cand_family, cand_bold, cand_italic
                )
                if sc is not None and sc > best_score:
                    best_score = sc
                    best_path = file_path

        if best_path and best_score >= 1000:
            return best_path, _probe_ttc_index(best_path, bold, italic)

    # 2. Linux/macOS fontconfig lookup via fc-match if available
    if sys.platform != "win32" and shutil.which("fc-match"):
        style_parts = []
        if bold:
            style_parts.append("Bold")
        if italic:
            style_parts.append("Italic")
        pattern = requested + (":" + " ".join(style_parts) if style_parts else "")
        try:
            proc = subprocess.run(
                ["fc-match", "-f", "%{file}\n", pattern],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            matched = proc.stdout.strip().splitlines()[0].strip() if proc.stdout.strip() else ""
            if matched and os.path.isfile(matched) and matched.lower().endswith(FONT_EXTENSIONS):
                return matched, _probe_ttc_index(matched, bold, italic)
        except Exception:
            pass

    # 3. Direct directory scan across system font directories
    target_compact = re.sub(r"[^a-z0-9]", "", target_lower)
    for root_dir in _font_search_dirs():
        for dirpath, _, filenames in os.walk(root_dir):
            for fname in filenames:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in FONT_EXTENSIONS:
                    continue
                stem = os.path.splitext(fname)[0]
                stem_lower = stem.lower()
                cand_family, cand_bold, cand_italic = _extract_style_flags(stem)
                # Detect common short suffixes like arialbd, ariali, arialbi
                if stem_lower.endswith("bi") or stem_lower.endswith("z"):
                    cand_bold = cand_bold or stem_lower.endswith("bi")
                    cand_italic = cand_italic or stem_lower.endswith("bi")
                elif stem_lower.endswith("bd") or stem_lower.endswith("b"):
                    if len(stem_lower) > len(target_compact):
                        cand_bold = True

                sc = _score_font_candidate(
                    target_lower, bold, italic, cand_family, cand_bold, cand_italic
                )
                if sc is None:
                    stem_compact = re.sub(r"[^a-z0-9]", "", stem_lower)
                    if stem_compact == target_compact:
                        sc = 900 + (120 if not bold else -40) + (120 if not italic else -40)
                    elif stem_compact.startswith(target_compact):
                        sc = 600
                if sc is not None and sc > best_score:
                    best_score = sc
                    best_path = os.path.join(dirpath, fname)

    if best_path and os.path.isfile(best_path):
        return best_path, _probe_ttc_index(best_path, bold, italic)

    # 4. Graceful fallback to common system fonts known to Pillow
    for fallback_name in COMMON_FONT_FALLBACKS:
        try:
            ImageFont.truetype(fallback_name, size=20)
            return fallback_name, 0
        except OSError:
            continue

    return None, 0


class FontMetricsEngine:
    """CPU-lightweight font metrics cache backed by PIL.ImageFont."""

    def __init__(self, font_name: str, bold: bool, italic: bool) -> None:
        self.requested_name = font_name
        self.bold = bold
        self.italic = italic
        self.font_path, self.font_index = resolve_font_path(font_name, bold, italic)
        self._fonts: Dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
        self._width_cache: Dict[Tuple[int, str], float] = {}

    def get_font(self, fs: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        font = self._fonts.get(fs)
        if font is not None:
            return font

        if self.font_path is not None:
            try:
                font = ImageFont.truetype(self.font_path, size=fs, index=self.font_index)
            except OSError:
                font = ImageFont.load_default()
        else:
            font = ImageFont.load_default()

        self._fonts[fs] = font
        return font

    def measure_text_width(self, text: str, fs: int) -> float:
        """Measure horizontal advance/visual width of a visible string at size fs."""
        if not text:
            return 0.0
        key = (fs, text)
        cached = self._width_cache.get(key)
        if cached is not None:
            return cached

        font = self.get_font(fs)
        advance_w = 0.0
        bbox_w = 0.0

        if hasattr(font, "getlength"):
            try:
                advance_w = float(font.getlength(text))
            except Exception:
                advance_w = 0.0

        if hasattr(font, "getbbox"):
            try:
                left, _, right, _ = font.getbbox(text)
                bbox_w = float(max(0, right - left))
            except Exception:
                bbox_w = 0.0

        if advance_w == 0.0 and bbox_w == 0.0 and hasattr(font, "getsize"):
            bbox_w = float(font.getsize(text)[0])

        width = max(advance_w, bbox_w)
        self._width_cache[key] = width
        return width

    def measure_block_height(self, lines: Sequence[str], fs: int) -> float:
        """
        Compute total rendered block height (including font ascent + descent line metrics)
        for the given wrapped visible lines at font size fs.
        """
        n_lines = max(1, len(lines))
        font = self.get_font(fs)

        line_height = float(fs)
        if hasattr(font, "getmetrics"):
            try:
                ascent, descent = font.getmetrics()
                metrics_h = float(max(1, ascent + descent))
                line_height = max(metrics_h, float(fs))
            except Exception:
                line_height = float(fs)
        elif hasattr(font, "getbbox"):
            try:
                _, top, _, bottom = font.getbbox("Hg")
                line_height = max(float(bottom - top), float(fs))
            except Exception:
                line_height = float(fs)

        if n_lines == 1:
            single_h = line_height
            sample = lines[0] if lines and lines[0] else "Hg"
            if hasattr(font, "getbbox"):
                try:
                    _, top, _, bottom = font.getbbox(sample)
                    single_h = max(line_height, float(bottom - top))
                except Exception:
                    pass
            return single_h

        return n_lines * line_height


# ---------------------------------------------------------------------------
# ASS Tag-Preserving Cleaning & Word Tokenization
# ---------------------------------------------------------------------------
def strip_fs_q_and_breaks(text: str) -> str:
    """
    Remove existing \\fs<num> and \\q<num> override tags inside {...} blocks,
    drop empty {} blocks, and normalize \\N / \\n line breaks into spaces.
    """
    if not text:
        return ""

    def _clean_block(match: re.Match[str]) -> str:
        inner = _STRIP_FS_Q_RE.sub("", match.group(1))
        return "{" + inner + "}" if inner else ""

    cleaned = _TAG_BLOCK_RE.sub(_clean_block, text)
    # Replace hard/soft ASS line breaks with spaces so adjacent words remain separated
    cleaned = re.sub(r"(?:\\[Nn])+", " ", cleaned)
    # Collapse spaces outside override blocks gently while preserving tags
    return cleaned.strip()


def tokenize_ass_words(text: str) -> List[WordToken]:
    """
    Split ASS text into word tokens while keeping formatting tags ({...})
    attached to their neighboring words as non-printing metadata.
    """
    if not text:
        return []

    tokens_raw: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if ch == "{":
            close_idx = text.find("}", i + 1)
            if close_idx != -1:
                buf.append(text[i : close_idx + 1])
                i = close_idx + 1
                continue
        if ch.isspace():
            if buf:
                candidate = "".join(buf)
                vis = _TAG_BLOCK_RE.sub("", candidate)
                if vis:
                    tokens_raw.append(candidate)
                    buf = []
                # If candidate only contained tags (e.g. '{\\i1} '), keep tags
                # attached in buf so they prefix the following word.
            while i < n and text[i].isspace():
                i += 1
            continue

        buf.append(ch)
        i += 1

    if buf:
        trailing = "".join(buf)
        vis = _TAG_BLOCK_RE.sub("", trailing)
        if vis or not tokens_raw:
            tokens_raw.append(trailing)
        else:
            # Trailing orphan formatting tag (e.g. ' {\\i0}'): attach to previous token
            tokens_raw[-1] = tokens_raw[-1] + trailing

    word_tokens: List[WordToken] = []
    for raw in tokens_raw:
        # Remove ASS override blocks from visible measurement string; treat \h as non-breaking space
        visible = _TAG_BLOCK_RE.sub("", raw).replace(r"\h", " ")
        word_tokens.append(WordToken(raw_text=raw, visible_text=visible))

    return word_tokens


def join_tokens(tokens: Sequence[WordToken]) -> Tuple[str, str]:
    """Join word tokens into (raw_ass_line, visible_line)."""
    raw_line = " ".join(t.raw_text for t in tokens)
    vis_line = " ".join(t.visible_text for t in tokens)
    return raw_line, vis_line


# ---------------------------------------------------------------------------
# Line-Break Strategies
# ---------------------------------------------------------------------------
def wrap_no_breaks(tokens: Sequence[WordToken]) -> List[List[WordToken]]:
    """Keep all tokens on a single line without inserting any new breaks."""
    return [list(tokens)] if tokens else [[]]


def wrap_max_fill(
    tokens: Sequence[WordToken],
    fs: int,
    w_max: float,
    engine: FontMetricsEngine,
) -> List[List[WordToken]]:
    """Standard greedy word-wrapping that fills each line up to W_max."""
    if not tokens:
        return [[]]

    lines: List[List[WordToken]] = []
    current: List[WordToken] = []

    for tok in tokens:
        if not current:
            current.append(tok)
            continue
        cand_vis = " ".join(t.visible_text for t in current) + " " + tok.visible_text
        if engine.measure_text_width(cand_vis, fs) <= w_max:
            current.append(tok)
        else:
            lines.append(current)
            current = [tok]

    if current:
        lines.append(current)

    return lines


def wrap_balanced_lines(
    tokens: Sequence[WordToken],
    fs: int,
    w_max: float,
    engine: FontMetricsEngine,
) -> List[List[WordToken]]:
    """
    Knuth-Plass-style dynamic programming line breaker that minimizes line-width
    variance and adjacent line-width differences while keeping each line <= W_max.
    """
    n = len(tokens)
    if n == 0:
        return [[]]
    if n == 1:
        return [list(tokens)]

    # Fast check: if the entire string fits on 1 line, 1 line has 0 variance.
    full_vis = " ".join(t.visible_text for t in tokens)
    total_w = engine.measure_text_width(full_vis, fs)
    if total_w <= w_max:
        return [list(tokens)]

    # Use greedy wrap to determine the minimum feasible number of lines K
    greedy_lines = wrap_max_fill(tokens, fs, w_max, engine)
    k_target = len(greedy_lines)
    if k_target <= 1:
        return greedy_lines

    # Precompute visible line widths width_mat[i][j] for tokens[i:j] (0 <= i < j <= n)
    # Pruning as soon as a segment exceeds w_max for multi-word spans.
    vis_list = [t.visible_text for t in tokens]
    width_mat: Dict[Tuple[int, int], float] = {}
    for i in range(n):
        acc_str = vis_list[i]
        w_single = engine.measure_text_width(acc_str, fs)
        width_mat[(i, i + 1)] = w_single
        for j in range(i + 2, n + 1):
            acc_str = acc_str + " " + vis_list[j - 1]
            w_span = engine.measure_text_width(acc_str, fs)
            if w_span > w_max:
                break
            width_mat[(i, j)] = w_span

    # Ideal target width per line for K lines
    w_ideal = min(w_max, total_w / float(k_target))
    inf = float("inf")

    # DP state: dp[k][j] = (min_cost, prev_split_idx, last_line_width)
    # Partition tokens[0:j] into k lines.
    dp_cost: List[List[float]] = [[inf] * (n + 1) for _ in range(k_target + 1)]
    dp_prev: List[List[int]] = [[-1] * (n + 1) for _ in range(k_target + 1)]
    dp_last_w: List[List[float]] = [[0.0] * (n + 1) for _ in range(k_target + 1)]

    for j in range(1, n + 1):
        w = width_mat.get((0, j))
        if w is None:
            continue
        if w <= w_max or j == 1:
            dp_cost[1][j] = (w - w_ideal) ** 2
            dp_prev[1][j] = 0
            dp_last_w[1][j] = w

    for k in range(2, k_target + 1):
        for j in range(k, n + 1):
            best_c = inf
            best_i = -1
            best_w = 0.0
            for i in range(k - 1, j):
                prev_c = dp_cost[k - 1][i]
                if prev_c == inf:
                    continue
                w = width_mat.get((i, j))
                if w is None:
                    continue
                if w > w_max and (j - i) > 1:
                    continue
                prev_w = dp_last_w[k - 1][i]
                # Penalize both deviation from mean width and width jump between adjacent lines
                step_cost = (w - w_ideal) ** 2 + 0.5 * ((w - prev_w) ** 2)
                if w > w_max:
                    step_cost += 1e9 + (w - w_max) ** 2
                cand_c = prev_c + step_cost
                if cand_c < best_c:
                    best_c = cand_c
                    best_i = i
                    best_w = w
            dp_cost[k][j] = best_c
            dp_prev[k][j] = best_i
            dp_last_w[k][j] = best_w

    if dp_cost[k_target][n] == inf:
        return greedy_lines

    # Reconstruct splits backwards
    splits: List[Tuple[int, int]] = []
    cur_j = n
    cur_k = k_target
    while cur_k >= 1:
        prev_i = dp_prev[cur_k][cur_j]
        if prev_i < 0:
            return greedy_lines
        splits.append((prev_i, cur_j))
        cur_j = prev_i
        cur_k -= 1
    splits.reverse()

    return [list(tokens[a:b]) for a, b in splits]


def apply_wrap_strategy(
    tokens: Sequence[WordToken],
    fs: int,
    w_max: float,
    strategy: str,
    engine: FontMetricsEngine,
) -> List[List[WordToken]]:
    """Dispatch wrapping to the chosen Line-Break Strategy."""
    if strategy == STRATEGY_NO_BREAKS:
        return wrap_no_breaks(tokens)
    if strategy == STRATEGY_MAX_FILL:
        return wrap_max_fill(tokens, fs, w_max, engine)
    return wrap_balanced_lines(tokens, fs, w_max, engine)


def evaluate_fit(
    tokens: Sequence[WordToken],
    fs: int,
    w_max: float,
    h_max: float,
    strategy: str,
    engine: FontMetricsEngine,
) -> Tuple[bool, List[List[WordToken]], float, float]:
    """
    Wrap tokens at font size fs and measure total block width & height.
    Returns (fits_box, wrapped_token_lines, block_width, block_height).
    """
    lines_tok = apply_wrap_strategy(tokens, fs, w_max, strategy, engine)
    vis_lines = [" ".join(t.visible_text for t in line) for line in lines_tok]
    block_w = max((engine.measure_text_width(vl, fs) for vl in vis_lines), default=0.0)
    block_h = engine.measure_block_height(vis_lines, fs)
    fits = (block_w <= w_max + 1e-6) and (block_h <= h_max + 1e-6)
    return fits, lines_tok, block_w, block_h


def optimize_text_fit(params: Dict[str, object]) -> Dict[str, object]:
    """Run the font-size search loop [min_fs..max_fs] and return optimal JSON payload."""
    x1 = float(params["x1"])
    y1 = float(params["y1"])
    x2 = float(params["x2"])
    y2 = float(params["y2"])
    padding = int(params["padding"])
    min_fs = int(params["min_fs"])
    max_fs = int(params["max_fs"])
    strategy = str(params["strategy"])
    font_name = str(params["font_name"])
    bold = bool(params["bold"])
    italic = bool(params["italic"])

    box_w = abs(x2 - x1)
    box_h = abs(y2 - y1)
    if box_w <= 0 or box_h <= 0:
        raise ValueError("Clip bounding box must have positive width and height.")

    w_max = max(1.0, box_w - 2.0 * padding)
    h_max = max(1.0, box_h - 2.0 * padding)

    cleaned_input = strip_fs_q_and_breaks(str(params["text"]))
    tokens = tokenize_ass_words(cleaned_input)

    engine = FontMetricsEngine(font_name=font_name, bold=bold, italic=italic)

    if not tokens:
        return {
            "ok": True,
            "font_size": max_fs,
            "wrapped_text": "",
            "line_count": 0,
            "block_width": 0.0,
            "block_height": 0.0,
            "w_max": round(w_max, 2),
            "h_max": round(h_max, 2),
            "font_name": font_name,
            "font_file": engine.font_path or "<default>",
            "strategy": strategy,
        }

    best_fs: Optional[int] = None
    best_lines: Optional[List[List[WordToken]]] = None
    best_w = 0.0
    best_h = 0.0

    # Optimization loop testing font sizes from min_fs (default 10) up to max_fs
    for fs in range(min_fs, max_fs + 1):
        fits, lines_tok, block_w, block_h = evaluate_fit(
            tokens, fs, w_max, h_max, strategy, engine
        )
        if fits:
            best_fs = fs
            best_lines = lines_tok
            best_w = block_w
            best_h = block_h

    # Graceful fallback if even min_fs overflows a tiny bounding box
    if best_fs is None or best_lines is None:
        _, best_lines, best_w, best_h = evaluate_fit(
            tokens, min_fs, w_max, h_max, strategy, engine
        )
        best_fs = min_fs

    raw_lines = [" ".join(t.raw_text for t in line) for line in best_lines]
    wrapped_text = r"\N".join(raw_lines)

    return {
        "ok": True,
        "font_size": int(best_fs),
        "wrapped_text": wrapped_text,
        "line_count": len(raw_lines),
        "block_width": round(best_w, 2),
        "block_height": round(best_h, 2),
        "w_max": round(w_max, 2),
        "h_max": round(h_max, 2),
        "font_name": font_name,
        "font_file": engine.font_path or "<default>",
        "strategy": strategy,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = parse_args(argv)
        params = load_effective_params(args)
        result = optimize_text_fit(params)
        sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
        return 0
    except Exception as exc:
        err_json = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n"
        sys.stdout.buffer.write(err_json.encode("utf-8"))
        return 1


if __name__ == "__main__":
    sys.exit(main())

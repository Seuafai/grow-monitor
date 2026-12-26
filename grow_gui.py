"""Plant health analysis GUI.

Wraps analyze.py in a desktop interface for selecting photos, CSVs,
adding notes, and chatting with Gemini about your DWC grow.

Requirements:
    pip install google-genai Pillow

Environment:
    GEMINI_API_KEY  get yours free at https://aistudio.google.com

Usage:
    python3 grow_gui.py
"""

import csv
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from datetime import datetime, timedelta
from tkinter import filedialog, messagebox, scrolledtext, ttk

from google import genai
from google.genai import types
from PIL import Image, ImageTk

csv.field_size_limit(sys.maxsize)


def _is_transient_ai_error(e):
    """True for retryable conditions: 503/high demand, 429 rate limit, timeouts."""
    s = str(e)
    low = s.lower()
    return ("503" in s or "UNAVAILABLE" in s or "high demand" in low
            or "429" in s or "RESOURCE_EXHAUSTED" in s or "overloaded" in low
            or "timeout" in low or "timed out" in low or "deadline" in low)


def _send_with_retry(chat, parts, attempts=3, delay=6):
    """Send a chat message, retrying transient API failures with backoff."""
    last = None
    for i in range(attempts):
        try:
            return chat.send_message(
                parts,
                config=types.GenerateContentConfig(temperature=0.2),
            )
        except Exception as e:
            last = e
            if not _is_transient_ai_error(e) or i == attempts - 1:
                raise
            time.sleep(delay * (i + 1))
    raise last


def _friendly_ai_error(e):
    """Turn raw Gemini API errors into something actionable."""
    s = str(e)
    if "RESOURCE_EXHAUSTED" in s or "429" in s or "quota" in s.lower():
        if "PerDay" in s or "per day" in s.lower() or "quotaValue" in s:
            return ("Daily AI quota reached for this model (20 requests/day on the free tier).\n\n"
                    "Pick a different model from the Model dropdown to get a fresh quota, "
                    "or wait for the daily reset.")
        return ("AI rate limit hit (too many requests in a short period).\n\n"
                "Wait about a minute and try again, or pick another model.")
    if "high demand" in s.lower() or "overloaded" in s.lower():
        return ("The model is busy right now (high demand).\n\n"
                "Try again shortly, or pick another model from the Model dropdown.")
    if "no longer available" in s.lower():
        return ("That model is no longer available for this API key.\n\n"
                "Pick a different model from the Model dropdown.")
    return f"Error: {s}"

DEFAULT_HISTORY = os.path.expanduser("~/plant-monitor/data/history.json")
# Failed analyses are queued here so nothing is lost when the model is busy.
# Each draft is its own folder: draft.json, photos/, sensor.csv.
PENDING_DIR = os.path.expanduser("~/plant-monitor/data/pending")
# Stable copies of photos attached to saved history entries.
ENTRY_PHOTOS_DIR = os.path.expanduser("~/plant-monitor/data/photos/entries")

# Photos are downscaled before upload: keeps quality for visual analysis while
# cutting payload ~5x and input tokens ~3.5x (images are tokenized by area).
AI_IMAGE_MAX_PX = 1024
AI_IMAGE_QUALITY = 85

SCHEMA_HINT = json.dumps(
    {
        "health_score": "number 0-100",
        "overall_assessment": "string",
        "issues": [{"type": "string", "severity": "string", "description": "string"}],
        "recommendations": ["string"],
    },
    indent=2,
)

DWC_CONTEXT = """
You are analyzing a Deep Water Culture (DWC) hydroponic grow.
Key DWC parameters to monitor:
- pH: should be 5.5-6.5 (optimal 5.8-6.0). Swings cause lockout.
- Water temperature: should be 65-80F (18-26C). Too warm = root rot, low dissolved oxygen.
- EC/PPM: varies by growth stage. Veg 800-1200 PPM, flower 1000-1400 PPM.
- Dissolved oxygen: air pump must run 24/7. Brown/mushy roots = root rot.
- Reservoir level: tops should not touch solution, 1-2 inches gap.
- Nutrients: use hydro-specific nutrients, not soil.
- VPD: should be 0.4-1.2 kPa depending on growth stage.
Watch for: root rot (brown slimy roots), pH swings, nutrient burn tips,
calcium deficiency (common in DWC), and light stress.
"""


def extract_date_taken(path):
    try:
        img = Image.open(path)
        exif = img.getexif()
        for tag_id in (36867, 36868, 306):
            if tag_id in exif:
                raw = exif[tag_id]
                return datetime.strptime(raw, "%Y:%m:%d %H:%M:%S").isoformat()
    except Exception:
        pass
    return None


DWC_OPTIMAL_RANGES = {
    "temp": {"min": 65, "max": 80, "unit": "F", "label": "Temperature"},
    "temperature": {"min": 65, "max": 80, "unit": "F", "label": "Temperature"},
    "humidity": {"min": 40, "max": 70, "unit": "%", "label": "Humidity"},
    "vpd": {"min": 0.8, "max": 1.2, "unit": "kPa", "label": "VPD"},
    "co2": {"min": 800, "max": 1500, "unit": "ppm", "label": "CO2"},
    "ec": {"min": 0.8, "max": 2.5, "unit": "mS/cm", "label": "EC"},
    "ph": {"min": 5.5, "max": 6.5, "unit": "", "label": "pH"},
}

_PARSE_CSV_CACHE = {}


def parse_csv_cached(path):
    """parse_csv() memoised on (path, mtime, size).

    Parsing a multi-MB export takes >1s, and the grow view asks for the same
    file once per entry, so without this a single grow selection re-parsed it
    dozens of times. Cache is invalidated when the file changes on disk.
    """
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return parse_csv(path)
    hit = _PARSE_CSV_CACHE.get(key)
    if hit is None:
        hit = parse_csv(path)
        _PARSE_CSV_CACHE[key] = hit
        if len(_PARSE_CSV_CACHE) > 8:
            for k in list(_PARSE_CSV_CACHE)[:-4]:
                _PARSE_CSV_CACHE.pop(k, None)
    return hit


def parse_csv(path):
    stats = {}
    raw_rows = []
    fieldnames = []
    temp_is_celsius = False

    with open(path, newline="") as f:
        all_lines = f.readlines()

    header_idx = None
    for i, line in enumerate(all_lines):
        stripped = line.strip()
        if stripped.lower().startswith("temperature units"):
            if "℃" in stripped or "c" in stripped.lower().split(",")[-1].strip():
                temp_is_celsius = True
        if stripped.startswith("Time,"):
            header_idx = i
            break

    if header_idx is None:
        return stats, fieldnames, raw_rows

    import io
    data_text = "".join(all_lines[header_idx:])
    reader = csv.DictReader(io.StringIO(data_text))
    fieldnames = reader.fieldnames or []
    for row in reader:
        if all((v or "").strip() == "" for v in row.values()):
            continue
        raw_rows.append(row)

    if not raw_rows:
        return stats, fieldnames, raw_rows

    for col in fieldnames:
        if "time" in col.lower():
            continue
        vals = []
        for row in raw_rows:
            raw = (row.get(col) or "").strip()
            if raw in ("", "N/A", "--"):
                continue
            try:
                vals.append(float(raw))
            except ValueError:
                continue
        if vals:
            avg_val = sum(vals) / len(vals)
            first_half = vals[: len(vals) // 2] if len(vals) > 2 else vals
            second_half = vals[len(vals) // 2 :] if len(vals) > 2 else vals
            first_avg = sum(first_half) / len(first_half) if first_half else 0
            second_avg = sum(second_half) / len(second_half) if second_half else 0
            diff = second_avg - first_avg
            pct_change = (diff / first_avg * 100) if first_avg else 0
            if abs(pct_change) < 3:
                trend = "stable"
            elif pct_change > 0:
                trend = "rising"
            else:
                trend = "falling"

            col_lower = col.lower()
            optimal = None
            range_status = "ok"
            for key, r in DWC_OPTIMAL_RANGES.items():
                if key in col_lower:
                    optimal = r
                    if avg_val < r["min"]:
                        range_status = "low"
                    elif avg_val > r["max"]:
                        range_status = "high"
                    break

            if temp_is_celsius and "temp" in col_lower and optimal and optimal["unit"] == "F":
                optimal = {"min": round((optimal["min"] - 32) * 5/9, 1), "max": round((optimal["max"] - 32) * 5/9, 1), "unit": "°C", "label": optimal["label"]}
                if avg_val < optimal["min"]:
                    range_status = "low"
                elif avg_val > optimal["max"]:
                    range_status = "high"
                else:
                    range_status = "ok"

            stats[col] = {
                "min": round(min(vals), 2),
                "max": round(max(vals), 2),
                "avg": round(avg_val, 2),
                "samples": len(vals),
                "values": vals,
                "trend": trend,
                "pct_change": round(pct_change, 1),
                "optimal": optimal,
                "range_status": range_status,
            }
    return stats, fieldnames, raw_rows


TIME_FMTS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y, %H:%M:%S",
              "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%d/%m/%Y %H:%M", "%Y-%m-%dT%H:%M:%S")


def _parse_time_col(raw_t):
    for fmt in TIME_FMTS:
        try:
            return datetime.strptime(raw_t.strip(), fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw_t.strip())
    except Exception:
        return None


def compute_windowed_csv_stats(csv_path, start_dt, end_dt):
    stats, fieldnames, raw_rows = parse_csv(csv_path)
    if not raw_rows:
        return {}
    time_col = None
    for col in fieldnames:
        if "time" in col.lower() or "date" in col.lower():
            time_col = col
            break
    if not time_col:
        return stats
    filtered = []
    for row in raw_rows:
        parsed = _parse_time_col(row.get(time_col, ""))
        if parsed is None:
            continue
        if start_dt and parsed < start_dt:
            continue
        if end_dt and parsed >= end_dt:
            continue
        filtered.append(row)
    if not filtered:
        return {}
    windowed = {}
    for col in fieldnames:
        if "time" in col.lower():
            continue
        vals = []
        for row in filtered:
            raw = row.get(col, "").strip()
            if raw in ("", "N/A", "--"):
                continue
            try:
                vals.append(float(raw))
            except ValueError:
                continue
        if not vals:
            continue
        avg_val = sum(vals) / len(vals)
        first_half = vals[:len(vals) // 2] if len(vals) > 2 else vals
        second_half = vals[len(vals) // 2:] if len(vals) > 2 else vals
        first_avg = sum(first_half) / len(first_half) if first_half else 0
        second_avg = sum(second_half) / len(second_half) if second_half else 0
        diff = second_avg - first_avg
        pct_change = (diff / first_avg * 100) if first_avg else 0
        trend = "stable" if abs(pct_change) < 3 else ("rising" if pct_change > 0 else "falling")
        col_lower = col.lower()
        optimal = None
        range_status = "ok"
        for key, r in DWC_OPTIMAL_RANGES.items():
            if key in col_lower:
                optimal = r
                if avg_val < r["min"]:
                    range_status = "low"
                elif avg_val > r["max"]:
                    range_status = "high"
                break
        windowed[col] = {
            "min": round(min(vals), 2), "max": round(max(vals), 2),
            "avg": round(avg_val, 2), "samples": len(vals),
            "trend": trend, "pct_change": round(pct_change, 1),
            "optimal": optimal, "range_status": range_status,
        }
    return windowed


def load_history(path):
    if os.path.isfile(path):
        with open(path) as f:
            return json.load(f)
    return {"analyses": []}


def save_history(path, history):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(history, f, indent=2)


def build_history_text(history):
    if not history["analyses"]:
        return ""
    past = []
    for entry in history["analyses"][-10:]:
        plant_str = f" [{entry.get('plant', '')}]" if entry.get("plant") else ""
        score = entry.get("analysis", {}).get("health_score", "?")
        assessment = entry.get("analysis", {}).get("overall_assessment", "")[:120]
        note_str = f" | note: {entry.get('note')}" if entry.get("note") else ""
        past.append(f"  [{entry.get('date_taken', 'unknown')}]{plant_str} score={score} -- {assessment}{note_str}")
    return "\nPast observations (most recent 10):\n" + "\n".join(past)


# --- Colors ---
BG = "#0d1117"
BG_CARD = "#161b22"
BG_INPUT = "#21262d"
BG_HEADER = "#010409"
FG = "#e6edf3"
FG_DIM = "#7d8590"
FG_ACCENT = "#58a6ff"
GREEN = "#3fb950"
RED = "#f85149"
YELLOW = "#d29922"
ORANGE = "#db6d28"
BORDER = "#30363d"
SIDEBAR_BG = "#0d1117"


class GrowGUI:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("GrowLab")
        self.root.geometry("1280x820")
        self.root.minsize(960, 650)
        self.root.configure(bg=BG)

        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", background=BG, foreground=FG, fieldbackground=BG_INPUT, bordercolor=BORDER)
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("Card.TFrame", background=BG_CARD)
        style.configure("TFrame", background=BG)
        style.configure("TCombobox", fieldbackground=BG_INPUT, foreground=FG)
        style.configure("TButton", background=BG_CARD, foreground=FG)
        style.map("TButton", background=[("active", BORDER)])
        style.configure("Accent.TButton", background="#238636", foreground="white")
        style.map("Accent.TButton", background=[("active", "#2ea043")])
        style.configure("Header.TLabel", font=("Segoe UI", 12, "bold"), foreground=FG_ACCENT)
        style.configure("CardHeader.TLabel", font=("Segoe UI", 10, "bold"), foreground=FG)
        style.configure("Sub.TLabel", font=("Segoe UI", 9), foreground=FG_DIM)
        style.configure("Big.TButton", font=("Segoe UI", 11, "bold"), background="#238636", foreground="white")
        style.configure("Treeview", background=BG_INPUT, foreground=FG, fieldbackground=BG_INPUT, rowheight=26)
        style.configure("Treeview.Heading", background=BG_CARD, foreground=FG_ACCENT, font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", "#1f3a5f")])
        style.configure("Metric.TLabel", font=("Consolas", 18, "bold"), foreground=FG)
        style.configure("MetricDim.TLabel", font=("Segoe UI", 8), foreground=FG_DIM)

        self.plant_names_file = os.path.expanduser("~/plant-monitor/data/plant_names.json")
        self.grow_counter_file = os.path.expanduser("~/plant-monitor/data/grow_counter.json")
        self.timelapse_base = os.path.expanduser("~/plant-monitor/data/photos/timelapse")
        self.hist_photo_images = []
        self._grow_tree_map = {}
        self._entry_tree_map = {}
        self._tl_dates = {}
        self._tl_photos = []
        self._tl_photo_items = []
        self._tl_thumb_cache = {}
        self._tl_pending_paths = []
        self._tl_batch_size = 20
        self._tl_worker_lock = threading.Lock()
        self._tl_generation_token = None
        self.tl_slideshow_id = None
        self.tl_slideshow_idx = 0
        self.tl_slideshow_paths = []
        self._tl_selected = set()
        self._tl_excluded = set()
        self._current_view = None
        self._sidebar_grow_items = {}
        self._sidebar_tl_items = {}
        self._sidebar_pending_items = {}
        self._active_grow = None

        self._build_ui()
        self._refresh_all()
        self.root.after(2000, self._auto_sync_on_startup)

    # ================================================================== UI
    def _build_ui(self):
        # Status bar (bottom, always visible)
        self.status_frame = tk.Frame(self.root, bg=BG_HEADER, height=30)
        self.status_frame.pack(side="bottom", fill="x")
        self.status_frame.pack_propagate(False)
        self.tl_status = tk.Label(self.status_frame, text="", bg=BG_HEADER, fg=FG_DIM, font=("Consolas", 9))
        self.tl_status.pack(side="right", padx=10)
        tk.Label(self.status_frame, text=" GrowLab", bg=BG_HEADER, fg=FG_DIM, font=("Segoe UI", 8)).pack(side="left", padx=10)

        # Main area: sidebar | content
        main = ttk.Frame(self.root)
        main.pack(fill="both", expand=True)

        # Sidebar
        self.sidebar = tk.Frame(main, bg=SIDEBAR_BG, width=230)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        self._build_sidebar()

        # Divider
        sep = tk.Frame(main, bg=BORDER, width=1)
        sep.pack(side="left", fill="y")

        # Content area
        self.content_frame = ttk.Frame(main)
        self.content_frame.pack(side="left", fill="both", expand=True)

        # Default to log view
        self._show_log_view()
        self._refresh_history()
        self.root.after(500, self._check_pi_connection)
        self.root.after(2000, self._start_timelapse_monitor)

    def _build_sidebar(self):
        # App title
        tk.Label(self.sidebar, text=" GrowLab", bg=SIDEBAR_BG, fg=FG_ACCENT,
                 font=("Segoe UI", 16, "bold"), anchor="w").pack(fill="x", padx=10, pady=(14, 0))
        tk.Label(self.sidebar, text=" DWC Health Monitor", bg=SIDEBAR_BG, fg=FG_DIM,
                 font=("Segoe UI", 8), anchor="w").pack(fill="x", padx=10, pady=(0, 10))

        # --- Grows section ---
        tk.Label(self.sidebar, text=" GROWS", bg=SIDEBAR_BG, fg=FG_DIM,
                 font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", pady=(4, 2))

        grow_list_frame = tk.Frame(self.sidebar, bg=SIDEBAR_BG)
        grow_list_frame.pack(fill="x", padx=8)
        grow_list_scroll = ttk.Scrollbar(grow_list_frame, orient="vertical")
        self.sidebar_grow_list = tk.Listbox(
            grow_list_frame, bg=BG_INPUT, fg=FG, selectbackground="#1f3a5f",
            selectforeground="white", font=("Segoe UI", 9), relief="flat",
            activestyle="none", height=8, bd=0, highlightthickness=0,
            selectborderwidth=0, yscrollcommand=grow_list_scroll.set,
        )
        grow_list_scroll.config(command=self.sidebar_grow_list.yview)
        grow_list_scroll.pack(side="right", fill="y")
        self.sidebar_grow_list.pack(side="left", fill="x", expand=True)
        self.sidebar_grow_list.bind("<<ListboxSelect>>", self._on_sidebar_grow_select)

        grow_btns = tk.Frame(self.sidebar, bg=SIDEBAR_BG)
        grow_btns.pack(fill="x", padx=8, pady=4)
        tk.Button(grow_btns, text="+ New Grow", command=self._new_grow_dialog,
                  bg="#238636", fg="white", font=("Segoe UI", 8, "bold"),
                  bd=0, padx=8, pady=3, cursor="hand2").pack(side="left")
        tk.Button(grow_btns, text="+ Entry", command=self._add_entry,
                  bg=BG_CARD, fg=FG, font=("Segoe UI", 8),
                  bd=0, padx=8, pady=3, cursor="hand2").pack(side="left", padx=(6, 0))

        # --- Pending analyses (failed/busy-model entries) ---
        tk.Label(self.sidebar, text=" PENDING", bg=SIDEBAR_BG, fg=FG_DIM,
                 font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", pady=(10, 2))
        pending_frame = tk.Frame(self.sidebar, bg=SIDEBAR_BG)
        pending_frame.pack(fill="x", padx=8)
        pending_scroll = ttk.Scrollbar(pending_frame, orient="vertical")
        self.sidebar_pending_list = tk.Listbox(
            pending_frame, bg=BG_INPUT, fg=FG, selectbackground="#1f3a5f",
            selectforeground="white", font=("Segoe UI", 8), relief="flat",
            activestyle="none", height=3, bd=0, highlightthickness=0,
            selectborderwidth=0, yscrollcommand=pending_scroll.set,
        )
        pending_scroll.config(command=self.sidebar_pending_list.yview)
        pending_scroll.pack(side="right", fill="y")
        self.sidebar_pending_list.pack(side="left", fill="x", expand=True)
        self.sidebar_pending_list.bind("<Double-1>", self._retry_pending)
        pend_btns = tk.Frame(self.sidebar, bg=SIDEBAR_BG)
        pend_btns.pack(fill="x", padx=8, pady=(3, 0))
        tk.Button(pend_btns, text="Retry", command=self._retry_pending,
                  bg="#238636", fg="white", font=("Segoe UI", 8),
                  bd=0, padx=6, pady=2, cursor="hand2").pack(side="left")
        tk.Button(pend_btns, text="Edit", command=self._edit_pending,
                  bg=BG_CARD, fg=FG, font=("Segoe UI", 8),
                  bd=0, padx=6, pady=2, cursor="hand2").pack(side="left", padx=(5, 0))
        tk.Button(pend_btns, text="Delete", command=self._delete_pending,
                  bg=BG_CARD, fg=FG, font=("Segoe UI", 8),
                  bd=0, padx=6, pady=2, cursor="hand2").pack(side="left", padx=(5, 0))

        # --- Separator ---
        tk.Frame(self.sidebar, bg=BORDER, height=1).pack(fill="x", padx=10, pady=10)

        # --- Timelapse section ---
        tk.Label(self.sidebar, text=" TIMELAPSE", bg=SIDEBAR_BG, fg=FG_DIM,
                 font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", pady=(0, 2))

        tl_list_frame = tk.Frame(self.sidebar, bg=SIDEBAR_BG)
        tl_list_frame.pack(fill="x", padx=8)
        tl_list_scroll = ttk.Scrollbar(tl_list_frame, orient="vertical")
        self.sidebar_tl_list = tk.Listbox(
            tl_list_frame, bg=BG_INPUT, fg=FG, selectbackground="#1f3a5f",
            selectforeground="white", font=("Segoe UI", 9), relief="flat",
            activestyle="none", height=8, bd=0, highlightthickness=0,
            selectborderwidth=0, yscrollcommand=tl_list_scroll.set,
        )
        tl_list_scroll.config(command=self.sidebar_tl_list.yview)
        tl_list_scroll.pack(side="right", fill="y")
        self.sidebar_tl_list.pack(side="left", fill="x", expand=True)
        self.sidebar_tl_list.bind("<<ListboxSelect>>", self._on_sidebar_tl_select)
        self.sidebar_tl_list.bind("<Button-3>", self._on_tl_right_click)

        tl_btns = tk.Frame(self.sidebar, bg=SIDEBAR_BG)
        tl_btns.pack(fill="x", padx=8, pady=4)
        tk.Button(tl_btns, text="Timelapse", command=self._show_timelapse_view,
                  bg=BG_CARD, fg=FG, font=("Segoe UI", 8),
                  bd=0, padx=8, pady=3, cursor="hand2").pack(side="left")
        tk.Button(tl_btns, text="Delete", command=self._delete_tl_grow,
                  bg=BG_CARD, fg=FG, font=("Segoe UI", 8),
                  bd=0, padx=8, pady=3, cursor="hand2").pack(side="left", padx=(6, 0))

        self.tl_status_frame = tk.Frame(self.sidebar, bg=SIDEBAR_BG)
        self.tl_status_frame.pack(fill="x", padx=8, pady=(0, 4))
        self.tl_status_dot = tk.Label(self.tl_status_frame, text="\u25cf", bg=SIDEBAR_BG, fg="#666",
                                      font=("Segoe UI", 8))
        self.tl_status_dot.pack(side="left")
        self.tl_status_text = tk.Label(self.tl_status_frame, text="Checking...", bg=SIDEBAR_BG, fg=FG_DIM,
                                       font=("Segoe UI", 8))
        self.tl_status_text.pack(side="left", padx=(2, 0))
        tk.Button(self.tl_status_frame, text="Restart", command=self._tl_restart,
                  bg=BG_CARD, fg=FG_DIM, font=("Segoe UI", 7),
                  bd=0, padx=4, pady=1, cursor="hand2").pack(side="right")
        tk.Button(self.tl_status_frame, text="Settings", command=self._tl_settings,
                  bg=BG_CARD, fg=FG_DIM, font=("Segoe UI", 7),
                  bd=0, padx=4, pady=1, cursor="hand2").pack(side="right", padx=(4, 0))

        # --- Separator ---
        tk.Frame(self.sidebar, bg=BORDER, height=1).pack(fill="x", padx=10, pady=10)

        # --- Bottom buttons ---
        tk.Button(self.sidebar, text="Live View", command=self._open_live_view,
                  bg=BG_CARD, fg=FG, font=("Segoe UI", 9),
                  bd=0, padx=8, pady=4, cursor="hand2", anchor="w").pack(fill="x", padx=8, pady=(0, 4))

        # Sidebar refresh button
        tk.Button(self.sidebar, text="Refresh", command=self._refresh_all,
                  bg=BG_CARD, fg=FG_DIM, font=("Segoe UI", 8),
                  bd=0, padx=8, pady=3, cursor="hand2", anchor="w").pack(fill="x", padx=8)

    def _refresh_all(self):
        self._refresh_history()
        self._refresh_sidebar_grows()
        self._refresh_sidebar_pending()
        self._refresh_sidebar_tl()
        self._tl_refresh_grows()

    def _auto_sync_on_startup(self):
        for i in range(self.sidebar_tl_list.size()):
            folder = self._sidebar_tl_items.get(i)
            if not folder:
                continue
            local_dir = os.path.join(self.timelapse_base, folder)
            pi_source = f"~/plant-monitor/data/photos/timelapse/{folder}"
            os.makedirs(local_dir, exist_ok=True)

            def sync_folder(ld=local_dir, pd=pi_source):
                try:
                    result = subprocess.run(
                        ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                         "hawkewing@raspberrypi.local", f"find {pd} -name '*.jpg' -type f 2>/dev/null"],
                        capture_output=True, text=True, timeout=10,
                    )
                    files = [l.strip() for l in result.stdout.strip().splitlines() if l.strip()]
                    if not files:
                        return
                    subprocess.run(
                        ["rsync", "-az", "--timeout=10",
                         f"hawkewing@raspberrypi.local:{pd}/", ld + "/"],
                        timeout=120,
                    )
                    self.root.after(0, self._tl_load_folder)
                except Exception:
                    pass

            threading.Thread(target=sync_folder, daemon=True).start()
            break

    def _check_timelapse_status(self):
        def check():
            try:
                result = subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     "hawkewing@raspberrypi.local", "pgrep -f 'timelapse.py'"],
                    capture_output=True, text=True, timeout=8,
                )
                running = bool(result.stdout.strip())
                self.root.after(0, lambda: self._update_tl_status(running))
            except Exception:
                self.root.after(0, lambda: self._update_tl_status(None))
        threading.Thread(target=check, daemon=True).start()

    def _update_tl_status(self, running):
        if running is True:
            self.tl_status_dot.config(fg="#2ea043")
            self.tl_status_text.config(text="Running")
        elif running is False:
            self.tl_status_dot.config(fg="#e04040")
            self.tl_status_text.config(text="Stopped")
        else:
            self.tl_status_dot.config(fg="#e0a030")
            self.tl_status_text.config(text="Pi offline")

    def _tl_restart(self):
        def do_restart():
            try:
                self.root.after(0, lambda: self.tl_status_text.config(text="Restarting..."))
                self.root.after(0, lambda: self.tl_status_dot.config(fg="#e0a030"))
                subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     "hawkewing@raspberrypi.local",
                     "pkill -f '[t]imelapse.py'; sleep 1; cd ~/plant-monitor && nohup python3 scripts/timelapse.py > logs/timelapse.log 2>&1 &"],
                    capture_output=True, timeout=15,
                )
                time.sleep(2)
                self.root.after(0, lambda: self._check_timelapse_status())
            except Exception:
                self.root.after(0, lambda: self._update_tl_status(None))
        threading.Thread(target=do_restart, daemon=True).start()

    def _tl_settings(self):
        pi_cfg_path = "~/plant-monitor/scripts/timelapse_config.json"
        pi_user_host = "hawkewing@raspberrypi.local"

        def read_config():
            try:
                r = subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     pi_user_host, f"cat {pi_cfg_path} 2>/dev/null"],
                    capture_output=True, text=True, timeout=10,
                )
                if r.returncode == 0 and r.stdout.strip():
                    cfg = json.loads(r.stdout)
                    cfg.setdefault("interval_minutes", 10)
                    cfg.setdefault("start_time", "06:00")
                    cfg.setdefault("end_time", "22:00")
                    cfg.setdefault("width", 1920)
                    cfg.setdefault("height", 1080)
                    return cfg
            except Exception:
                pass
            return None

        cfg = read_config()
        if cfg is None:
            messagebox.showerror("Timelapse Settings",
                                 "Could not read timelapse config from the Pi.\n"
                                 "Check that the Pi is reachable (ssh hawkewing@raspberrypi.local).")
            return

        win = tk.Toplevel(self.root)
        win.title("Timelapse Settings")
        win.configure(bg=BG_CARD)
        win.transient(self.root)
        win.resizable(False, False)

        body = tk.Frame(win, bg=BG_CARD)
        body.pack(fill="both", expand=True, padx=16, pady=12)

        def row(label_text):
            f = tk.Frame(body, bg=BG_CARD)
            f.pack(fill="x", pady=3)
            tk.Label(f, text=label_text, bg=BG_CARD, fg=FG, font=("Segoe UI", 9),
                     width=16, anchor="w").pack(side="left")
            return f

        r_int = row("Interval (min):")
        var_int = tk.StringVar(value=str(cfg.get("interval_minutes", 10)))
        tk.Spinbox(r_int, from_=1, to=1440, textvariable=var_int, width=8).pack(side="left")

        r_start = row("Start time:")
        var_start = tk.StringVar(value=str(cfg.get("start_time", "06:00")))
        tk.Entry(r_start, textvariable=var_start, width=8).pack(side="left")

        r_end = row("End time:")
        var_end = tk.StringVar(value=str(cfg.get("end_time", "22:00")))
        tk.Entry(r_end, textvariable=var_end, width=8).pack(side="left")

        r_dir = row("Save to grow:")
        dir_options = self._timelapse_folder_names()
        cur_dir = os.path.basename(str(cfg.get("directory", "")).rstrip("/")) or ""
        if cur_dir and cur_dir not in dir_options:
            dir_options = [cur_dir] + dir_options
        var_dir = tk.StringVar(value=cur_dir)
        ttk.Combobox(r_dir, textvariable=var_dir, width=28, values=dir_options).pack(side="left")

        tk.Label(body, text="Start/end use HH:MM 24h format. Photos only taken",
                 bg=BG_CARD, fg=FG_DIM, font=("Segoe UI", 7)).pack(anchor="w", pady=(8, 0))
        tk.Label(body, text="during light hours between those times.",
                 bg=BG_CARD, fg=FG_DIM, font=("Segoe UI", 7)).pack(anchor="w")
        tk.Label(body, text="Save to grow controls which timelapse folder the Pi writes to.",
                 bg=BG_CARD, fg=FG_DIM, font=("Segoe UI", 7)).pack(anchor="w")

        def on_save():
            try:
                minutes = int(var_int.get().strip())
                if not (1 <= minutes <= 1440):
                    raise ValueError
            except ValueError:
                messagebox.showerror("Invalid", "Interval must be a whole number of minutes (1-1440).", parent=win)
                return
            st = var_start.get().strip()
            en = var_end.get().strip()
            try:
                datetime.strptime(st, "%H:%M")
                datetime.strptime(en, "%H:%M")
            except ValueError:
                messagebox.showerror("Invalid", "Start and End time must be HH:MM (24-hour).", parent=win)
                return
            w, h = 1280, 720

            new_cfg = dict(cfg)
            new_cfg["interval_minutes"] = minutes
            new_cfg["start_time"] = st
            new_cfg["end_time"] = en
            new_cfg["width"] = w
            new_cfg["height"] = h
            grow_dir = var_dir.get().strip()
            if grow_dir:
                new_cfg["directory"] = f"~/plant-monitor/data/photos/timelapse/{grow_dir}"

            status_label.config(text="Saving to Pi...")
            win.update_idletasks()

            def write_and_apply():
                try:
                    text = json.dumps(new_cfg, indent=2)
                    r = subprocess.run(
                        ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                         pi_user_host, f"cat > {pi_cfg_path} <<'EOF'\n{text}\nEOF"],
                        capture_output=True, timeout=10,
                    )
                    if r.returncode != 0:
                        self.root.after(0, lambda: status_label.config(
                            text=f"Failed to write config (ssh rc={r.returncode})", foreground="#e04040"))
                        return
                    self.root.after(0, win.destroy)
                    self.root.after(0, lambda: self.tl_status_text.config(text="Setting applied..."))
                    self._tl_restart()
                except Exception as e:
                    self.root.after(0, lambda: status_label.config(text=f"Error: {e}", foreground="#e04040"))
            threading.Thread(target=write_and_apply, daemon=True).start()

        def on_cancel():
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", on_cancel)

        btns = tk.Frame(win, bg=BG_CARD)
        btns.pack(fill="x", padx=16, pady=(0, 12))
        tk.Button(btns, text="Cancel", command=on_cancel, bg=BG_CARD, fg=FG,
                  font=("Segoe UI", 9), bd=0, padx=10, pady=3).pack(side="right")
        tk.Button(btns, text="Save & Restart", command=on_save, bg="#1a3a5f", fg=FG,
                  font=("Segoe UI", 9, "bold"), bd=0, padx=10, pady=3).pack(side="right", padx=(0, 6))
        status_label = tk.Label(btns, text="", bg=BG_CARD, fg=FG_DIM, font=("Segoe UI", 8))
        status_label.pack(side="left")

        win.grab_set()
        win.update_idletasks()
        win.geometry("")

    def _start_timelapse_monitor(self):
        self._check_timelapse_status()
        self.root.after(30000, self._start_timelapse_monitor)

    # ----------------------------------------------------------- Content views
    def _clear_content(self):
        for w in self.content_frame.winfo_children():
            w.destroy()

    def _show_log_view(self):
        if self._current_view == "log":
            return
        self._clear_content()
        self._current_view = "log"
        container = self.content_frame
        pad = {"padx": 8, "pady": 4}

        # Top action bar
        top_bar = ttk.Frame(container)
        top_bar.pack(fill="x", **pad)
        ttk.Button(top_bar, text="New Grow", style="Accent.TButton", command=self._new_grow_dialog).pack(side="left")
        ttk.Button(top_bar, text="Add Entry", command=self._add_entry).pack(side="left", padx=(8, 0))
        ttk.Button(top_bar, text="Edit", command=self._edit_history_entry).pack(side="right")
        ttk.Button(top_bar, text="Delete Entry", command=self._delete_history_entry).pack(side="right", padx=(0, 4))
        ttk.Button(top_bar, text="Delete Grow", command=self._delete_grow).pack(side="right", padx=(0, 4))

        # Split: entries list + detail
        split = ttk.PanedWindow(container, orient="vertical")
        split.pack(fill="both", expand=True, **pad)

        # -- Entry list (top) --
        entries_frame = ttk.Frame(split)
        split.add(entries_frame, weight=1)

        entry_cols = ("date", "type", "score", "note")
        self.hist_entry_tree = ttk.Treeview(entries_frame, columns=entry_cols, show="headings", selectmode="browse", height=8)
        self.hist_entry_tree.heading("date", text="Date")
        self.hist_entry_tree.heading("type", text="Type")
        self.hist_entry_tree.heading("score", text="Score")
        self.hist_entry_tree.heading("note", text="Note")
        self.hist_entry_tree.column("date", width=120)
        self.hist_entry_tree.column("type", width=55, anchor="center")
        self.hist_entry_tree.column("score", width=45, anchor="center")
        self.hist_entry_tree.column("note", width=350)

        esb = ttk.Scrollbar(entries_frame, orient="vertical", command=self.hist_entry_tree.yview)
        self.hist_entry_tree.configure(yscrollcommand=esb.set)
        self.hist_entry_tree.pack(side="left", fill="both", expand=True)
        esb.pack(side="right", fill="y")
        self.hist_entry_tree.bind("<<TreeviewSelect>>", self._on_entry_select)

        # -- Detail notebook (bottom) --
        detail_nb = ttk.Notebook(split)
        split.add(detail_nb, weight=2)

        detail_tab = ttk.Frame(detail_nb)
        detail_nb.add(detail_tab, text=" Detail ")
        self.hist_detail = scrolledtext.ScrolledText(
            detail_tab, wrap="word", state="disabled",
            bg=BG_CARD, fg=FG, relief="flat",
            font=("Consolas", 9), padx=6, pady=4,
        )
        self.hist_detail.pack(fill="both", expand=True)

        photo_tab = ttk.Frame(detail_nb)
        detail_nb.add(photo_tab, text=" Photos ")
        photo_scroll_frame = tk.Frame(photo_tab, bg=BG_CARD)
        photo_scroll_frame.pack(fill="both", expand=True)
        self.hist_photo_canvas = tk.Canvas(photo_scroll_frame, bg=BG_CARD, highlightthickness=0)
        hist_photo_scroll = ttk.Scrollbar(photo_scroll_frame, orient="vertical", command=self.hist_photo_canvas.yview)
        self.hist_photo_canvas.configure(yscrollcommand=hist_photo_scroll.set)
        hist_photo_scroll.pack(side="right", fill="y")
        self.hist_photo_canvas.pack(side="left", fill="both", expand=True)
        self.hist_photo_images = []

        # Populate grow info header if a grow is active
        if self._active_grow:
            self._on_sidebar_grow_select(None)

    def _show_timelapse_view(self, auto_load=True):
        if self._current_view == "timelapse":
            if auto_load:
                sel = self.sidebar_tl_list.curselection()
                if sel:
                    self._on_sidebar_tl_select(None)
            return
        self._clear_content()
        self._current_view = "timelapse"
        container = self.content_frame
        pad = {"padx": 8, "pady": 4}

        # -- Folder row --
        ff = ttk.Frame(container)
        ff.pack(fill="x", **pad)
        ttk.Label(ff, text="Folder:", font=("Segoe UI", 9, "bold")).pack(side="left")
        self.tl_folder_var = tk.StringVar()
        self.tl_folder = tk.Entry(ff, font=("Consolas", 9), textvariable=self.tl_folder_var, bg=BG_INPUT, fg=FG, insertbackground=FG)
        self.tl_folder.pack(side="left", fill="x", expand=True, padx=(4, 0))
        ttk.Button(ff, text="Browse...", command=self._tl_browse_folder).pack(side="left", padx=(4, 0))
        ttk.Button(ff, text="Sync from Pi", command=self._tl_sync_from_pi).pack(side="left", padx=(4, 0))
        ttk.Button(ff, text="Delete Timeline", command=self._delete_tl_grow).pack(side="left", padx=(4, 0))

        # -- Playback controls --
        sf = ttk.Frame(container)
        sf.pack(fill="x", **pad)
        ttk.Button(sf, text="Play", command=self._tl_play).pack(side="left")
        ttk.Button(sf, text="Select All", command=self._tl_select_all).pack(side="left", padx=(12, 0))
        ttk.Label(sf, text="Speed (ms):").pack(side="left", padx=(20, 0))
        self.tl_speed = tk.Entry(sf, font=("Consolas", 9), width=6, bg=BG_INPUT, fg=FG, insertbackground=FG)
        self.tl_speed.insert(0, "500")
        self.tl_speed.pack(side="left", padx=(4, 0))

        # -- Split: dates list + photo grid --
        split = ttk.Frame(container)
        split.pack(fill="both", expand=True, **pad)

        left = ttk.Frame(split)
        left.pack(side="left", fill="y", padx=(0, 8))
        tl_date_scroll = ttk.Scrollbar(left, orient="vertical")
        self.tl_date_list = tk.Listbox(
            left, width=16, bg=BG_INPUT, fg=FG, selectbackground="#1f3a5f",
            selectforeground="white", font=("Consolas", 9), relief="flat", activestyle="none",
            selectmode="extended", yscrollcommand=tl_date_scroll.set,
        )
        tl_date_scroll.config(command=self.tl_date_list.yview)
        tl_date_scroll.pack(side="right", fill="y")
        self.tl_date_list.pack(side="left", fill="both", expand=True)
        self.tl_date_list.bind("<<ListboxSelect>>", self._tl_on_date_select)

        right = ttk.Frame(split)
        right.pack(side="left", fill="both", expand=True)
        self.tl_canvas = tk.Canvas(right, bg=BG_CARD, highlightthickness=0)
        self.tl_scroll = ttk.Scrollbar(right, orient="vertical", command=self.tl_canvas.yview)
        self.tl_canvas.configure(yscrollcommand=self.tl_scroll.set)
        self.tl_scroll.pack(side="right", fill="y")
        self.tl_canvas.pack(side="left", fill="both", expand=True)
        self.tl_grid_frame = ttk.Frame(self.tl_canvas)
        self.tl_canvas_window = self.tl_canvas.create_window((0, 0), window=self.tl_grid_frame, anchor="nw")
        self.tl_canvas.bind("<Configure>", lambda e: self._tl_on_canvas_configure())
        self.tl_canvas.bind("<MouseWheel>", lambda e: self._tl_on_canvas_configure())
        self.tl_canvas.bind("<Button-4>", lambda e: self._tl_on_canvas_configure())
        self.tl_canvas.bind("<Button-5>", lambda e: self._tl_on_canvas_configure())
        self.tl_scroll.config(command=lambda *a: (self.tl_canvas.yview(*a), self._tl_on_canvas_configure()))
        self.tl_photos = []
        self.tl_photo_items = []

        self._refresh_sidebar_tl()
        self._refresh_timelapse_dates()

        if auto_load and self._sidebar_tl_items:
            local_dir = os.path.join(self.timelapse_base, self._sidebar_tl_items[0])
            os.makedirs(local_dir, exist_ok=True)
            self.tl_folder_var.set(local_dir)
            self._tl_load_folder()

    # ----------------------------------------------------------- Pending entries
    def _load_drafts(self):
        drafts = []
        try:
            names = os.listdir(PENDING_DIR)
        except OSError:
            return drafts
        for name in names:
            path = os.path.join(PENDING_DIR, name, "draft.json")
            try:
                with open(path) as f:
                    draft = json.load(f)
                draft["id"] = name
                drafts.append(draft)
            except (OSError, ValueError, TypeError):
                continue
        return sorted(drafts, key=lambda d: d.get("created", ""), reverse=True)

    def _refresh_sidebar_pending(self):
        drafts = self._load_drafts()
        if not hasattr(self, "sidebar_pending_list"):
            return
        self.sidebar_pending_list.delete(0, "end")
        self._sidebar_pending_items = {}
        for i, d in enumerate(drafts):
            plant = f"{d.get('plant_name', '?')} #{d.get('grow_num', '?')}".strip()
            date = (d.get("date_observed") or "")[:10]
            flag = "! " if d.get("error") else ""
            self.sidebar_pending_list.insert("end", f" {flag}{plant}  {date}")
            self._sidebar_pending_items[i] = d

    def _selected_pending(self):
        sel = self.sidebar_pending_list.curselection()
        if not sel and self.sidebar_pending_list.size() == 1:
            # Convenience: Retry right after a failure, before anything is
            # clicked in the list.
            self.sidebar_pending_list.selection_set(0)
            sel = (0,)
        if not sel:
            return None
        return self._sidebar_pending_items.get(sel[0])

    def _delete_draft(self, draft_id):
        if not draft_id:
            return
        try:
            shutil.rmtree(os.path.join(PENDING_DIR, os.path.basename(draft_id)))
        except OSError:
            pass
        self._refresh_sidebar_pending()

    def _collect_form_data(self, form, gn, model=None, draft_id=None):
        """Snapshot the form on the UI thread so it can be saved/resend later."""
        def date_of(widget):
            value = widget.get().strip()
            return "" if value in ("", "YYYY-MM-DD") else value
        return {
            "plant_name": form.plant_var.get().strip(),
            "grow_num": str(gn) if gn else "",
            "new_grow": bool(getattr(form, "new_grow", False)),
            "model": model or form.model_var.get(),
            "date_planted": date_of(form.date_planted),
            "date_popped": date_of(form.date_popped),
            "date_observed": date_of(form.date_observed),
            "date_flipped": date_of(form.date_flipped),
            "light_on": form.light_on.get().strip(),
            "light_off": form.light_off.get().strip(),
            "dli": form.dli_manual.get().strip(),
            "photos": list(form.image_paths),
            "csv_path": form.csv_path,
            "nutrient_rows": [
                {"name": r["name_var"].get().strip(), "strength": r["strength_var"].get().strip()}
                for r in form.nutrient_rows
            ],
            "nutrient_litres": form.nutrient_litres.get().strip(),
            "ph": form.ph_entry.get().strip(),
            "ec": form.ec_entry.get().strip(),
            "note": form.notes.get("1.0", "end").strip(),
            "draft_id": draft_id or getattr(form, "draft_id", None) or "",
        }

    def _save_draft(self, data, error=""):
        """Persist an analysis snapshot with copies of its photos and CSV."""
        draft_id = data.get("draft_id") or datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        base = os.path.join(PENDING_DIR, os.path.basename(draft_id))
        shutil.rmtree(base, ignore_errors=True)
        photos_dir = os.path.join(base, "photos")
        os.makedirs(photos_dir, exist_ok=True)
        saved_photos = []
        for i, p in enumerate(data.get("photos", [])):
            if not p or not os.path.isfile(p):
                continue
            ext = os.path.splitext(p)[1].lower() or ".jpg"
            dst = os.path.join(photos_dir, f"{i:02d}{ext}")
            try:
                shutil.copy2(p, dst)
                saved_photos.append(dst)
            except OSError:
                pass
        saved_csv = ""
        csv_src = data.get("csv_path")
        if csv_src and os.path.isfile(csv_src):
            saved_csv = os.path.join(base, "sensor.csv")
            try:
                shutil.copy2(csv_src, saved_csv)
            except OSError:
                saved_csv = ""
        record = {k: v for k, v in data.items() if k not in ("photos", "csv_path", "draft_id")}
        record.update({
            "id": os.path.basename(draft_id),
            "created": datetime.now().isoformat(timespec="seconds"),
            "photos": saved_photos,
            "csv_path": saved_csv,
            "error": error,
        })
        with open(os.path.join(base, "draft.json"), "w") as f:
            json.dump(record, f, indent=2)
        self._refresh_sidebar_pending()
        return record["id"]

    def _retry_pending(self, event=None):
        draft = self._selected_pending()
        if not draft:
            messagebox.showinfo("Pending", "Select an entry in the PENDING list first.")
            return
        self._open_draft(draft, auto_analyze=True)

    def _edit_pending(self, event=None):
        draft = self._selected_pending()
        if not draft:
            messagebox.showinfo("Pending", "Select an entry in the PENDING list first.")
            return
        self._open_draft(draft, auto_analyze=False)

    def _delete_pending(self):
        draft = self._selected_pending()
        if not draft:
            messagebox.showinfo("Pending", "Select an entry in the PENDING list first.")
            return
        plant = f"{draft.get('plant_name', '?')} #{draft.get('grow_num', '?')}"
        if messagebox.askyesno(
            "Discard Pending Entry",
            f"Discard the queued entry for {plant} ({draft.get('date_observed', '')[:10]})?\n"
            "Its photos and CSV copy will be deleted too.",
        ):
            self._delete_draft(draft["id"])

    def _open_draft(self, draft, auto_analyze=False):
        self._show_entry_form(
            grow_num=draft.get("grow_num"),
            plant_name=draft.get("plant_name"),
            new_grow=bool(draft.get("new_grow")),
            draft=draft,
            auto_analyze=auto_analyze,
        )

    def _show_entry_form(self, grow_num=None, plant_name=None, new_grow=False,
                         draft=None, auto_analyze=False):
        self._clear_content()
        self._current_view = "entry_form"
        container = self.content_frame

        canvas = tk.Canvas(container, bg=BG, highlightthickness=0)
        vscroll = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vscroll.set)
        vscroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        form = ttk.Frame(canvas)
        canvas.create_window((0, 0), window=form, anchor="nw")
        form.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        pad = {"padx": 6, "pady": 3}

        form.image_paths = list(draft.get("photos", [])) if draft else []
        form.csv_path = None
        form.csv_stats = None
        form.csv_fieldnames = None
        form.csv_raw_rows = None
        if draft and draft.get("csv_path") and os.path.isfile(draft["csv_path"]):
            try:
                form.csv_stats, form.csv_fieldnames, form.csv_raw_rows = parse_csv(draft["csv_path"])
                form.csv_path = draft["csv_path"]
            except Exception:
                pass
        form.new_grow = bool(draft.get("new_grow")) if draft else bool(new_grow)
        form.draft_id = draft.get("id") if draft else None
        form.snapshot = None
        form.nutrient_rows = []
        form.thumb_photos = []
        form.thumb_items = []

        # -- Back button + header --
        hdr = ttk.Frame(form)
        hdr.pack(fill="x", **pad)
        ttk.Button(hdr, text="< Back", command=self._show_log_view).pack(side="left")
        if draft:
            hdr_text = f"  Retry Entry -- {plant_name or 'Grow'} #{grow_num}"
        elif new_grow:
            hdr_text = f"  New Grow -- #{grow_num}" if grow_num else "  New Grow"
        elif grow_num:
            hdr_text = f"  New Entry -- {plant_name or 'Grow'} #{grow_num}"
        else:
            hdr_text = "  New Entry"
        ttk.Label(hdr, text=hdr_text, style="Header.TLabel").pack(side="left", padx=(12, 0))

        # -- Plant info --
        info = ttk.Frame(form)
        info.pack(fill="x", **pad)
        ttk.Label(info, text="Plant:", font=("Segoe UI", 9, "bold")).pack(side="left")
        plant_names = self._load_plant_names()
        form.plant_var = tk.StringVar(value=plant_name or "")
        # An entry always belongs to the grow selected in the sidebar; only a
        # brand-new grow lets you type a plant name. The grow number is a
        # database-style id, assigned automatically and never edited by hand.
        locked_grow = bool(grow_num and plant_name and not form.new_grow)
        if locked_grow:
            tk.Label(info, text=f" {plant_name} ", font=("Segoe UI", 9), bg=BG_INPUT, fg=FG,
                     padx=2, pady=1).pack(side="left", padx=(4, 4))
        else:
            ttk.Combobox(info, textvariable=form.plant_var, width=18, values=plant_names).pack(side="left", padx=(4, 4))
        ttk.Label(info, text="#", font=("Segoe UI", 9, "bold")).pack(side="left")
        form.grow_num_var = tk.StringVar(value=str(grow_num) if grow_num else "")
        tk.Label(info, text=f" {form.grow_num_var.get() or '-'} ", font=("Consolas", 9, "bold"),
                 bg=BG_INPUT, fg=FG, padx=2, pady=1).pack(side="left", padx=(2, 4))
        if form.new_grow:
            ttk.Label(info, text="(auto-numbered)", style="Sub.TLabel").pack(side="left", padx=(0, 8))
        ttk.Label(info, text="Planted:", font=("Segoe UI", 9, "bold")).pack(side="left")
        form.date_planted = tk.Entry(info, font=("Consolas", 9), width=10, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.date_planted.pack(side="left", padx=(4, 12))
        form.date_planted.insert(0, "YYYY-MM-DD")
        ttk.Label(info, text="Popped:", font=("Segoe UI", 9, "bold")).pack(side="left")
        form.date_popped = tk.Entry(info, font=("Consolas", 9), width=10, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.date_popped.pack(side="left", padx=(4, 0))
        form.date_popped.insert(0, "YYYY-MM-DD")
        ttk.Label(info, text="Observed:", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(12, 0))
        form.date_observed = tk.Entry(info, font=("Consolas", 9), width=10, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.date_observed.pack(side="left", padx=(4, 0))
        form.date_observed.insert(0, datetime.now().strftime("%Y-%m-%d"))

        # -- Flower flip date (18/6 -> 12/12); tells the AI the growth stage --
        info2 = ttk.Frame(form)
        info2.pack(fill="x", **pad)
        ttk.Label(info2, text="Flipped to 12/12:", font=("Segoe UI", 9, "bold")).pack(side="left")
        form.date_flipped = tk.Entry(info2, font=("Consolas", 9), width=10, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.date_flipped.pack(side="left", padx=(4, 12))
        form.date_flipped.insert(0, "YYYY-MM-DD")
        ttk.Label(info2, text="(light flip date — lets the AI tell veg from flower)",
                  style="Sub.TLabel").pack(side="left")

        # -- Pre-fill from last entry of this exact grow --
        # Match the full "Plant #N" label, not just the number: two different
        # plants can share a number, and a brand-new grow must start blank.
        entries = load_history(DEFAULT_HISTORY).get("analyses", [])
        light_on = light_off = dli = notes = ph = ec = litres = ""
        gn = str(grow_num).strip() if grow_num else form.grow_num_var.get().strip()
        target = f"{plant_name.strip()} #{gn}".strip() if (plant_name and plant_name.strip() and gn) else ""
        if draft:
            # Restore exactly what was queued, not the grow's newest entry.
            for key, widget in (
                ("date_planted", form.date_planted), ("date_popped", form.date_popped),
                ("date_observed", form.date_observed), ("date_flipped", form.date_flipped),
                ("light_on", None), ("light_off", None), ("dli", None),
            ):
                value = draft.get(key, "")
                if not value:
                    continue
                if widget is not None:
                    widget.delete(0, "end")
                    widget.insert(0, value)
                elif key == "light_on":
                    light_on = value
                elif key == "light_off":
                    light_off = value
                elif key == "dli":
                    dli = value
            notes = draft.get("note", "")
            ph = draft.get("ph", "")
            ec = draft.get("ec", "")
            litres = draft.get("nutrient_litres", "")
        elif target:
            for e in reversed(entries):
                raw = e.get("plant", "")
                if raw == target:
                    if e.get("date_planted"):
                        form.date_planted.delete(0, "end")
                        form.date_planted.insert(0, e["date_planted"])
                    if e.get("date_popped"):
                        form.date_popped.delete(0, "end")
                        form.date_popped.insert(0, e["date_popped"])
                    if e.get("date_flipped"):
                        form.date_flipped.delete(0, "end")
                        form.date_flipped.insert(0, e["date_flipped"])
                    lighting = e.get("lighting", {})
                    nutrient = e.get("nutrients", {})
                    notes = e.get("note", "")
                    ph = nutrient.get("ph", "")
                    ec = nutrient.get("ec", "")
                    litres = nutrient.get("reservoir_litres", "")
                    light_on = lighting.get("light_on", "")
                    light_off = lighting.get("light_off", "")
                    dli = lighting.get("dli", "")
                    break

        # -- Model / Pi --
        model_row = ttk.Frame(form)
        model_row.pack(fill="x", **pad)
        ttk.Label(model_row, text="Model:", font=("Segoe UI", 9, "bold")).pack(side="left")
        form.model_var = tk.StringVar(value=(draft or {}).get("model") or "gemini-flash-lite-latest")
        # Ordered by probe result (Dec 4 2026): working models first, then others.
        # The dropdown is editable, so you can type any model ID.
        model_values = [
            "gemini-flash-lite-latest",
            "gemini-3.5-flash",
            "gemini-flash-latest",
            "gemini-3.6-flash",
            "gemini-3.7-flash",
            "gemini-3.1-flash-lite",
        ]
        # Keep any model already on this draft/form selectable.
        current_model = form.model_var.get().strip()
        if current_model and current_model not in model_values:
            model_values.insert(0, current_model)
        form.model_values = model_values
        ttk.Combobox(model_row, textvariable=form.model_var, width=24,
            values=model_values).pack(side="left", padx=(4, 12))

        # -- Photos --
        ttk.Label(form, text="Photos", style="Header.TLabel").pack(anchor="w", **pad)
        pf = ttk.Frame(form)
        pf.pack(fill="x", **pad)
        def browse_photos():
            paths = filedialog.askopenfilenames(filetypes=[("Images", "*.jpg *.jpeg *.png *.webp")])
            if paths:
                form.image_paths.extend(paths)
                refresh_thumbs()
        ttk.Button(pf, text="Add Photos...", command=browse_photos).pack(side="left")

        def browse_timelapse_photos():
            base = os.path.expanduser("~/plant-monitor/data/photos/timelapse")
            initial = base
            plant = (form.plant_var.get() or "").strip()
            if plant:
                num = (form.grow_num_var.get() or "").strip()
                cand = os.path.join(base, f"{plant}_{num}".replace(" ", "_"))
                if os.path.isdir(cand):
                    initial = cand
            obs = (form.date_observed.get() or "").strip()
            if obs and obs != "YYYY-MM-DD":
                cand = os.path.join(initial, obs)
                if os.path.isdir(cand):
                    initial = cand
            paths = filedialog.askopenfilenames(
                title="Pick timelapse photo(s)",
                initialdir=initial,
                filetypes=[("Images", "*.jpg *.jpeg *.png")],
            )
            if paths:
                form.image_paths.extend(paths)
                refresh_thumbs()
        ttk.Button(pf, text="From Timelapse...", command=browse_timelapse_photos).pack(side="left", padx=(4, 0))

        def clear_photos():
            form.image_paths.clear()
            refresh_thumbs()
            form.photo_label.config(text="No photos selected")
        ttk.Button(pf, text="Clear", command=clear_photos).pack(side="left", padx=(4, 0))
        form.photo_label = ttk.Label(pf, text="No photos selected", style="Sub.TLabel")
        form.photo_label.pack(side="left", padx=(8, 0))

        thumb_outer = ttk.Frame(form)
        thumb_outer.pack(fill="x", **pad)
        form.thumb_canvas = tk.Canvas(thumb_outer, height=160, bg=BG_CARD, highlightthickness=0)
        form.thumb_scroll = ttk.Scrollbar(thumb_outer, orient="horizontal", command=form.thumb_canvas.xview)
        form.thumb_canvas.configure(xscrollcommand=form.thumb_scroll.set)
        form.thumb_scroll.pack(side="bottom", fill="x")
        form.thumb_canvas.pack(side="top", fill="x")
        form.thumb_frame = ttk.Frame(form.thumb_canvas)
        form.thumb_canvas_window = form.thumb_canvas.create_window((0, 0), window=form.thumb_frame, anchor="nw")
        form.thumb_canvas.bind("<Configure>", lambda e: form.thumb_canvas.itemconfig(form.thumb_canvas_window, height=155))

        def refresh_thumbs():
            for w in form.thumb_frame.winfo_children():
                w.destroy()
            form.thumb_photos.clear()
            form.thumb_items.clear()
            form.photo_label.config(text=f"{len(form.image_paths)} photo(s)")
            for idx, p in enumerate(form.image_paths):
                try:
                    img = Image.open(p)
                    img.thumbnail((150, 150), Image.LANCZOS)
                    photo = ImageTk.PhotoImage(img)
                    form.thumb_photos.append(photo)
                    f = tk.Frame(form.thumb_frame, bg=BG_CARD, bd=1, relief="solid")
                    f.pack(side="left", padx=2, pady=2)
                    lbl = tk.Label(f, image=photo, bg=BG_CARD)
                    lbl.pack()
                    lbl.bind("<Button-3>", lambda e, i=idx: _rotate_thumb(i))
                    form.thumb_items.append(f)
                except Exception:
                    pass

        def _rotate_thumb(idx):
            if idx >= len(form.image_paths):
                return
            path = form.image_paths[idx]
            try:
                img = Image.open(path)
                img = img.rotate(-90, expand=True)
                img.save(path)
                refresh_thumbs()
            except Exception as e:
                messagebox.showerror("Rotate Failed", str(e))

        # -- CSV --
        ttk.Label(form, text="Sensor CSV", style="Header.TLabel").pack(anchor="w", **pad)
        cf = ttk.Frame(form)
        cf.pack(fill="x", **pad)
        def browse_csv():
            path = filedialog.askopenfilename(initialdir=os.path.expanduser("~/Downloads"),
                                              filetypes=[("CSV", "*.csv")])
            if path:
                try:
                    stats, fieldnames, raw_rows = parse_csv(path)
                    form.csv_path = path
                    form.csv_stats = stats
                    form.csv_fieldnames = fieldnames
                    form.csv_raw_rows = raw_rows
                    n = len(raw_rows)
                    form.csv_label.config(text=f"{os.path.basename(path)} ({n} rows)")
                except Exception as e:
                    form.csv_label.config(text=f"Error: {e}")
        def clear_csv():
            form.csv_path = None
            form.csv_stats = None
            form.csv_fieldnames = None
            form.csv_raw_rows = None
            form.csv_label.config(text="No CSV selected")
        ttk.Button(cf, text="Select CSV...", command=browse_csv).pack(side="left")
        ttk.Button(cf, text="Clear", command=clear_csv).pack(side="left", padx=(4, 0))
        form.csv_label = ttk.Label(cf, text="No CSV selected", style="Sub.TLabel")
        form.csv_label.pack(side="left", padx=(8, 0))
        if form.csv_path:
            form.csv_label.config(text=f"{os.path.basename(form.csv_path)} ({len(form.csv_raw_rows or [])} rows)")

        # -- Lighting / DLI --
        ttk.Label(form, text="Lighting / DLI", style="Header.TLabel").pack(anchor="w", **pad)
        lf = ttk.Frame(form)
        lf.pack(fill="x", **pad)
        ttk.Label(lf, text="On:").grid(row=0, column=0, sticky="w")
        form.light_on = tk.Entry(lf, font=("Consolas", 9), width=7, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.light_on.grid(row=0, column=1, padx=(4, 10))
        ttk.Label(lf, text="Off:").grid(row=0, column=2, sticky="w")
        form.light_off = tk.Entry(lf, font=("Consolas", 9), width=7, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.light_off.grid(row=0, column=3, padx=(4, 10))
        ttk.Label(lf, text="DLI:").grid(row=0, column=4, sticky="w")
        form.dli_manual = tk.Entry(lf, font=("Consolas", 9), width=7, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.dli_manual.grid(row=0, column=5, padx=(4, 10))

        if light_on:
            form.light_on.insert(0, light_on)
        if light_off:
            form.light_off.insert(0, light_off)
        if dli:
            form.dli_manual.insert(0, str(dli))

        # -- Nutrients / pH / EC --
        ttk.Label(form, text="Nutrients / pH / EC", style="Header.TLabel").pack(anchor="w", **pad)
        nf = ttk.Frame(form)
        nf.pack(fill="x", **pad)
        nl = ttk.Frame(nf)
        nl.pack(fill="x")
        ttk.Label(nl, text="Mix:", font=("Segoe UI", 9, "bold")).pack(side="left")
        form.nutrient_rows_frame = ttk.Frame(nl)
        form.nutrient_rows_frame.pack(side="left", padx=(4, 0))

        def add_nutrient_row(name="", strength=""):
            row_frame = tk.Frame(form.nutrient_rows_frame)
            row_frame.pack(side="left", padx=(0, 4))
            name_var = tk.StringVar(value=name)
            strength_var = tk.StringVar(value=strength)
            tk.Entry(row_frame, font=("Consolas", 8), width=12, textvariable=name_var, bg=BG_INPUT, fg=FG, insertbackground=FG).pack(side="left")
            tk.Entry(row_frame, font=("Consolas", 8), width=5, textvariable=strength_var, bg=BG_INPUT, fg=FG, insertbackground=FG).pack(side="left", padx=(1, 0))
            ttk.Label(row_frame, text="ml/L", style="Sub.TLabel").pack(side="left")
            def remove(r=row_frame):
                for row in form.nutrient_rows:
                    if row["frame"] is r:
                        form.nutrient_rows.remove(row)
                        break
                r.destroy()
            ttk.Button(row_frame, text="x", command=remove, width=2).pack(side="left", padx=(1, 0))
            form.nutrient_rows.append({"frame": row_frame, "name_var": name_var, "strength_var": strength_var})

        ttk.Button(nl, text="+", command=add_nutrient_row, width=3).pack(side="left", padx=(4, 0))

        rf = ttk.Frame(nf)
        rf.pack(fill="x", pady=(3, 0))
        ttk.Label(rf, text="Reservoir (L):").pack(side="left")
        form.nutrient_litres = tk.Entry(rf, font=("Consolas", 9), width=6, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.nutrient_litres.pack(side="left", padx=(4, 10))
        ttk.Label(rf, text="pH:").pack(side="left")
        form.ph_entry = tk.Entry(rf, font=("Consolas", 9), width=6, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.ph_entry.pack(side="left", padx=(4, 10))
        ttk.Label(rf, text="EC:").pack(side="left")
        form.ec_entry = tk.Entry(rf, font=("Consolas", 9), width=6, bg=BG_INPUT, fg=FG, insertbackground=FG)
        form.ec_entry.pack(side="left", padx=(4, 10))

        if litres:
            form.nutrient_litres.insert(0, str(litres))
        if ph:
            form.ph_entry.insert(0, str(ph))
        if ec:
            form.ec_entry.insert(0, str(ec))

        existing_mix = []
        if target and not draft:
            for e in reversed(entries):
                if e.get("plant") == target:
                    existing_mix = e.get("nutrients", {}).get("mix", [])
                    break
        if draft:
            for n in draft.get("nutrient_rows", []):
                add_nutrient_row(n.get("name", ""), str(n.get("strength", "")))
        else:
            for n in existing_mix:
                add_nutrient_row(n.get("name", ""), str(n.get("strength_ml_per_l", "")) if n.get("strength_ml_per_l") else "")

        # -- Notes --
        ttk.Label(form, text="Notes", style="Header.TLabel").pack(anchor="w", **pad)
        form.notes = tk.Text(form, wrap="word", bg=BG_INPUT, fg=FG, insertbackground=FG,
            relief="flat", font=("Segoe UI", 9), padx=6, pady=4, height=3)
        form.notes.pack(fill="x", **pad)
        if notes:
            form.notes.insert("1.0", notes)

        # -- Results --
        ttk.Label(form, text="Results", style="Header.TLabel").pack(anchor="w", **pad)
        form.results = scrolledtext.ScrolledText(form, height=8, wrap="word", state="disabled",
            bg=BG_INPUT, fg=FG, insertbackground=FG, relief="flat", font=("Consolas", 9), padx=6, pady=4)
        form.results.pack(fill="both", expand=True, **pad)

        def set_results(text):
            form.results.config(state="normal")
            form.results.delete("1.0", "end")
            form.results.insert("1.0", text)
            form.results.config(state="disabled")

        # -- Analyze / save-for-later buttons --
        def save_for_later():
            data = self._collect_form_data(form, gn)
            form.draft_id = self._save_draft(data)
            form.snapshot = data
            messagebox.showinfo(
                "Saved",
                f"Entry saved to PENDING as {form.draft_id}.\n"
                "Retry it from the sidebar when the model is available.",
                parent=self.root,
            )

        def do_analyze():
            if not form.plant_var.get().strip():
                messagebox.showwarning("Missing Plant", "Enter a plant name first.")
                return
            api_key = os.environ.get("GEMINI_API_KEY", "").strip()
            if not api_key:
                messagebox.showwarning("No API Key", "Set GEMINI_API_KEY environment variable.")
                return
            # Snapshot on the UI thread: the worker can't safely read widgets,
            # and we need these values if the request fails and gets queued.
            form.snapshot = self._collect_form_data(form, gn)
            analyze_btn.config(state="disabled", text="Analyzing...")
            threading.Thread(target=lambda: _run_in_thread(), daemon=True).start()

        def _run_in_thread():
            try:
                api_key = os.environ.get("GEMINI_API_KEY", "").strip()
                client = genai.Client(api_key=api_key)
                model_name = form.model_var.get()
                plant = f"{form.plant_var.get().strip()} #{gn}"
                lighting = {
                    "light_on": form.light_on.get().strip(),
                    "light_off": form.light_off.get().strip(),
                }
                try:
                    on_t = self._parse_time(lighting["light_on"])
                    off_t = self._parse_time(lighting["light_off"])
                    if on_t and off_t:
                        hours = (off_t - on_t).seconds / 3600
                        if hours < 0:
                            hours += 24
                        lighting["photoperiod_hours"] = round(hours, 1)
                except Exception:
                    pass
                dli_str = form.dli_manual.get().strip()
                if dli_str:
                    lighting["dli"] = float(dli_str)
                elif lighting.get("photoperiod_hours"):
                    lighting["dli"] = round(lighting["photoperiod_hours"] * 1000 * 0.0036, 1)

                nutrients = {"mix": []}
                for r in form.nutrient_rows:
                    name = r["name_var"].get().strip()
                    strength = r["strength_var"].get().strip()
                    if name:
                        n = {"name": name}
                        if strength:
                            n["strength_ml_per_l"] = float(strength)
                        nutrients["mix"].append(n)
                litres = form.nutrient_litres.get().strip()
                if litres:
                    nutrients["reservoir_litres"] = float(litres)
                ph = form.ph_entry.get().strip()
                if ph:
                    nutrients["ph"] = float(ph)
                ec = form.ec_entry.get().strip()
                if ec:
                    nutrients["ec"] = float(ec)

                note = form.notes.get("1.0", "end").strip()
                date_planted = form.date_planted.get().strip()
                date_popped = form.date_popped.get().strip()
                observation_date = form.date_observed.get().strip()
                date_flipped = form.date_flipped.get().strip()

                images = []
                for p in form.image_paths:
                    with open(p, "rb") as f:
                        raw = f.read()
                    try:
                        im = Image.open(io.BytesIO(raw))
                        im = im.convert("RGB")
                        im.thumbnail((AI_IMAGE_MAX_PX, AI_IMAGE_MAX_PX), Image.LANCZOS)
                        buf = io.BytesIO()
                        im.save(buf, "JPEG", quality=AI_IMAGE_QUALITY)
                        raw = buf.getvalue()
                    except Exception:
                        pass
                    images.append(types.Part.from_bytes(data=raw, mime_type="image/jpeg"))

                history = load_history(DEFAULT_HISTORY)
                hist_text = build_history_text(history)
                csv_metrics = form.csv_stats or {}

                if csv_metrics and observation_date:
                    prev_date = None
                    for e in reversed(history.get("analyses", [])):
                        if e.get("plant") != plant:
                            continue
                        p_obs = e.get("observation_date", "")
                        if p_obs and p_obs < observation_date:
                            try:
                                prev_date = datetime.strptime(p_obs, "%Y-%m-%d")
                            except ValueError:
                                pass
                            break
                    csv_path = form.csv_path
                    if csv_path and prev_date and os.path.isfile(csv_path):
                        try:
                            end_dt = datetime.strptime(observation_date, "%Y-%m-%d") + timedelta(days=1)
                            windowed = compute_windowed_csv_stats(csv_path, prev_date, end_dt)
                            if windowed:
                                csv_metrics = windowed
                        except Exception:
                            pass

                prompt_parts = [DWC_CONTEXT]
                prompt_parts.append(f"\nPlant: {plant}")
                days_age = None
                if date_popped and date_popped != "YYYY-MM-DD":
                    try:
                        ref = datetime.strptime(observation_date, "%Y-%m-%d") if observation_date else datetime.now()
                        days_age = (ref - datetime.strptime(date_popped, "%Y-%m-%d")).days
                        prompt_parts.append(f"Age: {days_age} days ({days_age // 7} weeks) as of {observation_date}")
                    except ValueError:
                        pass
                if date_planted and date_planted != "YYYY-MM-DD":
                    prompt_parts.append(f"Planted: {date_planted}")
                if date_flipped and date_flipped != "YYYY-MM-DD":
                    try:
                        ref = datetime.strptime(observation_date, "%Y-%m-%d") if observation_date else datetime.now()
                        days_flip = (ref - datetime.strptime(date_flipped, "%Y-%m-%d")).days
                        prompt_parts.append(f"Flipped to 12/12 flowering: {date_flipped}")
                        if days_flip < 0:
                            prompt_parts.append("Growth stage: still VEGETATIVE (flip date is in the future).")
                        elif days_flip == 0:
                            prompt_parts.append("Growth stage: FLOWERING starts today (flipped today).")
                        else:
                            stage = (f"Growth stage: FLOWERING, {days_flip} days since flip "
                                     f"({days_flip // 7} weeks)")
                            if days_age is not None:
                                stage += f"; approx {max(0, days_age - days_flip)} days in veg before flip"
                            prompt_parts.append(stage + ".")
                    except ValueError:
                        pass
                elif days_age is not None:
                    prompt_parts.append("Growth stage: unknown (no flip date) — infer veg vs flower from the photos.")
                if form.image_paths:
                    prompt_parts.append("\nAnalyze the plant health from the provided photos.")
                else:
                    prompt_parts.append("\nAnalyze the plant health based on the available sensor data and notes.")
                prompt_parts.append(SCHEMA_HINT)
                if hist_text:
                    prompt_parts.append(f"\nRecent history:\n{hist_text}")
                if csv_metrics:
                    prompt_parts.append(f"\nSensor data (since last entry):")
                    for col, vals in csv_metrics.items():
                        prompt_parts.append(f"  {col}: min={vals.get('min','')} avg={vals.get('avg','')} max={vals.get('max','')} trend={vals.get('trend','')}")
                if lighting:
                    prompt_parts.append(f"\nLighting: on={lighting.get('light_on','')} off={lighting.get('light_off','')} photoperiod={lighting.get('photoperiod_hours','')}h DLI={lighting.get('dli','')}")
                if nutrients.get("mix"):
                    prompt_parts.append(f"\nNutrients: {', '.join(n['name'] + (' ' + str(n.get('strength_ml_per_L','')) + 'ml/L' if n.get('strength_ml_per_L') else '') for n in nutrients['mix'])}")
                if nutrients.get("ph"):
                    prompt_parts.append(f"\npH: {nutrients['ph']}")
                if nutrients.get("ec"):
                    prompt_parts.append(f"EC: {nutrients['ec']}")
                if nutrients.get("reservoir_litres"):
                    prompt_parts.append(f"Reservoir: {nutrients['reservoir_litres']}L")
                if note:
                    prompt_parts.append(f"\nGrower note: {note}")

                # Try the selected model first, then fall back to others on
                # transient/high-demand/quota errors so one busy model doesn't
                # block the whole entry.
                candidates = []
                for m in [model_name] + list(getattr(form, "model_values", [])):
                    m = (m or "").strip()
                    if m and m not in candidates:
                        candidates.append(m)
                response = None
                used_model = model_name
                last_err = None
                for idx, m in enumerate(candidates):
                    try:
                        self.root.after(0, self._ui_callback(form, lambda m=m: analyze_btn.config(
                            state="disabled", text=f"Analyzing ({m})..." if len(m) <= 24 else "Analyzing...")))
                    except Exception:
                        pass
                    try:
                        chat = client.chats.create(model=m)
                        response = _send_with_retry(chat, [
                            types.Part.from_text(text="\n".join(prompt_parts))] + images,
                            attempts=1, delay=2)
                        used_model = m
                        break
                    except Exception as e:
                        last_err = e
                        msg = str(e).lower()
                        fallback = _is_transient_ai_error(e) or "not found" in msg or "not supported" in msg
                        if not fallback or idx == len(candidates) - 1:
                            raise
                        continue
                if response is None:
                    raise last_err or RuntimeError("No model response")
                raw_text = response.text
                if used_model != model_name:
                    report_prefix = f"[Analyzed with fallback model: {used_model}]\n\n"
                else:
                    report_prefix = ""

                try:
                    clean = raw_text.strip()
                    if clean.startswith("```"):
                        clean = clean.split("\n", 1)[1]
                    if clean.endswith("```"):
                        clean = clean[:-3]
                    clean = clean.strip()
                    parsed = json.loads(clean)
                    score = parsed.get("health_score", "?")
                    assessment = parsed.get("overall_assessment", "")
                    issues = parsed.get("issues", [])
                    recs = parsed.get("recommendations", [])
                    report_lines = [f"HEALTH SCORE: {score}/100", "", assessment]
                    if issues:
                        report_lines.append("\nIssues:")
                        for i in issues:
                            report_lines.append(f"  [{i.get('severity','?')}] {i.get('type','')}: {i.get('description','')}")
                    if recs:
                        report_lines.append("\nRecommendations:")
                        for r in recs:
                            report_lines.append(f"  - {r}")
                    report = report_prefix + "\n".join(report_lines)
                    analysis = parsed
                except Exception:
                    report = report_prefix + raw_text
                    analysis = {"raw_text": raw_text}

                # Persist photos to a stable location. Draft photos live inside
                # PENDING_DIR and are deleted after a successful retry, so copy
                # them before the draft folder is removed.
                saved_photo_paths = []
                photo_store = os.path.join(ENTRY_PHOTOS_DIR, datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
                for src in (form.image_paths or []):
                    if not src or not os.path.isfile(src):
                        continue
                    try:
                        src_real = os.path.realpath(src)
                        pending_real = os.path.realpath(PENDING_DIR)
                        if src_real.startswith(pending_real + os.sep):
                            os.makedirs(photo_store, exist_ok=True)
                            ext = os.path.splitext(src)[1].lower() or ".jpg"
                            dst = os.path.join(photo_store, f"{len(saved_photo_paths):02d}{ext}")
                            shutil.copy2(src, dst)
                            saved_photo_paths.append(dst)
                        else:
                            saved_photo_paths.append(src)
                    except OSError:
                        saved_photo_paths.append(src)

                entry = {
                    "timestamp": datetime.now().isoformat(),
                    "observation_date": observation_date if observation_date else datetime.now().strftime("%Y-%m-%d"),
                    "type": "analysis",
                    "plant": plant,
                    "date_planted": date_planted if date_planted != "YYYY-MM-DD" else "",
                    "date_popped": date_popped if date_popped != "YYYY-MM-DD" else "",
                    "date_flipped": date_flipped if date_flipped != "YYYY-MM-DD" else "",
                    "photo_paths": [os.path.basename(p) for p in saved_photo_paths],
                    "photo_full_paths": list(saved_photo_paths),
                    "csv_path": form.csv_path,
                    "csv_metrics": {k: {kk: vv for kk, vv in v.items() if kk != "values"} for k, v in (csv_metrics or {}).items()},
                    "lighting": lighting,
                    "nutrients": nutrients,
                    "note": note,
                    "analysis": analysis,
                }
                history["analyses"].append(entry)
                save_history(DEFAULT_HISTORY, history)
                if form.plant_var.get().strip():
                    self._save_plant_names(form.plant_var.get().strip())
                try:
                    self._remember_grow_number(int(gn))
                except (TypeError, ValueError):
                    pass

                if getattr(form, "draft_id", None):
                    self._delete_draft(form.draft_id)
                    form.draft_id = None
                self.root.after(0, self._ui_callback(form, lambda: set_results(report)))
                self.root.after(0, self._on_analysis_done)
            except Exception as e:
                # Python clears `e` when the except block exits, so copy the
                # message before the deferred callback runs.
                err_text = _friendly_ai_error(e)
                def _queue_failure():
                    err = err_text
                    snapshot = dict(getattr(form, "snapshot", None) or {})
                    snapshot["draft_id"] = getattr(form, "draft_id", None) or ""
                    did = self._save_draft(snapshot, error=err)
                    form.draft_id = did
                    self.root.after(0, self._ui_callback(form, lambda: set_results(
                        f"{err}\n\nSaved to PENDING as {did}.\n"
                        "Retry it from the sidebar when the model is available.")))
                    self._on_analysis_done()
                self.root.after(0, _queue_failure)

        def _on_analysis_done():
            # The form may have been closed while the API call was in flight;
            # the sidebar still needs refreshing either way.
            if self.root.winfo_exists():
                try:
                    if analyze_btn.winfo_exists():
                        analyze_btn.config(state="normal", text="Analyze")
                except tk.TclError:
                    pass
            self._refresh_sidebar_grows()
            self._refresh_sidebar_pending()
            self._refresh_sidebar_tl()

        self._on_analysis_done = _on_analysis_done

        btn_row = ttk.Frame(form)
        btn_row.pack(pady=6)
        analyze_btn = ttk.Button(btn_row, text="Analyze", style="Big.TButton", command=do_analyze)
        analyze_btn.pack(side="left")
        ttk.Button(btn_row, text="Save for Later", command=save_for_later).pack(side="left", padx=(8, 0))
        if draft and draft.get("error"):
            ttk.Label(form, text=f"Last error: {draft['error'].splitlines()[0]}",
                      style="Sub.TLabel").pack(anchor="w", padx=6)

        if auto_analyze and draft:
            self.root.after(150, do_analyze)

    def _ui_callback(self, widget, fn):
        """Run a queued UI callback only while its widget still exists.

        API calls run on worker threads. If the user hits Back or switches
        views before a call finishes, _clear_content() destroys the form; a
        pending root.after() callback would then raise TclError.
        """
        def wrapped():
            if not self.root.winfo_exists():
                return
            try:
                if not widget.winfo_exists():
                    return
            except tk.TclError:
                return
            try:
                fn()
            except tk.TclError:
                # Destroyed between the check and the update - ignore.
                pass
        return wrapped

    # ----------------------------------------------------------- Sidebar
    def _on_sidebar_grow_select(self, event):
        sel = self.sidebar_grow_list.curselection()
        if not sel:
            return
        idx = sel[0]
        grow_info = self._sidebar_grow_items.get(idx)
        if not grow_info:
            return
        self._active_grow = grow_info

        if self._current_view != "log":
            self._show_log_view()

        # _refresh_history() rebuilds the detail pane for the active grow,
        # so don't render it a second time here.
        self._refresh_history()

    def _on_sidebar_tl_select(self, event):
        sel = self.sidebar_tl_list.curselection()
        if not sel:
            return
        idx = sel[0]
        grow_info = self._sidebar_tl_items.get(idx)
        if not grow_info:
            return

        if self._current_view != "timelapse":
            self._show_timelapse_view()

        local_dir = os.path.join(self.timelapse_base, grow_info)
        os.makedirs(local_dir, exist_ok=True)
        self.tl_folder_var.set(local_dir)
        self._tl_load_folder()

    def _show_grow_detail(self, grow_info):
        entry_indices = grow_info["entries"]
        history = load_history(DEFAULT_HISTORY)
        entries = history.get("analyses", [])

        self.hist_entry_tree.delete(*self.hist_entry_tree.get_children())
        self._entry_tree_map = {}

        indexed_entries = []
        for idx in entry_indices:
            if idx >= len(entries):
                continue
            entry = entries[idx]
            obs = entry.get("observation_date", "")
            if obs:
                try:
                    obs_dt = datetime.strptime(obs, "%Y-%m-%d")
                except ValueError:
                    obs_dt = datetime.min
            else:
                ts = entry.get("timestamp", "")
                try:
                    obs_dt = datetime.fromisoformat(ts)
                except Exception:
                    obs_dt = datetime.min
            ts_str = entry.get("timestamp", "")
            try:
                ts_dt = datetime.fromisoformat(ts_str)
            except Exception:
                ts_dt = datetime.min
            indexed_entries.append((idx, entry, obs_dt, ts_dt))

        indexed_entries.sort(key=lambda x: (x[2], x[3]), reverse=True)

        for idx, entry, obs_dt, ts_dt in indexed_entries:
            obs = entry.get("observation_date", "")
            if obs:
                try:
                    date_str = datetime.strptime(obs, "%Y-%m-%d").strftime("%d-%m-%Y")
                except ValueError:
                    date_str = obs
            else:
                ts = entry.get("timestamp", "")
                try:
                    t = datetime.fromisoformat(ts)
                    date_str = t.strftime("%d-%m-%Y %H:%M")
                except Exception:
                    date_str = ts[:16]

            etype = entry.get("type", "analysis")
            analysis = entry.get("analysis", {})
            score = str(analysis.get("health_score", "")) if analysis else ""
            note = entry.get("note", "")
            assessment = analysis.get("overall_assessment", "") if analysis else ""
            question = entry.get("question", "")

            display_note = ""
            if etype == "chat":
                display_note = question[:60] if question else "(chat)"
            elif assessment:
                display_note = assessment[:60]
            elif note:
                display_note = note[:60]

            item_id2 = self.hist_entry_tree.insert("", "end", values=(
                date_str, etype[:3], score, display_note
            ))
            self._entry_tree_map[item_id2] = idx

        self.hist_detail.config(state="normal")
        self.hist_detail.delete("1.0", "end")
        gid = f"#{grow_info['grow_num']}" if grow_info.get("grow_num") else "?"
        header = f"Grow {gid}: {grow_info['plant_name']}\n{len(entry_indices)} entries\n"
        csv_files = []
        for idx in entry_indices:
            if idx >= len(entries):
                continue
            cp = entries[idx].get("csv_path")
            if cp and cp not in csv_files and os.path.isfile(cp):
                csv_files.append(cp)
        if csv_files:
            all_vals = {}
            for cp in csv_files:
                try:
                    s, _, _ = parse_csv_cached(cp)
                except Exception:
                    continue
                for col, v in s.items():
                    if col not in all_vals:
                        all_vals[col] = []
                    all_vals[col].append(v.get("avg"))
            if all_vals:
                header += "\n=== HISTORICAL AVERAGES ===\n"
                key_cols = ["temp", "temperature", "humidity", "vpd", "ph", "ec", "co2"]
                shown = set()
                for key in key_cols:
                    for col in all_vals:
                        if key in col.lower() and col not in shown:
                            avgs = [a for a in all_vals[col] if a is not None]
                            if avgs:
                                overall = round(sum(avgs) / len(avgs), 2)
                                header += f"  {col:<14} avg={overall:>7}  ({len(avgs)} file{'s' if len(avgs) != 1 else ''})\n"
                            shown.add(col)
                            break
                for col in all_vals:
                    if col not in shown:
                        avgs = [a for a in all_vals[col] if a is not None]
                        if avgs:
                            overall = round(sum(avgs) / len(avgs), 2)
                            header += f"  {col:<14} avg={overall:>7}  ({len(avgs)} file{'s' if len(avgs) != 1 else ''})\n"
        self.hist_detail.insert("1.0", header)
        self.hist_detail.config(state="disabled")

        self.hist_photo_canvas.delete("all")
        self.hist_photo_images.clear()

    def _refresh_sidebar_grows(self):
        history = load_history(DEFAULT_HISTORY)
        entries = history.get("analyses", [])
        grows = {}
        for i, entry in enumerate(entries):
            raw = entry.get("plant", "")
            grow_num = ""
            plant_name = raw or "(unnamed)"
            if raw and " #" in raw:
                parts = raw.rsplit(" #", 1)
                plant_name = parts[0] or "(unnamed)"
                grow_num = parts[1]
            try:
                grow_int = int(grow_num)
            except (ValueError, TypeError):
                grow_int = 9999
            ts = entry.get("observation_date") or entry.get("timestamp", "")
            try:
                if entry.get("observation_date"):
                    t = datetime.strptime(ts, "%Y-%m-%d")
                else:
                    t = datetime.fromisoformat(ts)
            except Exception:
                t = datetime.min
            # Group by the full "Plant #N" label, not by the number alone.
            # Numbers are unique, but this also keeps legacy/unnamed entries
            # from silently merging into another grow.
            key = raw or f"__unnamed_{i}"
            if key not in grows:
                grows[key] = {
                    "grow_int": grow_int,
                    "grow_num": grow_num,
                    "plant_name": plant_name,
                    "entries": [],
                    "last_date": t,
                    "last_date_str": t.strftime("%d-%m-%Y") if t != datetime.min else "",
                }
            grows[key]["entries"].append(i)
            if t > grows[key]["last_date"]:
                grows[key]["last_date"] = t
                grows[key]["last_date_str"] = t.strftime("%d-%m-%Y")

        sorted_grows = sorted(
            grows.values(),
            key=lambda g: (g["grow_int"] == 9999, -g["grow_int"], g["plant_name"].lower()),
        )
        self.sidebar_grow_list.delete(0, "end")
        self._sidebar_grow_items = {}
        self._grow_tree_map = {}
        for i, g in enumerate(sorted_grows):
            gid = f"#{g['grow_num']}" if g["grow_num"] else "?"
            display = f" {gid}  {g['plant_name']}  ({len(g['entries'])})"
            self.sidebar_grow_list.insert("end", display)
            self._sidebar_grow_items[i] = g
            self._grow_tree_map[str(i)] = g

    def _timelapse_folder_names(self):
        """Folders on disk, plus expected folders for known grows."""
        names = set()
        try:
            for d in os.listdir(self.timelapse_base):
                if d != "(history)" and os.path.isdir(os.path.join(self.timelapse_base, d)):
                    names.add(d)
        except OSError:
            pass
        # Show a timelapse slot for every named grow, even before photos exist.
        for e in load_history(DEFAULT_HISTORY).get("analyses", []):
            raw = (e.get("plant") or "").strip()
            if not raw or " #" not in raw:
                continue
            plant, num = raw.rsplit(" #", 1)
            plant = plant.strip()
            num = num.strip()
            if plant and num:
                names.add(f"{plant.replace(' ', '_')}_{num}")
        return sorted(names, key=lambda n: n.lower())

    @staticmethod
    def _timelapse_display_name(folder):
        base, sep, num = folder.rpartition("_")
        if sep and num.isdigit():
            label = base.replace("_", " ").strip() or "(unnamed)"
            return f"{label} #{num}"
        return folder.replace("_", " ").strip()

    def _refresh_sidebar_tl(self):
        names = self._timelapse_folder_names()
        self.sidebar_tl_list.delete(0, "end")
        self._sidebar_tl_items = {}
        for i, folder in enumerate(names):
            local_dir = os.path.join(self.timelapse_base, folder)
            label = self._timelapse_display_name(folder)
            if not os.path.isdir(local_dir):
                label = f"{label} (new)"
            self.sidebar_tl_list.insert("end", f" {label}")
            self._sidebar_tl_items[i] = folder

    # ----------------------------------------------------------- Plant names
    def _parse_time(self, s):
        s = s.strip()
        for fmt in ("%H:%M", "%I:%M %p", "%H"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        return None

    def _load_plant_names(self):
        try:
            if os.path.isfile(self.plant_names_file):
                with open(self.plant_names_file) as f:
                    return json.load(f)
        except Exception:
            pass
        return []

    def _save_plant_names(self, name):
        names = self._load_plant_names()
        if name and name not in names:
            names.insert(0, name)
            os.makedirs(os.path.dirname(self.plant_names_file), exist_ok=True)
            with open(self.plant_names_file, "w") as f:
                json.dump(names, f)

    # ----------------------------------------------------------- Grow/Entry dialogs
    def _grow_counter(self):
        """Highest grow number ever issued (persisted so numbers are never reused)."""
        try:
            with open(self.grow_counter_file) as f:
                return int(json.load(f).get("next", 1)) - 1
        except (OSError, ValueError, TypeError):
            return 0

    def _remember_grow_number(self, number):
        try:
            number = int(number)
        except (TypeError, ValueError):
            return
        if number <= self._grow_counter():
            return
        try:
            os.makedirs(os.path.dirname(self.grow_counter_file), exist_ok=True)
            with open(self.grow_counter_file, "w") as f:
                json.dump({"next": number + 1}, f)
        except OSError:
            pass

    def _next_grow_number(self):
        highest = self._grow_counter()
        for e in load_history(DEFAULT_HISTORY).get("analyses", []):
            raw = e.get("plant", "")
            if " #" in raw:
                try:
                    highest = max(highest, int(raw.rsplit(" #", 1)[1]))
                except ValueError:
                    pass
        return highest + 1

    def _add_entry(self):
        """Add an entry to the grow selected in the sidebar (never a guessed one)."""
        grow = self._active_grow
        if not grow and self._sidebar_grow_items:
            grow = max(
                (g for g in self._sidebar_grow_items.values() if g.get("grow_num")),
                key=lambda g: g.get("grow_int", 0),
                default=None,
            )
        if grow and grow.get("grow_num") and grow.get("plant_name") not in ("", "(unnamed)"):
            self._show_entry_form(grow_num=grow["grow_num"], plant_name=grow["plant_name"])
        else:
            self._new_grow_dialog()

    def _new_grow_dialog(self):
        self._show_entry_form(grow_num=str(self._next_grow_number()), plant_name="", new_grow=True)

    # ----------------------------------------------------------- Live View
    def _open_live_view(self, addr=None):
        if addr is None:
            addr = "raspberrypi.local"
        port = "5555"
        if not addr:
            messagebox.showwarning("Missing", "Enter the Pi's address.")
            return
        dw, dh = 1280, 720  # USB webcam max; the server clamps to this
        win = tk.Toplevel(self.root)
        win.title("Live View")
        win.configure(bg=BG)
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        win_w = min(dw, int(sw * 0.9))
        win_h = min(dh + 34, int(sh * 0.9))
        win.geometry(f"{win_w}x{win_h}+{max(0, (sw - win_w) // 2)}+{max(0, (sh - win_h) // 2)}")
        canvas = tk.Canvas(win, bg=BG, highlightthickness=0)
        canvas.pack(expand=True, fill="both")
        status = ttk.Label(win, text="Starting server on Pi...", style="Sub.TLabel")
        status.pack(side="bottom", fill="x", padx=10, pady=6)
        url = f"http://{addr}:{port}/frame"
        running = [True]
        state = {"img": None}
        photo_ref = [None]

        def render():
            try:
                if not win.winfo_exists():
                    return
            except Exception:
                return
            img = state["img"]
            if img is None:
                return
            try:
                cw = canvas.winfo_width()
                ch = canvas.winfo_height()
            except Exception:
                return
            if cw < 2 or ch < 2:
                return
            scale = min(cw / img.width, ch / img.height)
            w = max(1, int(img.width * scale))
            h = max(1, int(img.height * scale))
            photo = ImageTk.PhotoImage(img.resize((w, h), Image.BILINEAR))
            photo_ref[0] = photo
            try:
                canvas.delete("all")
                canvas.create_image(cw // 2, ch // 2, image=photo, anchor="center")
                canvas.image = photo
            except Exception:
                return

        canvas.bind("<Configure>", lambda e: render())

        def on_close():
            running[0] = False
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", on_close)

        started_size = [None]

        def _server_frame_size():
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "GrowGUI"})
                with urllib.request.urlopen(req, timeout=4) as resp:
                    b = resp.read()
                return Image.open(io.BytesIO(b)).size
            except Exception:
                return None

        def start_server():
            if started_size[0] == (dw, dh) and _server_frame_size() is not None:
                return
            host = addr
            user = "hawkewing"
            try:
                subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     f"{user}@{host}", "pkill -f '[l]ive_server.py' 2>/dev/null"],
                    capture_output=True, timeout=10,
                )
                time.sleep(1)
                subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     f"{user}@{host}",
                     "cd ~/plant-monitor && source ~/webcam-env/bin/activate && "
                     f"nohup python3 scripts/live_server.py --port {port} --width {dw} --height {dh} "
                     "</dev/null >/dev/null 2>&1 & disown"],
                    capture_output=True, timeout=15,
                )
                time.sleep(4)
                started_size[0] = (dw, dh)
            except Exception:
                pass

        def poll():
            start_server()
            while running[0]:
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "GrowGUI"})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        data = resp.read()
                    img = Image.open(io.BytesIO(data))
                    img.load()
                    state["img"] = img
                    try:
                        win.after(0, render)
                        status.config(text=f"Connected -- {addr}:{port} ({img.width}x{img.height})", foreground=GREEN)
                    except Exception:
                        return
                except Exception as e:
                    try:
                        status.config(text=f"Waiting for camera... ({e})", foreground="#e0a030")
                    except Exception:
                        return
                for _ in range(10):
                    if not running[0]:
                        return
                    time.sleep(0.1)
        threading.Thread(target=poll, daemon=True).start()

    # ----------------------------------------------------------- History
    def _refresh_history(self):
        old_grow = self._active_grow
        self._refresh_sidebar_grows()

        # Re-lookup active grow from fresh sidebar data
        if old_grow:
            key = (old_grow.get("plant_name", ""), old_grow.get("grow_num", ""))
            for g in self._sidebar_grow_items.values():
                if (g.get("plant_name", ""), g.get("grow_num", "")) == key:
                    self._active_grow = g
                    break

        # If a grow is active, re-show its detail
        if self._active_grow and self._current_view == "log" and hasattr(self, "hist_entry_tree"):
            self._show_grow_detail(self._active_grow)
        elif self._current_view == "log" and hasattr(self, "hist_detail"):
            self.hist_detail.config(state="normal")
            self.hist_detail.delete("1.0", "end")
            self.hist_detail.insert("1.0", "Select a grow from the sidebar to view entries.")
            self.hist_detail.config(state="disabled")
            if hasattr(self, "hist_entry_tree"):
                self.hist_entry_tree.delete(*self.hist_entry_tree.get_children())

    def _format_detail(self, entry, prev_date=None):
        lines = []
        obs = entry.get("observation_date", "")
        if obs:
            lines.append(f"Observed: {obs}")
        ts = entry.get("timestamp", "")
        try:
            dt = datetime.fromisoformat(ts)
            lines.append(f"Entered:  {dt.strftime('%Y-%m-%d %H:%M')}")
        except Exception:
            lines.append(f"Entered:  {ts}")
        plant = entry.get("plant", "")
        if plant:
            lines.append(f"Plant:    {plant}")
        popped = entry.get("date_popped")
        if popped:
            try:
                ref_date = datetime.strptime(obs, "%Y-%m-%d") if obs else datetime.now()
                days = (ref_date - datetime.strptime(popped, "%Y-%m-%d")).days
                lines.append(f"Age:      {days} days ({days // 7} weeks)")
            except Exception:
                lines.append(f"Popped:   {popped}")
        flipped = entry.get("date_flipped")
        if flipped:
            try:
                ref_date = datetime.strptime(obs, "%Y-%m-%d") if obs else datetime.now()
                days_flip = (ref_date - datetime.strptime(flipped, "%Y-%m-%d")).days
                if days_flip > 0:
                    lines.append(f"Flower:   {days_flip} days since flip")
                else:
                    lines.append(f"Flip:     {flipped}")
            except Exception:
                lines.append(f"Flip:     {flipped}")

        csv_path = entry.get("csv_path")
        metrics = None
        if csv_path and os.path.isfile(csv_path) and prev_date is not None:
            try:
                end_dt = datetime.strptime(obs, "%Y-%m-%d") + timedelta(days=1) if obs else None
                metrics = compute_windowed_csv_stats(csv_path, prev_date, end_dt)
            except Exception:
                pass
        if not metrics:
            metrics = entry.get("csv_metrics")
        if metrics:
            lines.append("")
            if prev_date is not None:
                prev_str = prev_date.strftime("%d-%m-%Y") if isinstance(prev_date, datetime) else str(prev_date)
                end_str = obs if obs else "now"
                lines.append(f"=== SENSOR DATA ({prev_str} → {end_str}) ===")
            else:
                lines.append("=== SENSOR DATA ===")
            trend_icons = {"rising": "↑", "falling": "↓", "stable": "—"}
            range_labels = {"ok": "OK", "low": "LOW", "high": "HIGH"}
            key_cols = ["temp", "temperature", "humidity", "vpd", "ph", "ec", "co2"]
            shown = set()
            for key in key_cols:
                for col, vals in metrics.items():
                    if key in col.lower() and col not in shown:
                        trend = trend_icons.get(vals.get("trend", "stable"), "—")
                        status = range_labels.get(vals.get("range_status", "ok"), "")
                        opt = vals.get("optimal")
                        opt_str = ""
                        if opt:
                            opt_str = f"  (optimal {opt['min']}-{opt['max']}{opt['unit']})"
                        lines.append(
                            f"  {col:<14} {vals.get('min',''):>7}  —  {vals.get('avg',''):>7}  —  {vals.get('max',''):>7}  {trend} {status}{opt_str}"
                        )
                        shown.add(col)
                        break
            for col, vals in metrics.items():
                if col not in shown:
                    trend = trend_icons.get(vals.get("trend", "stable"), "—")
                    status = range_labels.get(vals.get("range_status", "ok"), "")
                    lines.append(
                        f"  {col:<14} {vals.get('min',''):>7}  —  {vals.get('avg',''):>7}  —  {vals.get('max',''):>7}  {trend} {status}"
                    )
            lines.append("")

        analysis = entry.get("analysis", {})
        if analysis and entry.get("type") != "chat":
            if "raw_text" in analysis and "health_score" not in analysis:
                try:
                    clean = analysis["raw_text"].strip()
                    if clean.startswith("```"):
                        clean = clean.split("\n", 1)[1]
                    if clean.endswith("```"):
                        clean = clean[:-3]
                    analysis = json.loads(clean.strip())
                except Exception:
                    pass
            score = analysis.get("health_score", "?")
            lines.append(f"HEALTH SCORE: {score}/100")
            assessment = analysis.get("overall_assessment", "")
            if assessment:
                lines.append(f"\n{assessment}")
            issues = analysis.get("issues", [])
            if issues:
                lines.append("\nIssues:")
                for i in issues:
                    lines.append(f"  [{i.get('severity','?')}] {i.get('type','')}: {i.get('description','')}")
            recs = analysis.get("recommendations", [])
            if recs:
                lines.append("\nRecommendations:")
                for r in recs:
                    lines.append(f"  - {r}")

        note = entry.get("note", "")
        if note:
            lines.append(f"\nNote: {note}")

        lighting = entry.get("lighting", {})
        if lighting:
            lparts = []
            if lighting.get("light_on") and lighting.get("light_off"):
                lparts.append(f"{lighting['light_on']}-{lighting['light_off']}")
            if lighting.get("photoperiod_hours"):
                lparts.append(f"{lighting['photoperiod_hours']}h photoperiod")
            if lighting.get("dli"):
                lparts.append(f"DLI {lighting['dli']}")
            if lparts:
                lines.append(f"\nLighting: {', '.join(lparts)}")

        nutrients = entry.get("nutrients", {})
        if nutrients:
            nparts = []
            for n in nutrients.get("mix", []):
                s = n.get("strength_ml_per_l")
                nparts.append(n["name"] + (f" {s}ml/L" if s else ""))
            if nutrients.get("reservoir_litres"):
                nparts.append(f"Reservoir {nutrients['reservoir_litres']}L")
            if nutrients.get("ph"):
                nparts.append(f"pH {nutrients['ph']}")
            if nutrients.get("ec"):
                nparts.append(f"EC {nutrients['ec']}")
            if nparts:
                lines.append(f"\nNutrients: {', '.join(nparts)}")

        photos = entry.get("photo_paths", [])
        if photos:
            lines.append(f"\nPhotos: {len(photos)}")

        if entry.get("type") == "chat":
            lines.append(f"\n> {entry.get('question', '')}")
            lines.append(f"{entry.get('answer', '')}")

        return "\n".join(lines)

    def _on_entry_select(self, event):
        sel = self.hist_entry_tree.selection()
        if not sel:
            return
        item_id = sel[0]
        if item_id not in self._entry_tree_map:
            return
        history = load_history(DEFAULT_HISTORY)
        entries = history.get("analyses", [])
        real_idx = self._entry_tree_map[item_id]
        if real_idx >= len(entries):
            return
        entry = entries[real_idx]

        prev_date = None
        if self._active_grow:
            indexed = []
            for idx in self._active_grow["entries"]:
                if idx >= len(entries):
                    continue
                e = entries[idx]
                obs = e.get("observation_date", "")
                ts = e.get("timestamp", "")
                try:
                    t = datetime.strptime(obs, "%Y-%m-%d") if obs else datetime.fromisoformat(ts)
                except Exception:
                    t = datetime.min
                indexed.append((idx, e, t))
            indexed.sort(key=lambda x: x[2])
            for i, (idx, e, t) in enumerate(indexed):
                if idx == real_idx and i > 0:
                    prev_date = indexed[i - 1][2]
                    break

        self.hist_detail.config(state="normal")
        self.hist_detail.delete("1.0", "end")
        self.hist_detail.insert("1.0", self._format_detail(entry, prev_date=prev_date))
        self.hist_detail.config(state="disabled")
        self._show_history_photos(entry)

    def _show_history_photos(self, entry):
        self.hist_photo_canvas.delete("all")
        self.hist_photo_images.clear()

        full_paths = entry.get("photo_full_paths", [])
        basenames = entry.get("photo_paths", [])

        paths = []
        for p in full_paths:
            if p and os.path.isfile(p):
                paths.append(p)
        if not paths:
            for b in basenames:
                if not b:
                    continue
                if os.path.isfile(b):
                    paths.append(b)
                else:
                    for search_dir in [os.path.expanduser("~/Pictures"), os.path.expanduser("~/plant-monitor/data/photos"), os.path.expanduser("~/plant-monitor/data/photos/timelapse")]:
                        candidate = os.path.join(search_dir, b)
                        if os.path.isfile(candidate):
                            paths.append(candidate)
                            break

        if not paths:
            for b in basenames:
                if b:
                    self.hist_photo_canvas.create_text(150, 10, text=f"[{b}]", fill=FG_DIM, font=("Segoe UI", 8), anchor="nw")
            return

        self.root.after(50, lambda: self._render_history_photos(paths))

    def _render_history_photos(self, paths):
        self.hist_photo_canvas.delete("all")
        self.hist_photo_images.clear()
        canvas_w = self.hist_photo_canvas.winfo_width()
        if canvas_w < 50:
            canvas_w = 400
        thumb_h = 400
        padding = 6
        x = padding
        y = padding
        max_w = canvas_w - padding * 2
        for p in paths:
            try:
                img = Image.open(p)
                ratio = min(thumb_h / img.height, 1)
                new_w = int(img.width * ratio)
                new_h = int(img.height * ratio)
                if x + new_w + padding > canvas_w:
                    x = padding
                    y += thumb_h + padding
                img = img.resize((new_w, new_h), Image.LANCZOS)
                photo = ImageTk.PhotoImage(img)
                self.hist_photo_images.append(photo)
                item = self.hist_photo_canvas.create_image(x + new_w // 2, y + new_h // 2, image=photo, anchor="center")
                self.hist_photo_canvas.tag_bind(item, "<Button-1>", lambda e, p=p: self._open_photo_viewer(p))
                self.hist_photo_canvas.tag_bind(item, "<Button-3>", lambda e, p=p: self._rotate_entry_photo(p))
                x += new_w + padding
            except Exception:
                name = os.path.basename(p) if p else "?"
                if x + 100 > canvas_w:
                    x = padding
                    y += thumb_h + padding
                self.hist_photo_canvas.create_text(x, y, text=f"[{name}]", fill=FG_DIM, font=("Segoe UI", 8), anchor="nw")
                x += 100
        self.hist_photo_canvas.configure(scrollregion=self.hist_photo_canvas.bbox("all"))

    def _rotate_entry_photo(self, path):
        try:
            img = Image.open(path)
            img = img.rotate(-90, expand=True)
            img.save(path)
            sel = self.hist_entry_tree.selection()
            if sel and sel[0] in self._entry_tree_map:
                history = load_history(DEFAULT_HISTORY)
                entries = history.get("analyses", [])
                real_idx = self._entry_tree_map[sel[0]]
                if real_idx < len(entries):
                    self._show_history_photos(entries[real_idx])
        except Exception as e:
            messagebox.showerror("Rotate Failed", str(e))

    def _open_photo_viewer(self, path):
        if not os.path.isfile(path):
            return
        try:
            img = Image.open(path)
            img.load()
        except Exception:
            return
        win = tk.Toplevel(self.root)
        win.title(f"{os.path.basename(path)}  ({img.width}x{img.height})")
        win.configure(bg=BG)
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        max_w, max_h = int(sw * 0.9), int(sh * 0.9)
        ww, wh = min(img.width, max_w), min(img.height, max_h) + 30
        win.geometry(f"{ww}x{wh}+{max(0, (sw - ww) // 2)}+{max(0, (sh - wh) // 2)}")

        canvas = tk.Canvas(win, bg="#1a1a1a", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        photo_ref = [None]
        pending = [None]

        def render():
            try:
                if not win.winfo_exists():
                    return
            except Exception:
                return
            cw, ch = canvas.winfo_width(), canvas.winfo_height()
            if cw < 2 or ch < 2:
                return
            scale = min(cw / img.width, ch / img.height)
            w = max(1, int(img.width * scale))
            h = max(1, int(img.height * scale))
            resized = img.resize((w, h), Image.LANCZOS) if (w, h) != img.size else img.copy()
            photo = ImageTk.PhotoImage(resized)
            photo_ref[0] = photo
            try:
                canvas.delete("all")
                canvas.create_image(cw // 2, ch // 2, image=photo, anchor="center")
            except Exception:
                return

        def schedule(e=None):
            try:
                if not win.winfo_exists():
                    return
            except Exception:
                return
            if pending[0] is not None:
                try:
                    win.after_cancel(pending[0])
                except Exception:
                    pass
            pending[0] = win.after(60, render)

        def actual_size(e=None):
            win.geometry(f"{min(img.width, max_w)}x{min(img.height, max_h) + 30}")

        def fit_screen(e=None):
            w, h = max_w, max_h + 30
            win.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2)}")

        canvas.bind("<Configure>", schedule)
        win.bind("0", actual_size)
        win.bind("f", fit_screen)

        btns = ttk.Frame(win)
        btns.pack(side="bottom", fill="x")
        ttk.Button(btns, text="1:1", command=actual_size, width=5).pack(side="left", padx=2, pady=4)
        ttk.Button(btns, text="Fit", command=fit_screen, width=5).pack(side="left", padx=2, pady=4)
        ttk.Label(btns, text="Resize the window to scale", style="Sub.TLabel").pack(side="left", padx=8)

        win.after(60, render)

    def _delete_history_entry(self):
        sel = self.hist_entry_tree.selection()
        if not sel:
            return
        item_id = sel[0]
        if item_id not in self._entry_tree_map:
            return
        history = load_history(DEFAULT_HISTORY)
        entries = history.get("analyses", [])
        real_idx = self._entry_tree_map[item_id]
        if real_idx >= len(entries):
            return
        entry = entries[real_idx]
        ts = entry.get("timestamp", "this entry")
        plant = entry.get("plant", "")
        if not messagebox.askyesno("Delete", f"Delete entry for '{plant}' at {ts}?"):
            return
        entries.pop(real_idx)
        save_history(DEFAULT_HISTORY, history)
        self._refresh_history()

    def _delete_grow(self):
        if not self._active_grow:
            return
        grow = self._active_grow
        gid = f"#{grow['grow_num']}" if grow.get("grow_num") else "?"
        plant = grow["plant_name"]
        n = len(grow["entries"])
        if not messagebox.askyesno("Delete Grow", f"Delete ALL {n} entries for '{plant} #{gid}'?\nThis cannot be undone."):
            return
        history = load_history(DEFAULT_HISTORY)
        entries = history.get("analyses", [])
        for idx in sorted(grow["entries"], reverse=True):
            if idx < len(entries):
                entries.pop(idx)
        save_history(DEFAULT_HISTORY, history)
        self._active_grow = None
        self._refresh_history()

    def _edit_history_entry(self):
        if not hasattr(self, "hist_entry_tree"):
            return
        sel = self.hist_entry_tree.selection()
        if not sel:
            return
        item_id = sel[0]
        if item_id not in self._entry_tree_map:
            return
        history = load_history(DEFAULT_HISTORY)
        entries = history.get("analyses", [])
        real_idx = self._entry_tree_map[item_id]
        if real_idx >= len(entries):
            return
        entry = entries[real_idx]
        win = tk.Toplevel(self.root)
        win.title(f"Edit -- {entry.get('plant', '')}")
        win.geometry("650x550")
        win.configure(bg=BG)
        ttk.Label(win, text="Edit JSON:", style="Header.TLabel").pack(anchor="w", padx=10, pady=(10, 0))
        text = tk.Text(win, bg=BG_INPUT, fg=FG, insertbackground=FG, font=("Consolas", 9), relief="flat", padx=6, pady=4)
        text.pack(fill="both", expand=True, padx=10, pady=6)
        text.insert("1.0", json.dumps(entry, indent=2, default=str))

        def save():
            try:
                edited = json.loads(text.get("1.0", "end"))
                entries[real_idx] = edited
                save_history(DEFAULT_HISTORY, history)
                self._refresh_history()
                win.destroy()
            except json.JSONDecodeError as e:
                messagebox.showerror("JSON Error", str(e))
        ttk.Button(win, text="Save", style="Accent.TButton", command=save).pack(pady=8)

    # ----------------------------------------------------------- Timelapse
    def _on_tl_right_click(self, event):
        idx = self.sidebar_tl_list.nearest(event.y)
        if idx < 0 or idx >= self.sidebar_tl_list.size():
            return
        self.sidebar_tl_list.selection_clear(0, "end")
        self.sidebar_tl_list.selection_set(idx)
        self.sidebar_tl_list.activate(idx)
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Show photos", command=lambda: self._on_sidebar_tl_select(None))
        menu.add_command(label="Delete timeline...", command=self._delete_tl_grow)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _delete_tl_grow(self):
        """Delete a timelapse folder (local copy, optionally the Pi copy).

        Diary entries are untouched; use Delete Grow in the log view for that.
        """
        sel = self.sidebar_tl_list.curselection()
        folder = self._sidebar_tl_items.get(sel[0]) if sel else None
        current = self.tl_folder_var.get().strip() if hasattr(self, "tl_folder_var") else ""
        if not folder and current:
            folder = os.path.basename(os.path.normpath(current))
        if not folder:
            messagebox.showinfo("Delete Timeline", "Select a timelapse grow in the sidebar first.")
            return

        local_dir = os.path.join(self.timelapse_base, folder)
        if not os.path.isdir(local_dir):
            messagebox.showinfo("Delete Timeline",
                                f"'{self._timelapse_display_name(folder)}' is not a timelapse folder on this PC.")
            return

        file_count = 0
        total_bytes = 0
        for root, _dirs, files in os.walk(local_dir):
            for fn in files:
                file_count += 1
                try:
                    total_bytes += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
        label = self._timelapse_display_name(folder)
        if not messagebox.askyesno(
            "Delete Timeline",
            f"Delete the timelapse '{label}'?\n\n"
            f"{file_count} file(s), {total_bytes / (1024 * 1024):.1f} MB, "
            "will be deleted from this PC.\n"
            "Grow diary entries are not affected.",
        ):
            return

        if messagebox.askyesno("Delete from Pi?",
                               f"Also delete '{label}' from the Raspberry Pi?"):
            try:
                r = subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     "hawkewing@raspberrypi.local",
                     f'rm -rf -- "$HOME/plant-monitor/data/photos/timelapse/{folder}"'],
                    capture_output=True, text=True, timeout=20,
                )
                if r.returncode != 0:
                    messagebox.showwarning("Pi Delete",
                                           f"Could not delete on the Pi:\n{r.stderr.strip() or r.returncode}")
            except Exception as e:
                messagebox.showwarning("Pi Delete", f"Could not reach the Pi:\n{e}")

        try:
            shutil.rmtree(local_dir)
        except OSError as e:
            messagebox.showerror("Delete Failed", str(e))
            return

        if current and os.path.normpath(current) == os.path.normpath(local_dir):
            self.tl_folder_var.set("")
            if hasattr(self, "tl_canvas"):
                self.tl_canvas.delete("all")
            self._tl_dates = {}
            self._tl_photos = []
            if hasattr(self, "tl_date_list"):
                self._refresh_timelapse_dates()

        self._refresh_sidebar_tl()

    def _tl_browse_folder(self):
        initial = self.tl_folder_var.get().strip()
        if not initial or not os.path.isdir(initial):
            initial = os.path.expanduser("~/plant-monitor/data/photos/timelapse")
            if not os.path.isdir(initial):
                initial = os.path.expanduser("~")
        folder = self._pick_folder_gui(initial)
        if folder:
            self.tl_folder_var.set(folder)
            self._tl_load_folder()

    def _pick_folder_gui(self, start_dir):
        """Custom in-app folder picker that lists folders directly, bypassing the
        system folder dialog (which can show nothing in some environments)."""
        start_dir = os.path.abspath(start_dir or os.path.expanduser("~"))
        current = {"dir": start_dir}
        result = {"path": ""}

        win = tk.Toplevel(self.root)
        win.title("Select Timelapse Folder")
        win.geometry("620x460")
        win.configure(bg=BG)

        addr = ttk.Frame(win)
        addr.pack(fill="x", padx=8, pady=(8, 0))
        folder_var = tk.StringVar(value=start_dir)
        e = ttk.Entry(addr, textvariable=folder_var, font=("Consolas", 9))
        e.pack(side="left", fill="x", expand=True)
        def go():
            target = os.path.expanduser(folder_var.get().strip())
            if os.path.isdir(target):
                current["dir"] = os.path.abspath(target)
                refresh()
        ttk.Button(addr, text="Go", command=go).pack(side="left", padx=(4, 0))
        ttk.Button(addr, text="Up", command=lambda: (current.update({"dir": os.path.dirname(current["dir"])}), refresh())).pack(side="left", padx=(4, 0))

        listbox_frame = ttk.Frame(win)
        listbox_frame.pack(fill="both", expand=True, padx=8, pady=8)
        lb = tk.Listbox(listbox_frame, bg=BG_INPUT, fg=FG, selectbackground="#1f3a5f",
                        selectforeground="white", font=("Consolas", 10), relief="flat", activestyle="none")
        sb = ttk.Scrollbar(listbox_frame, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        lb.pack(side="left", fill="both", expand=True)

        def open_selected():
            sel = lb.curselection()
            if not sel:
                return
            name = lb.get(sel[0])
            target = os.path.join(current["dir"], name)
            if os.path.isdir(target):
                current["dir"] = os.path.abspath(target)
            refresh()

        def enter_dir():
            result["path"] = current["dir"]
            win.destroy()

        def refresh():
            lb.delete(0, "end")
            d = current["dir"]
            folder_var.set(d)
            folders = sorted([x for x in os.listdir(d) if os.path.isdir(os.path.join(d, x)) and not x.startswith(".")])
            for name in folders:
                n = len([f for f in os.listdir(os.path.join(d, name))
                         if f.lower().endswith((".jpg", ".jpeg", ".png"))]) if not os.path.islink(os.path.join(d, name)) else 0
                lb.insert("end", f"{name}   ({n} photos)" if n else name)
            lb.bind("<Double-Button-1>", lambda e: open_selected())
            lb.bind("<Return>", lambda e: open_selected())

        bbar = ttk.Frame(win)
        bbar.pack(fill="x", padx=8, pady=8)
        ttk.Label(bbar, text="Double-click a folder to enter. Pick the grow folder.", style="Sub.TLabel").pack(side="left")
        ttk.Button(bbar, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(bbar, text="Use This Folder", style="Accent.TButton", command=enter_dir).pack(side="right", padx=(0, 6))

        refresh()
        win.grab_set()
        self.root.wait_window(win)
        return result["path"]

    def _tl_refresh_grows(self):
        names = [self._timelapse_display_name(n) for n in self._timelapse_folder_names()]
        if hasattr(self, "tl_grow_combo"):
            self.tl_grow_combo["values"] = names
            if names and not self.tl_grow_var.get():
                self.tl_grow_var.set(names[0])

    def _tl_sync_from_pi(self):
        grow_name = ""
        if hasattr(self, "tl_folder_var"):
            folder = self.tl_folder_var.get().strip()
            if folder:
                grow_name = os.path.basename(folder)
        if not grow_name:
            messagebox.showwarning("Missing", "Select a timelapse grow first.")
            return
        addr = "raspberrypi.local"
        user = "hawkewing"
        local_base = os.path.expanduser("~/plant-monitor/data/photos/timelapse")
        pi_base = "~/plant-monitor/data/photos/timelapse"
        local_dir = os.path.join(local_base, grow_name)
        os.makedirs(local_dir, exist_ok=True)
        self.tl_folder_var.set(local_dir)

        def set_status(msg, color=FG_DIM):
            self.root.after(0, lambda: self.tl_status.config(text=msg, fg=color) if self.root.winfo_exists() else None)

        def do_sync():
            try:
                set_status("Connecting to Pi...", "#e0a030")
                result = subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     f"{user}@{addr}", f"find {pi_base}/{grow_name} -name '*.jpg' -type f 2>/dev/null"],
                    capture_output=True, text=True, timeout=10,
                )
                files = [l.strip() for l in result.stdout.strip().splitlines() if l.strip()]
                if not files:
                    set_status("No photos on Pi for this grow", "#e0a030")
                    return
                proc = subprocess.Popen(
                    ["rsync", "-az", "--timeout=10", "--info=progress2",
                     f"{user}@{addr}:{pi_base}/{grow_name}/", local_dir + "/"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1,
                )
                last = ""
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    if "xfr#" in line or line.startswith(" ") and "%" in line:
                        pct = None
                        parts = line.split()
                        for prt in parts:
                            if prt.endswith("%") and "/" not in prt:
                                try:
                                    pct = float(prt.rstrip("%"))
                                except ValueError:
                                    pct = None
                                break
                        if pct is not None:
                            pct = min(pct, 100.0)
                            if int(pct) != last:
                                last = int(pct)
                                set_status(f"Syncing from Pi... {int(pct)}%", "#e0a030")
                proc.wait()
                self.root.after(0, self._tl_load_folder)
                set_status(f"Synced {len(files)} files", GREEN)
            except Exception as e:
                set_status(f"Sync failed: {e}", "#e04040")

        threading.Thread(target=do_sync, daemon=True).start()

    def _get_photo_date(self, fpath):
        fname = os.path.basename(fpath)

        if len(fname) >= 10 and fname[4] == "-" and fname[7] == "-":
            return fname[:10]

        if fname.startswith("tl-") and len(fname) >= 12:
            try:
                return datetime.strptime(fname[3:11], "%Y%m%d").strftime("%Y-%m-%d")
            except ValueError:
                pass

        if len(fname) >= 12 and fname[3] == "_" and fname[11] == "_":
            try:
                return datetime.strptime(fname[4:12], "%Y%m%d").strftime("%Y-%m-%d")
            except ValueError:
                pass

        try:
            img = Image.open(fpath)
            exif = img.getexif()
            for tag_id in (36867, 36868, 306):
                if tag_id in exif:
                    raw = exif[tag_id]
                    return datetime.strptime(raw, "%Y:%m:%d %H:%M:%S").strftime("%Y-%m-%d")
        except Exception:
            pass

        try:
            dt = datetime.fromtimestamp(os.path.getmtime(fpath))
            return dt.strftime("%Y-%m-%d")
        except Exception:
            pass

        return "Unknown"

    def _tl_load_folder(self):
        if not hasattr(self, "tl_folder_var"):
            return
        folder = self.tl_folder_var.get().strip()
        if not folder or not os.path.isdir(folder):
            return
        self._tl_thumb_cache.clear()
        self._tl_dates.clear()

        def date_from_any(fpath, fname):
            date_str = ""
            if len(fname) >= 10 and fname[4] == "-" and fname[7] == "-":
                date_str = fname[:10]
            elif fname.startswith("tl-") and len(fname) >= 11:
                try:
                    date_str = datetime.strptime(fname[3:11], "%Y%m%d").strftime("%Y-%m-%d")
                except ValueError:
                    pass
            if not date_str:
                try:
                    dt = datetime.fromtimestamp(os.path.getmtime(fpath))
                    date_str = dt.strftime("%Y-%m-%d")
                except Exception:
                    date_str = "Unknown"
            return date_str

        for root_dir, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fname in sorted(files):
                if not fname.lower().endswith((".jpg", ".jpeg", ".png")):
                    continue
                fpath = os.path.join(root_dir, fname)
                date_str = date_from_any(fpath, fname)
                if date_str not in self._tl_dates:
                    self._tl_dates[date_str] = []
                self._tl_dates[date_str].append(fpath)
        self._refresh_timelapse_dates()

    def _refresh_timelapse_dates(self):
        if hasattr(self, "tl_date_list"):
            self._tl_active_date = None
            self.tl_date_list.delete(0, "end")
            for date_str in sorted(self._tl_dates.keys(), reverse=True):
                count = len(self._tl_dates[date_str])
                self.tl_date_list.insert("end", f"{date_str}  ({count})")

    def _tl_on_date_select(self, event):
        sel = self.tl_date_list.curselection()
        if not sel:
            return
        date_str = self.tl_date_list.get(sel[0]).split("  ")[0]
        if getattr(self, "_tl_active_date", None) == date_str:
            self.tl_date_list.selection_clear(0, "end")
            self._tl_active_date = None
            self._tl_clear_photos()
            return
        self._tl_active_date = date_str
        all_paths = []
        for s in sel:
            d = self.tl_date_list.get(s).split("  ")[0]
            all_paths.extend(self._tl_dates.get(d, []))
        self._tl_show_photos(all_paths)

    def _tl_clear_photos(self):
        for item in self._tl_photo_items:
            item.destroy()
        self._tl_photo_items.clear()
        self._tl_photos.clear()
        if getattr(self, "_tl_generation_token", None) is not None:
            self._tl_generation_token = object()
        self._tl_update_scroll()

    def _tl_show_photos(self, paths):
        for item in self._tl_photo_items:
            item.destroy()
        self._tl_photo_items.clear()
        self._tl_photos.clear()
        self._tl_pending_paths = sorted(list(paths), key=lambda p: os.path.basename(p))
        token = object()
        self._tl_generation_token = token
        if not hasattr(self, "_tl_loaded_q"):
            self._tl_loaded_q = queue.Queue()
            self._tl_done_q = queue.Queue()
        self.tl_canvas.yview_moveto(0)
        tw = self._tl_thumb_render_size()
        th = int(tw * 0.66)
        self._tl_loaded_q.put((token, tw, th))
        if not getattr(self, "_tl_polling", False):
            self._tl_poll_loaded()

    def _tl_poll_loaded(self):
        self._tl_polling = True
        try:
            while True:
                token, tw, th = self._tl_loaded_q.get_nowait()
                if self._tl_generation_token is token:
                    threading.Thread(target=self._tl_build_all_thumbs,
                                     args=(token, tw, th), daemon=True).start()
        except queue.Empty:
            pass
        try:
            while True:
                token = self._tl_done_q.get_nowait()
                if self._tl_generation_token is token:
                    self._tl_append_all(token)
        except queue.Empty:
            pass
        self.root.after(60, self._tl_poll_loaded_cycle)

    def _tl_poll_loaded_cycle(self):
        try:
            while True:
                token, tw, th = self._tl_loaded_q.get_nowait()
                if self._tl_generation_token is token:
                    threading.Thread(target=self._tl_build_all_thumbs,
                                     args=(token, tw, th), daemon=True).start()
        except queue.Empty:
            pass
        try:
            while True:
                token = self._tl_done_q.get_nowait()
                if self._tl_generation_token is token:
                    self._tl_append_all(token)
        except queue.Empty:
            pass
        if hasattr(self, "root"):
            self.root.after(60, self._tl_poll_loaded_cycle)

    def _tl_build_all_thumbs(self, token, tw, th):
        paths = list(self._tl_pending_paths)
        try:
            from PIL import Image as PILImage
            for p in paths:
                if self._tl_generation_token is not token:
                    return
                try:
                    img = PILImage.open(p)
                    img.thumbnail((tw, th), PILImage.LANCZOS)
                    img = img.convert("RGB")
                    img.save(self._tl_disk_thumb(p), "JPEG", quality=75)
                except Exception:
                    pass
        except Exception:
            pass
        self._tl_done_q.put(token)

    def _tl_disk_thumb(self, path):
        day_dir = os.path.dirname(path)
        td = os.path.join(day_dir, ".thumbs")
        os.makedirs(td, exist_ok=True)
        base = os.path.splitext(os.path.basename(path))[0]
        return os.path.join(td, base + ".jpg")

    def _tl_append_all(self, token):
        if self._tl_generation_token is not token:
            return
        cols = 3
        pending = list(self._tl_pending_paths)
        self._tl_photo_items.clear()
        for i, path in enumerate(pending):
            self._tl_add_widget(path, i, cols)
        self.tl_grid_frame.update_idletasks()
        self._tl_materialize_all()

    def _tl_materialize_all(self):
        for frame in self._tl_photo_items:
            if frame._tl_image_label:
                self._tl_frame_materialize(frame)
        self.tl_grid_frame.update_idletasks()
        self._tl_update_scroll()

    def _tl_update_scroll(self):
        try:
            self.tl_grid_frame.update_idletasks()
            self.tl_canvas.configure(scrollregion=self.tl_canvas.bbox("all"))
        except Exception:
            pass

    def _tl_on_canvas_configure(self):
        try:
            self.tl_canvas.itemconfig(self.tl_canvas_window, width=self.tl_canvas.winfo_width())
            self.tl_grid_frame.update_idletasks()
            self.tl_canvas.configure(scrollregion=self.tl_canvas.bbox("all"))
        except Exception:
            pass

    def _tl_frame_materialize(self, frame):
        path = getattr(frame, "_tl_path", None)
        if not path:
            return
        tp = os.path.join(os.path.dirname(path), ".thumbs",
                          os.path.splitext(os.path.basename(path))[0] + ".jpg")
        lbl = getattr(frame, "_tl_image_label", None)
        if not lbl or not os.path.isfile(tp):
            return
        try:
            photo = ImageTk.PhotoImage(file=tp)
        except Exception:
            return
        lbl.config(image=photo)
        frame._tl_pixmap = {lbl: photo}
        lbl._tl_ref = photo

    def _tl_frame_unmaterialize(self, frame):
        lbl = getattr(frame, "_tl_image_label", None)
        if lbl:
            lbl.config(image="")
            lbl._tl_ref = None
        frame._tl_pixmap = None

    def _tl_thumb_render_size(self):
        cw = self.tl_canvas.winfo_width()
        if cw < 200:
            cw = 900
        tw = max((cw - 40) // 3, 200)
        return tw

    def _tl_add_widget(self, path, i, cols, placeholder=False, deferred=False):
        row, col = divmod(i, cols)
        excluded = path in self._tl_excluded
        selected = path in self._tl_selected
        if excluded:
            bg = "#3d1f1f"
        elif selected:
            bg = "#1f3a5f"
        else:
            bg = BG_CARD
        render_w = self._tl_thumb_render_size()
        render_h = int(render_w * 0.66)
        frame = tk.Frame(self.tl_grid_frame, bg=bg, bd=1, relief="solid",
                         width=render_w, height=render_h)
        frame.grid(row=row, column=col, padx=3, pady=3)
        frame.grid_propagate(False)

        img_lbl = tk.Label(frame, text="Loading...", bg=bg, fg=FG_DIM)
        img_lbl._tl_is_img = True
        img_lbl.pack(fill="both", expand=True)
        img_lbl._tl_path = path
        lbl = img_lbl
        lbl.bind("<Button-1>", lambda e, p=path, w=lbl: self._tl_toggle_select(p, w))
        lbl.bind("<Double-Button-1>", lambda e, p=path: self._open_photo_viewer(p))
        lbl.bind("<Button-3>", lambda e, p=path: self._tl_rotate_photo(p))
        ts = os.path.basename(path)
        if len(ts) > 20:
            ts = ts[:17] + "..."
        info_row = tk.Frame(frame, bg=bg)
        info_row.pack(fill="x")
        lbl2 = tk.Label(info_row, text=ts, bg=bg, fg=FG_DIM, font=("Segoe UI", 8), wraplength=500)
        lbl2.pack(side="left", fill="x", expand=True)
        del_btn = tk.Label(info_row, text="\u2715", bg=bg, fg="#e04040", font=("Segoe UI", 8, "bold"), cursor="hand2")
        del_btn.pack(side="right", padx=2)
        del_btn.bind("<Button-1>", lambda e, p=path: self._tl_delete_photo(p))
        if excluded:
            lbl2.config(text="EXCLUDED")
        frame._tl_pixmap = None
        frame._tl_path = path
        frame._tl_image_label = img_lbl
        self._tl_photo_items.append(frame)

    def _tl_toggle_select(self, path, widget):
        if path in self._tl_excluded:
            return
        if path in self._tl_selected:
            self._tl_selected.discard(path)
            widget.master.config(bg=BG_CARD)
        else:
            self._tl_selected.add(path)
            widget.master.config(bg="#1f3a5f")

    def _tl_get_selected_paths(self):
        sel = self.tl_date_list.curselection()
        if not sel:
            return []
        all_paths = []
        for s in sel:
            date_str = self.tl_date_list.get(s).split("  ")[0]
            all_paths.extend(self._tl_dates.get(date_str, []))
        return all_paths

    def _tl_rotate_photo(self, path):
        try:
            self._tl_thumb_cache.pop(path, None)
            img = Image.open(path)
            img = img.rotate(-90, expand=True)
            img.save(path)
            all_paths = self._tl_get_selected_paths()
            if all_paths:
                self._tl_show_photos(all_paths)
        except Exception as e:
            messagebox.showerror("Rotate Failed", str(e))

    def _tl_delete_photo(self, path):
        if not os.path.isfile(path):
            return
        try:
            os.remove(path)
            self._tl_remove_path_from_indexes(path)
            self._tl_delete_on_pi(path)
            all_paths = self._tl_get_selected_paths()
            if not all_paths:
                all_paths = [p for ps in self._tl_dates.values() for p in ps]
            all_paths = [p for p in all_paths if os.path.isfile(p)]
            if all_paths:
                self._tl_show_photos(all_paths)
            else:
                for item in self._tl_photo_items:
                    item.destroy()
                self._tl_photo_items.clear()
                self._tl_update_scroll()
                self._refresh_timelapse_dates()
        except Exception as e:
            messagebox.showerror("Delete Failed", str(e))

    def _tl_pi_path_for(self, path):
        base = os.path.expanduser("~/plant-monitor/data/photos/timelapse")
        if os.path.abspath(path).startswith(os.path.abspath(base) + os.sep):
            rel = os.path.relpath(os.path.abspath(path), os.path.abspath(base))
            return f"~/plant-monitor/data/photos/timelapse/{rel}"
        return None

    def _tl_delete_on_pi(self, path):
        pi_path = self._tl_pi_path_for(path)
        if not pi_path:
            return
        def do_delete():
            try:
                subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     "hawkewing@raspberrypi.local", f"rm -f {pi_path}"],
                    capture_output=True, timeout=10,
                )
            except Exception:
                pass
        threading.Thread(target=do_delete, daemon=True).start()

    def _tl_remove_path_from_indexes(self, path):
        self._tl_thumb_cache.pop(path, None)
        self._tl_excluded.discard(path)
        self._tl_selected.discard(path)
        td = os.path.join(os.path.dirname(path), ".thumbs",
                          os.path.splitext(os.path.basename(path))[0] + ".jpg")
        if os.path.isfile(td):
            try:
                os.remove(td)
            except OSError:
                pass
        date_str = None
        fname = os.path.basename(path)
        if len(fname) >= 10 and fname[4] == "-" and fname[7] == "-":
            date_str = fname[:10]
        elif fname.startswith("tl-") and len(fname) >= 11:
            try:
                date_str = datetime.strptime(fname[3:11], "%Y%m%d").strftime("%Y-%m-%d")
            except ValueError:
                pass
        if date_str is None:
            try:
                date_str = datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d")
            except Exception:
                pass
        if date_str and date_str in self._tl_dates:
            if path in self._tl_dates[date_str]:
                self._tl_dates[date_str].remove(path)
            if not self._tl_dates[date_str]:
                del self._tl_dates[date_str]
        elif date_str is None:
            for k in list(self._tl_dates.keys()):
                if path in self._tl_dates[k]:
                    self._tl_dates[k].remove(path)
                    if not self._tl_dates[k]:
                        del self._tl_dates[k]
                    break


    def _tl_play(self):
        all_paths = self._tl_get_selected_paths()
        if not all_paths:
            for paths in self._tl_dates.values():
                all_paths.extend(paths)
        self.tl_slideshow_paths = [p for p in all_paths if p not in self._tl_excluded]
        self.tl_slideshow_paths.sort(key=lambda p: os.path.basename(p))
        if not self.tl_slideshow_paths:
            return
        self.tl_slideshow_idx = 0
        try:
            speed = int(self.tl_speed.get())
        except ValueError:
            speed = 500

        win = tk.Toplevel(self.root)
        win.title("Timelapse Playback")
        win.configure(bg=BG)

        # Open at the first photo's native resolution, clamped to 90% of the screen.
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        pw = ph = 0
        try:
            with Image.open(self.tl_slideshow_paths[0]) as probe:
                pw, ph = probe.size
        except Exception:
            pass
        ww = min(pw or int(sw * 0.9), int(sw * 0.9))
        wh = min(ph or int(sh * 0.9), int(sh * 0.9))
        win.geometry(f"{ww}x{wh}+{max(0, (sw - ww) // 2)}+{max(0, (sh - wh) // 2)}")
        win.resizable(True, True)

        running = [True]
        photo_ref = [None]
        idx = [0]
        after_id = [None]
        cur_img = [None]
        pending = [None]

        def on_close():
            running[0] = False
            for aid in (after_id[0], pending[0]):
                if aid:
                    try:
                        win.after_cancel(aid)
                    except Exception:
                        pass
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Escape>", lambda e: on_close())

        canvas = tk.Canvas(win, bg=BG, highlightthickness=0)
        info_lbl = tk.Label(win, text="", bg=BG_CARD, fg=FG, font=("Consolas", 10))
        info_lbl.pack(side="bottom", fill="x", padx=4, pady=4)
        canvas.pack(fill="both", expand=True)
        close_btn = tk.Button(win, text="X  Close", command=on_close, bg="#3d1f1f", fg="white", font=("Consolas", 10, "bold"), bd=0, padx=12, pady=4, cursor="hand2")
        close_btn.place(x=10, y=10)

        paused = [False]
        def toggle_pause():
            paused[0] = not paused[0]
            pause_btn.config(text="Resume" if paused[0] else "Pause")
        pause_btn = tk.Button(win, text="Pause", command=toggle_pause, bg=BG_CARD, fg="white", font=("Consolas", 10), bd=0, padx=12, pady=4, cursor="hand2")
        pause_btn.place(x=110, y=10)

        win.bind("<space>", lambda e: toggle_pause())

        def draw():
            img = cur_img[0]
            if img is None:
                return
            cw, ch = canvas.winfo_width(), canvas.winfo_height()
            if cw < 2 or ch < 2:
                return
            scale = min(cw / img.width, ch / img.height)
            w = max(1, int(img.width * scale))
            h = max(1, int(img.height * scale))
            photo = ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS))
            photo_ref[0] = photo
            canvas.delete("all")
            canvas.create_image(cw // 2, ch // 2, image=photo, anchor="center")

        def schedule(e=None):
            if pending[0] is not None:
                win.after_cancel(pending[0])
            pending[0] = win.after(60, draw)
        canvas.bind("<Configure>", schedule)

        def tick():
            if not running[0]:
                return
            if paused[0]:
                after_id[0] = win.after(speed, tick)
                return
            if idx[0] >= len(self.tl_slideshow_paths):
                idx[0] = 0
            path = self.tl_slideshow_paths[idx[0]]
            try:
                cur_img[0] = Image.open(path)
                cur_img[0].load()
                draw()
                fname = os.path.basename(path)
                info_lbl.config(text=f"{idx[0] + 1}/{len(self.tl_slideshow_paths)}  {fname}")
            except Exception as e:
                info_lbl.config(text=f"Error: {e}")
            idx[0] += 1
            after_id[0] = win.after(speed, tick)

        tick()

    def _tl_select_all(self):
        self._tl_selected.clear()
        for paths in self._tl_dates.values():
            for p in paths:
                if p not in self._tl_excluded:
                    self._tl_selected.add(p)

    # ----------------------------------------------------------- Run
    def run(self):
        self.root.mainloop()

    def _check_pi_connection(self):
        def check():
            try:
                result = subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                     "hawkewing@raspberrypi.local", "echo ok"],
                    capture_output=True, text=True, timeout=10,
                )
                if result.returncode == 0:
                    self.root.after(0, lambda: self.tl_status.config(text="Pi connected", fg=GREEN) if self.root.winfo_exists() else None)
                else:
                    self.root.after(0, lambda: self.tl_status.config(text="Pi unreachable", fg="#e04040") if self.root.winfo_exists() else None)
            except Exception:
                self.root.after(0, lambda: self.tl_status.config(text="Pi offline", fg="#e04040") if self.root.winfo_exists() else None)
        threading.Thread(target=check, daemon=True).start()


if __name__ == "__main__":
    GrowGUI().run()

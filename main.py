# -*- coding: utf-8 -*-
"""main.py —— 实时翻译字幕窗

用法：python main.py [--config config.json]

采集电脑正在播放的声音 → 识别（日语）→ 翻译（DeepSeek）→ 桌面置顶字幕窗。
"""
from __future__ import annotations

import argparse
import ctypes
import logging
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import List, Optional, Tuple

import numpy as np

from core import (APP_DIR, SR, AudioCapture, Recognizer, StreamSegmenter, Translator,
                 get_api_key, is_hallucination, list_loopback_devices, load_config,
                 resolve_model_dir, resolve_path, save_config, setup_logging)

log = logging.getLogger("sub")

# Windows 扩展窗口样式
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_TOOLWINDOW = 0x00000080
GA_ROOT = 2

KEY_COLOR = "#FF00FF"        # 透明键色（洋红）
FONT_JA = r"C:\Windows\Fonts\YuGothM.ttc"
FONT_CN = r"C:\Windows\Fonts\msyh.ttc"
FONT_FALLBACK = r"C:\Windows\Fonts\simhei.ttf"

try:
    from PIL import Image, ImageDraw, ImageFont, ImageTk
except Exception as e:  # pragma: no cover
    print("缺少 Pillow，请运行：python -m pip install pillow")
    raise

_user32 = ctypes.windll.user32
try:
    _user32.GetWindowLongPtrW.restype = ctypes.c_longlong
    _user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user32.SetWindowLongPtrW.restype = ctypes.c_longlong
    _user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_longlong]
    _user32.GetAncestor.restype = ctypes.c_void_p
    _user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
except Exception:
    pass


# ----------------------------------------------------------------------------
# 字幕渲染
# ----------------------------------------------------------------------------

def _font(path: str, size: int):
    for p in (path, FONT_CN, FONT_FALLBACK):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _wrap(text: str, font, max_width: int) -> List[str]:
    """按像素宽度折行（中英日混排通用）。"""
    lines: List[str] = []
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        cur = ""
        for ch in raw:
            trial = cur + ch
            if cur and font.getlength(trial) > max_width:
                lines.append(cur)
                cur = ch
            else:
                cur = trial
        if cur:
            lines.append(cur)
    return lines


def render_rows(rows: List[Tuple[str, str, int, Tuple[int, int, int]]],
                max_width: int = 1100) -> Image.Image:
    """rows: 每项是 (文本, 字体路径, 字号, 颜色)；返回带键色背景的图。"""
    pad = 18
    line_gap = 8
    blocks = []
    for text, fpath, size, color in rows:
        f = _font(fpath, size)
        for seg in _wrap(text, f, max_width):
            blocks.append((seg, f, color))

    if not blocks:
        img = Image.new("RGB", (10, 10), KEY_COLOR)
        return img

    heights = []
    for seg, f, _c in blocks:
        bbox = f.getbbox(seg) or (0, 0, 10, 10)
        heights.append(bbox[3] - bbox[1])
    width = max(int(f.getlength(s)) for s, f, _c in blocks)
    total_h = sum(heights) + line_gap * (len(blocks) - 1)

    img = Image.new("RGB", (width + pad * 2, total_h + pad * 2), KEY_COLOR)
    d = ImageDraw.Draw(img)
    y = pad
    for (seg, f, color), h in zip(blocks, heights):
        bbox = f.getbbox(seg) or (0, 0, 10, 10)
        d.text((pad, y - bbox[1]), seg, font=f, fill=color,
               stroke_width=max(2, size // 14), stroke_fill=(0, 0, 0))
        y += h + line_gap
    return img


# ----------------------------------------------------------------------------
# 字幕窗
# ----------------------------------------------------------------------------

class SubtitleWindow:
    """桌面置顶、背景透明、默认鼠标穿透的字幕窗。"""

    def __init__(self, master: tk.Misc, cfg: dict):
        self.cfg = cfg
        d = cfg.get("display", {})
        self.font_size = int(d.get("font_size", 32))
        self.source_size = int(d.get("source_size", 19))
        self.show_source = bool(d.get("show_source", True))
        self.position = d.get("position", "bottom")
        self.margin_bottom = int(d.get("margin_bottom", 90))
        self.history_lines = int(d.get("history_lines", 2))
        self.max_width = int(d.get("max_text_width", 1100))
        self.click_through = bool(d.get("click_through", True))
        self.opacity = float(d.get("opacity", 0.92))

        self.win = tk.Toplevel(master)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=KEY_COLOR)
        try:
            self.win.attributes("-transparentcolor", KEY_COLOR)
        except Exception as e:
            log.warning("透明色设置失败: %s", e)
        self.win.attributes("-alpha", self.opacity)

        self.label = tk.Label(self.win, bg=KEY_COLOR, borderwidth=0, highlightthickness=0)
        self.label.pack()
        self.photo = None
        self.win.withdraw()
        self._apply_exstyle()

    # -- 样式 --
    def apply_settings(self, cfg: dict) -> None:
        d = cfg.get("display", {})
        self.font_size = int(d.get("font_size", self.font_size))
        self.source_size = int(d.get("source_size", self.source_size))
        self.show_source = bool(d.get("show_source", self.show_source))
        self.position = d.get("position", self.position)
        self.margin_bottom = int(d.get("margin_bottom", self.margin_bottom))
        self.history_lines = int(d.get("history_lines", self.history_lines))
        self.max_width = int(d.get("max_text_width", self.max_width))
        self.click_through = bool(d.get("click_through", self.click_through))
        self.opacity = float(d.get("opacity", self.opacity))
        try:
            self.win.attributes("-alpha", self.opacity)
        except Exception:
            pass
        self._apply_exstyle()

    def _apply_exstyle(self) -> None:
        try:
            hwnd = ctypes.c_void_p(self.win.winfo_id())
            root = _user32.GetAncestor(hwnd, GA_ROOT)
            if root:
                hwnd = root
            style = _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
            style |= WS_EX_LAYERED | WS_EX_TOOLWINDOW
            if self.click_through:
                style |= WS_EX_TRANSPARENT
            else:
                style &= ~WS_EX_TRANSPARENT
            _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ctypes.c_longlong(style))
        except Exception as e:
            log.warning("设置窗口样式失败: %s", e)

    # -- 显示 --
    def show(self, history: List[Tuple[str, str]], draft: Optional[str]) -> None:
        """history: [(原文, 译文)]；draft: 识别中的原文（未翻译）"""
        rows: List[Tuple[str, str, int, Tuple[int, int, int]]] = []
        hist = history[-self.history_lines:] if self.history_lines > 0 else []
        for src, tgt in hist:
            if self.show_source and src:
                rows.append((src, FONT_JA, self.source_size, (168, 178, 196)))
            if tgt:
                rows.append((tgt, FONT_CN, self.font_size, (255, 255, 255)))
        if draft:
            rows.append((draft, FONT_JA, self.source_size, (150, 205, 255)))

        img = render_rows(rows, self.max_width)
        self.photo = ImageTk.PhotoImage(img)
        self.label.config(image=self.photo)
        self.label.image = self.photo
        self.win.update_idletasks()

        w, h = img.width, img.height
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        if self.position == "top":
            y = 60
        elif self.position == "center":
            y = max(0, (sh - h) // 2)
        else:
            y = max(0, sh - h - self.margin_bottom)
        self.win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self._apply_exstyle()
        try:
            self.win.attributes("-transparentcolor", KEY_COLOR)
        except Exception:
            pass
        try:
            self.win.deiconify()
            self.win.lift()
        except Exception:
            pass

    def hide(self) -> None:
        try:
            self.win.withdraw()
        except Exception:
            pass


# ----------------------------------------------------------------------------
# 主程序
# ----------------------------------------------------------------------------

class App:
    def __init__(self, cfg_path: Optional[str] = None):
        self.cfg_path = Path(cfg_path) if cfg_path else APP_DIR / "config.json"
        self.cfg = load_config(self.cfg_path)
        setup_logging(self.cfg.get("log_file", "产出/log.txt"))
        log.info("=" * 50)
        log.info("实时翻译字幕窗 启动")

        self.q_asr: "queue.Queue[tuple]" = queue.Queue()
        self.q_tr: "queue.Queue[tuple]" = queue.Queue()

        self.history: List[Tuple[str, str]] = []
        self.draft: Optional[str] = None
        self.running = False
        self._stop_evt = threading.Event()
        self._threads: List[threading.Thread] = []
        self.capture: Optional[AudioCapture] = None
        self.recognizer: Optional[Recognizer] = None
        self.translator: Optional[Translator] = None
        self.devices = list_loopback_devices()
        self.stat = {"segments": 0, "translated": 0, "errors": 0}
        self._seger: Optional[StreamSegmenter] = None
        self._seg_lock = threading.Lock()
        self._last_content = 0.0

        self._build_ui()
        self._apply_cfg_to_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.after(60, self._poll)
        self.root.after(200, self._tick_status)

    # ---------------- UI ----------------
    def _build_ui(self) -> None:
        self.root = tk.Tk()
        self.root.title("实时翻译字幕窗")
        self.root.geometry("430x560")
        self.root.minsize(430, 480)
        self.root.configure(bg="#1E2128")

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        pad = 10
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=pad, pady=(pad, 4))
        self.btn_toggle = ttk.Button(top, text="▶ 开始", command=self.toggle)
        self.btn_toggle.pack(side="left")
        ttk.Button(top, text="清空字幕", command=self.clear_sub).pack(side="left", padx=6)
        ttk.Button(top, text="设置保存", command=self.save_settings).pack(side="left")

        self.status_var = tk.StringVar(value="状态：未开始")
        ttk.Label(self.root, textvariable=self.status_var, background="#1E2128",
                  foreground="#C9D1D9").pack(fill="x", padx=pad, pady=(0, 6))

        # 设备
        box = self._group("音频来源")
        self.dev_var = tk.StringVar()
        names = [("%d | %s" % (i, n)) for i, n in self.devices] or ["（未找到环回设备）"]
        self.cb_dev = ttk.Combobox(box, state="readonly", values=names)
        self.cb_dev.pack(fill="x")
        self.cb_dev.bind("<<ComboboxSelected>>", lambda e: self._on_device_change())

        # 识别
        box = self._group("识别")
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="语言").pack(side="left")
        self.cb_lang = ttk.Combobox(row, state="readonly", width=8,
                                    values=["日语", "中文", "英语", "自动"])
        self.cb_lang.pack(side="left", padx=(4, 12))
        ttk.Label(row, text="模型").pack(side="left")
        self.cb_model = ttk.Combobox(row, state="readonly", width=16,
                                     values=["自动（推荐）", "faster-whisper-base", "faster-whisper-small"])
        self.cb_model.pack(side="left", padx=(4, 0))
        self.var_draft = tk.BooleanVar(value=True)
        ttk.Checkbutton(box, text="边说边出半成品（原文）", variable=self.var_draft).pack(anchor="w")

        # 翻译
        box = self._group("翻译")
        self.cb_tmodel = ttk.Combobox(box, state="readonly",
                                     values=["deepseek-ai/DeepSeek-V4.1-Flash",
                                             "deepseek-ai/DeepSeek-V3.2",
                                             "deepseek-ai/DeepSeek-V4-Flash"])
        self.cb_tmodel.pack(fill="x")
        self.tr_status = tk.StringVar(value="")
        ttk.Label(box, textvariable=self.tr_status, background="#1E2128",
                  foreground="#8B949E").pack(anchor="w")

        # 显示
        box = self._group("显示")
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="字号").pack(side="left")
        self.sp_font = ttk.Spinbox(row, from_=16, to=64, width=6)
        self.sp_font.pack(side="left", padx=(4, 12))
        ttk.Label(row, text="位置").pack(side="left")
        self.cb_pos = ttk.Combobox(row, state="readonly", width=8,
                                   values=["底部", "顶部", "居中"])
        self.cb_pos.pack(side="left", padx=(4, 0))

        row2 = ttk.Frame(box)
        row2.pack(fill="x", pady=(6, 0))
        ttk.Label(row2, text="透明度").pack(side="left")
        self.sp_opacity = ttk.Spinbox(row2, from_=30, to=100, width=6)
        self.sp_opacity.pack(side="left", padx=(4, 12))
        ttk.Label(row2, text="历史句数").pack(side="left")
        self.sp_hist = ttk.Spinbox(row2, from_=0, to=6, width=6)
        self.sp_hist.pack(side="left", padx=(4, 0))

        self.var_show_src = tk.BooleanVar(value=True)
        self.var_through = tk.BooleanVar(value=True)
        self.var_save = tk.BooleanVar(value=True)
        row3 = ttk.Frame(box)
        row3.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(row3, text="显示原文", variable=self.var_show_src).pack(side="left")
        ttk.Checkbutton(row3, text="鼠标穿透", variable=self.var_through).pack(side="left", padx=12)
        ttk.Checkbutton(row3, text="存字幕文件", variable=self.var_save).pack(side="left")

        box = self._group("统计")
        self.stat_var = tk.StringVar(value="识别 0 段 ｜ 翻译 0 句 ｜ 错误 0")
        ttk.Label(box, textvariable=self.stat_var, background="#1E2128",
                  foreground="#8B949E").pack(anchor="w")

        self.log_var = tk.StringVar(value="")
        lb = tk.Label(self.root, textvariable=self.log_var, background="#16181D",
                      foreground="#6E7681", font=("Consolas", 9), anchor="w",
                      justify="left", wraplength=400)
        lb.pack(fill="both", expand=True, padx=pad, pady=(4, pad))

    def _group(self, title: str) -> ttk.Frame:
        f = ttk.LabelFrame(self.root, text=title)
        f.pack(fill="x", padx=10, pady=4)
        return f

    def _apply_cfg_to_ui(self) -> None:
        c = self.cfg
        idx = None
        dev = c.get("capture", {}).get("device")
        for i, (di, _n) in enumerate(self.devices):
            if di == dev:
                idx = i
                break
        if idx is None and self.devices:
            idx = 0
        if idx is not None:
            self.cb_dev.current(idx)
        lang = c.get("asr", {}).get("language", "ja")
        self.cb_lang.set({"ja": "日语", "zh": "中文", "en": "英语"}.get(lang, "自动"))
        mdl = c.get("asr", {}).get("model", "faster-whisper-base")
        self.cb_model.set("自动（推荐）" if c.get("asr", {}).get("auto_model", True) else mdl)
        self.var_draft.set(bool(c.get("asr", {}).get("live_draft", True)))
        self.cb_tmodel.set(c.get("translate", {}).get("model", "deepseek-ai/DeepSeek-V4.1-Flash"))
        d = c.get("display", {})
        self.sp_font.delete(0, "end")
        self.sp_font.insert(0, str(d.get("font_size", 32)))
        self.sp_opacity.delete(0, "end")
        self.sp_opacity.insert(0, str(int(float(d.get("opacity", 0.92)) * 100)))
        self.sp_hist.delete(0, "end")
        self.sp_hist.insert(0, str(d.get("history_lines", 2)))
        self.cb_pos.set({"bottom": "底部", "top": "顶部", "center": "居中"}.get(
            d.get("position", "bottom"), "底部"))
        self.var_show_src.set(bool(d.get("show_source", True)))
        self.var_through.set(bool(d.get("click_through", True)))
        self.var_save.set(bool(c.get("save", {}).get("enabled", True)))
        self.sub = SubtitleWindow(self.root, c)

    # ---------------- 配置回写 ----------------
    def save_settings(self) -> None:
        c = self.cfg
        try:
            sel = self.cb_dev.current()
            if sel and "|" in sel:
                c.setdefault("capture", {})["device"] = int(sel.split("|")[0].strip())
        except Exception:
            pass
        lang = {"日语": "ja", "中文": "zh", "英语": "en", "自动": ""}.get(self.cb_lang.get(), "ja")
        c.setdefault("asr", {})["language"] = lang
        mdl = self.cb_model.get()
        if mdl == "自动（推荐）":
            c["asr"]["auto_model"] = True
        else:
            c["asr"]["auto_model"] = False
            c["asr"]["model"] = mdl
        c["asr"]["live_draft"] = bool(self.var_draft.get())
        c.setdefault("translate", {})["model"] = self.cb_tmodel.get() or c["translate"].get("model")
        d = c.setdefault("display", {})
        d["font_size"] = int(self.sp_font.get() or 32)
        d["opacity"] = min(1.0, max(0.3, int(self.sp_opacity.get() or 92) / 100.0))
        d["history_lines"] = int(self.sp_hist.get() or 2)
        d["position"] = {"底部": "bottom", "顶部": "top", "居中": "center"}.get(
            self.cb_pos.get(), "bottom")
        d["show_source"] = bool(self.var_show_src.get())
        d["click_through"] = bool(self.var_through.get())
        c.setdefault("save", {})["enabled"] = bool(self.var_save.get())
        save_config(c, self.cfg_path)
        self.sub.apply_settings(c)
        self._refresh_display()
        self._say("设置已保存")

    def _on_device_change(self) -> None:
        self.save_settings()

    # ---------------- 运行控制 ----------------
    def toggle(self) -> None:
        if self.running:
            self.stop()
        else:
            self.start()

    def start(self) -> None:
        if self.running:
            return
        self.save_settings()
        acfg = self.cfg["asr"]
        device = acfg.get("device", "cpu")
        compute = acfg.get("compute_type", "int8")
        model_name = acfg.get("model", "faster-whisper-base")
        if acfg.get("auto_model", True):
            # 实测本机 CPU int8：small RTF 0.14（19.5 秒音频 2.6 秒），留足实时余量且识别更准；
            # GPU 再快也不会更好，所以默认一律 small。嫌慢可在面板手动切 base。
            model_name = "faster-whisper-small"
        self.cfg["asr"]["model"] = model_name
        try:
            model_dir = resolve_model_dir(self.cfg)
        except Exception as e:
            messagebox_error(self.root, "模型找不到", str(e))
            return
        try:
            self.recognizer = Recognizer(
                model_dir,
                device=device,
                compute_type=compute,
                language=acfg.get("language", "ja") or None,
                beam_size=int(acfg.get("beam_size", 1)),
                prompt=acfg.get("initial_prompt", "") or "",
            )
        except Exception as e:
            log.error("识别模型加载失败: %s", e)
            messagebox_error(self.root, "识别模型加载失败", str(e))
            return
        if self.recognizer.device != device:
            self._say("⚠ %s 不可用，已回退 CPU（%s）" % (device, self.recognizer.device))

        key = get_api_key(self.cfg)
        self.translator = Translator(
            base_url=self.cfg["translate"].get("base_url", "https://api.siliconflow.cn/v1"),
            model=self.cfg["translate"].get("model", "deepseek-ai/DeepSeek-V3.2"),
            api_key=key,
            target_lang=self.cfg["translate"].get("target_lang", "zh"),
            timeout_s=int(self.cfg["translate"].get("timeout_s", 25)),
            retries=int(self.cfg["translate"].get("retries", 3)),
        )
        if not self.translator.ready:
            self._say("⚠ 没有拿到 API Key，翻译不会工作")

        dev = self.cfg.get("capture", {}).get("device")
        self.capture = AudioCapture(device_index=dev)
        try:
            self.capture.start()
        except Exception as e:
            messagebox_error(self.root, "音频设备打不开", str(e))
            return

        self._stop_evt.clear()
        self._threads = [
            threading.Thread(target=self._asr_worker, daemon=True, name="asr"),
            threading.Thread(target=self._tr_worker, daemon=True, name="tr"),
        ]
        for t in self._threads:
            t.start()
        self.running = True
        self.btn_toggle.config(text="■ 停止")
        self._say("运行中：%s" % (self.devices[0][1] if self.devices else "默认设备"))

    def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        self._stop_evt.set()
        if self.capture:
            # 停止前把剩余音频灌进去，切出最后一段
            if self.capture.active:
                time.sleep(0.2)
                try:
                    rest = self.capture.read(timeout=0.2)
                    if rest is not None and self.recognizer:
                        with self._seg_lock:
                            seger = self._seger
                            segs = seger.push(rest) if seger is not None else []
                            tail = seger.flush() if seger is not None else None
                        if tail is not None:
                            segs = list(segs) + [tail]
                        for s in segs:
                            text = self.recognizer.transcribe(s.audio)
                            if text:
                                self.q_asr.put(("final", s, text))
                except Exception as e:
                    log.warning("收尾识别失败: %s", e)
            self.capture.stop()
        self.btn_toggle.config(text="▶ 开始")
        self._say("已停止")

    def quit(self) -> None:
        self.stop()
        try:
            save_config(self.cfg, self.cfg_path)
        except Exception:
            pass
        self.root.destroy()

    def clear_sub(self) -> None:
        self.history.clear()
        self.draft = None
        self.sub.hide()
        self._say("字幕已清空")

    # ---------------- 工作线程 ----------------
    def _asr_worker(self) -> None:
        seg_cfg = self.cfg.get("segment", {})
        seger = StreamSegmenter(
            min_silence_s=float(seg_cfg.get("min_silence_s", 0.45)),
            max_seg_s=float(seg_cfg.get("max_seg_s", 6.0)),
            min_seg_s=float(seg_cfg.get("min_seg_s", 0.3)),
            pad_s=float(seg_cfg.get("pad_s", 0.12)),
            min_utterance_s=float(seg_cfg.get("min_utterance_s", 1.2)),
            abs_gate=float(seg_cfg.get("noise_gate", 0.008)),
            noise_ratio=float(seg_cfg.get("noise_ratio", 2.5)),
        )
        self._seger = seger
        draft_on = bool(self.cfg.get("asr", {}).get("live_draft", True))
        draft_interval = float(self.cfg.get("asr", {}).get("draft_interval_s", 1.2))
        last_draft = 0.0
        while not self._stop_evt.is_set():
            chunk = self.capture.read(timeout=0.3) if self.capture else None
            if chunk is None:
                continue
            try:
                with self._seg_lock:
                    segs = seger.push(chunk)
                for s in segs:
                    text = self.recognizer.transcribe(s.audio) if self.recognizer else ""
                    if not text:
                        continue
                    if is_hallucination(text):
                        log.info("丢弃幻觉片段: %s", text[:40])
                        continue
                    self.q_asr.put(("final", s, text))
            except Exception as e:
                log.error("切段/识别异常: %s", e)

            now = time.time()
            if draft_on and self.recognizer and now - last_draft >= draft_interval:
                pend = seger.pending()
                if len(pend) >= SR * 1.2:
                    last_draft = now
                    tail = pend[-SR * 6:] if len(pend) > SR * 6 else pend
                    try:
                        t = self.recognizer.transcribe(tail, fast=True)
                        if t and not is_hallucination(t):
                            self.q_asr.put(("draft", None, t))
                    except Exception as e:
                        log.warning("半成品识别失败: %s", e)

    def _tr_worker(self) -> None:
        while not self._stop_evt.is_set():
            try:
                item = self.q_asr.get(timeout=0.5)
            except queue.Empty:
                continue
            kind, _seg, text = item
            if kind != "final" or not text:
                continue
            if not self.translator:
                continue
            zh = self.translator.translate(text)
            if not zh:
                self.stat["errors"] += 1
                zh = ""
            else:
                self.stat["translated"] += 1
            self.q_tr.put((text, zh))

    # ---------------- 主线程轮询 ----------------
    def _poll(self) -> None:
        try:
            while True:
                kind, _seg, text = self.q_asr.get_nowait()
                if kind == "final":
                    self.stat["segments"] += 1
                    self.draft = None
                else:
                    self.draft = text
        except queue.Empty:
            pass
        try:
            while True:
                src, tgt = self.q_tr.get_nowait()
                self.history.append((src, tgt))
                if len(self.history) > 200:
                    self.history.pop(0)
                self._write_log(src, tgt)
        except queue.Empty:
            pass
        self._refresh_display()
        self.root.after(60, self._poll)

    def _refresh_display(self) -> None:
        now = time.time()
        if self.history or self.draft:
            self.sub.show(self.history, self.draft)
            self._last_content = now
        else:
            # 没声音一段时间后自动隐藏字幕窗，别一直浮在视频上挡画面
            hide_after = float(self.cfg.get("display", {}).get("hide_after_s", 15))
            if self._last_content and now - self._last_content > hide_after:
                self.sub.hide()
        self.stat_var.set("识别 %d 段 ｜ 翻译 %d 句 ｜ 错误 %d" % (
            self.stat["segments"], self.stat["translated"], self.stat["errors"]))

    def _tick_status(self) -> None:
        if self.running:
            self.status_var.set("状态：● 运行中　（%s）" % (
                "有字幕" if (self.history or self.draft) else "等待声音"))
        else:
            self.status_var.set("状态：未开始")
        self.root.after(400, self._tick_status)

    def _say(self, msg: str) -> None:
        self.log_var.set(msg)
        log.info(msg)

    def _write_log(self, src: str, tgt: str) -> None:
        if not self.cfg.get("save", {}).get("enabled", True):
            return
        try:
            d = resolve_path(self.cfg["save"].get("dir", "产出/字幕"))
            d.mkdir(parents=True, exist_ok=True)
            fp = d / (time.strftime("%Y-%m-%d") + ".txt")
            ts = time.strftime("%H:%M:%S")
            with fp.open("a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (ts, src))
                if tgt:
                    f.write("          %s\n" % tgt)
        except Exception as e:
            log.warning("写字幕文件失败: %s", e)

    def run(self) -> None:
        self.root.mainloop()


def messagebox_error(parent, title: str, msg: str) -> None:
    from tkinter import messagebox
    try:
        messagebox.showerror(title, msg, parent=parent)
    except Exception:
        log.error("%s: %s", title, msg)


def main() -> None:
    ap = argparse.ArgumentParser(description="实时翻译字幕窗")
    ap.add_argument("--config", default=None, help="配置文件路径")
    args = ap.parse_args()
    App(args.config).run()


if __name__ == "__main__":
    main()

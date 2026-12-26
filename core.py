# -*- coding: utf-8 -*-
"""core.py —— 实时翻译字幕窗 · 引擎层

链路：WASAPI 环回采集 → 能量VAD流式切段 → faster-whisper 识别 → DeepSeek 翻译 → PIL 字幕渲染

本文件不含 GUI 主循环（见 main.py）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np

APP_DIR = Path(__file__).resolve().parent
SR = 16000  # 识别统一采样率

log = logging.getLogger("sub")


# ----------------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "capture": {
        "device": None,       # loopback 设备索引，None = 系统默认输出设备
        "chunk_frames": 2048,
    },
    "asr": {
        "model": "faster-whisper-base",
        "models_root": "../261013_口播录音转文字工具/models",
        "device": "cpu",            # cpu / cuda
        "compute_type": "int8",     # cpu 用 int8；cuda 用 float16
        "auto_model": True,         # 按算力自动选模型：GPU→small，CPU→base
        "language": "ja",
        "beam_size": 1,
        "live_draft": True,          # 段未结束时先给半成品字幕
        "draft_interval_s": 1.0,
    },
    "translate": {
        "enabled": True,
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "deepseek-ai/DeepSeek-V3.2",
        "api_key": "",               # 留空则从本地密钥文件读
        "key_file": "",
        "target_lang": "zh",         # zh = 日译中；ja = 中译日
        "source_lang": "ja",
        "context_turns": 1,
        "timeout_s": 25,
        "retries": 3,
    },
    "segment": {
        "min_silence_s": 0.40,
        "max_seg_s": 9.0,
        "min_seg_s": 0.30,
        "pad_s": 0.12,
    },
    "display": {
        "font_size": 32,
        "source_size": 19,
        "show_source": True,
        "opacity": 0.92,
        "position": "bottom",        # bottom / top / center
        "margin_bottom": 90,
        "history_lines": 2,          # 保留几句历史
        "click_through": True,       # 鼠标穿透，不挡操作
        "max_text_width": 1100,
    },
    "save": {
        "enabled": True,
        "dir": "产出/字幕",
    },
    "log_file": "产出/log.txt",
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Optional[Path] = None) -> dict:
    path = Path(path) if path else APP_DIR / "config.json"
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # 深拷贝
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            cfg = _deep_merge(cfg, raw)
        except Exception as e:
            log.error("config.json 解析失败，用默认值: %s", e)
    else:
        save_config(cfg, path)
    return cfg


def save_config(cfg: dict, path: Optional[Path] = None) -> None:
    path = Path(path) if path else APP_DIR / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def resolve_path(p: str) -> Path:
    """相对路径按项目根解析"""
    p = Path(p)
    return p if p.is_absolute() else (APP_DIR / p).resolve()


# ----------------------------------------------------------------------------
# 日志
# ----------------------------------------------------------------------------

def setup_logging(log_file: str) -> None:
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        fp = resolve_path(log_file)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(fp, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except Exception:
        pass
    # pythonw 没有 stdout/stderr，加了会在退出时报错
    if sys.stdout is not None:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(sh)


# ----------------------------------------------------------------------------
# API Key（优先 config，其次本地密钥文件）
# ----------------------------------------------------------------------------

_KEY_RE = re.compile(r"sk-[A-Za-z0-9_\-]{16,}")


def read_key_from_file(key_file: str, keyword: str = "硅基") -> Optional[str]:
    """从本地密钥文件汇总文件里找某个服务的 key。
    规则：先定位含关键词的行，再在该行附近找 sk- 开头的 token。
    只取该服务自己那一段，不扫全文（避免拿错别的服务的 key）。"""
    try:
        fp = resolve_path(key_file)
        if not fp.exists():
            return None
        lines = fp.read_text(encoding="utf-8").splitlines()
    except Exception as e:
        log.warning("读密钥文件失败 %s: %s", key_file, e)
        return None

    hits = [i for i, l in enumerate(lines)
            if keyword in l or "iliconflow" in l.lower()]
    for h in hits:
        for j in range(max(0, h - 12), min(len(lines), h + 12)):
            m = _KEY_RE.search(lines[j])
            if m:
                return m.group(0)
    return None


def get_api_key(cfg: dict) -> Optional[str]:
    tcfg = cfg.get("translate", {})
    key = (tcfg.get("api_key") or "").strip()
    if key:
        return key
    return read_key_from_file(tcfg.get("key_file", ""), "硅基")


# ----------------------------------------------------------------------------
# 音频采集（WASAPI 环回）
# ----------------------------------------------------------------------------

try:
    import pyaudiowpatch as _pwaudio
except Exception:  # pragma: no cover
    _pwaudio = None

try:
    import scipy.signal as _spsig
except Exception:  # pragma: no cover
    _spsig = None


_PA_SINGLETON = None
_PA_LOCK = threading.Lock()


def _get_pyaudio():
    """pyaudiowpatch 的 PyAudio 实例必须全局复用，反复创建/销毁会触发 PortAudio 崩溃。"""
    global _PA_SINGLETON
    with _PA_LOCK:
        if _PA_SINGLETON is None:
            _PA_SINGLETON = _pwaudio.PyAudio()
        return _PA_SINGLETON


def list_loopback_devices() -> List[Tuple[int, str]]:
    """列出可录「电脑内部声音」的 WASAPI loopback 设备，默认输出设备排首位。"""
    if _pwaudio is None:
        return []
    try:
        p = _get_pyaudio()
        devs = list(p.get_loopback_device_info_generator())
        out = [(d["index"], d["name"]) for d in devs]
        try:
            default_lp = p.get_default_wasapi_loopback()
            didx = default_lp["index"]
            out = [(didx, default_lp["name"])] + [x for x in out if x[0] != didx]
        except Exception:
            pass
        return out
    except Exception:
        return []


class _Resampler:
    """带缓冲的 resample_poly，避免小块调用产生边界伪影。"""

    def __init__(self, in_rate: int, out_rate: int):
        g = math.gcd(out_rate, in_rate)
        self.up, self.down = out_rate // g, in_rate // g
        self.buf = np.zeros(0, dtype=np.float32)

    def process(self, x: np.ndarray) -> np.ndarray:
        if x.size == 0:
            return x
        self.buf = np.concatenate([self.buf, x])
        n = (len(self.buf) // self.down) * self.down
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        y = _spsig.resample_poly(self.buf[:n], self.up, self.down)
        self.buf = self.buf[n:]
        return y.astype(np.float32)


class AudioCapture:
    """电脑播放声音的实时采集，输出 16kHz 单声道 float32 块。"""

    def __init__(self, device_index: Optional[int] = None, chunk_frames: int = 2048):
        self.device_index = device_index
        self.chunk_frames = chunk_frames
        self.q: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=64)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._stream = None
        self._pa = None
        self.rate = 48000
        self.channels = 2
        self.active = False
        self.last_error = ""

    def start(self) -> None:
        if _pwaudio is None:
            raise RuntimeError("缺少 pyaudiowpatch 库，请运行：python -m pip install pyaudiowpatch")
        if self.active:
            return
        self._stop.clear()
        self.q = queue.Queue(maxsize=64)
        self._pa = _get_pyaudio()
        try:
            dev_index = self.device_index
            if dev_index is None:
                dev_index = self._pa.get_default_wasapi_loopback()["index"]
            dev = self._pa.get_device_info_by_index(dev_index)
            self.rate = int(dev["defaultSampleRate"])
            self.channels = min(2, dev["maxInputChannels"] or 2)
            self._stream = self._pa.open(
                format=_pwaudio.paInt16,
                channels=self.channels,
                rate=self.rate,
                frames_per_buffer=1024,
                input_device_index=dev_index,
                input=True,
            )
        except Exception as e:
            self._stream = None
            self.last_error = str(e)
            raise RuntimeError("打不开环回设备：%s" % e)
        self._thread = threading.Thread(target=self._loop, daemon=True, name="capture")
        self._thread.start()
        self.active = True
        log.info("采集启动：device=%s rate=%d ch=%d", dev_index, self.rate, self.channels)

    def _loop(self) -> None:
        rs = _Resampler(self.rate, SR)
        while not self._stop.is_set():
            try:
                data = self._stream.read(self.chunk_frames, exception_on_overflow=False)
            except Exception as e:
                if not self._stop.is_set():
                    self.last_error = str(e)
                    log.warning("采集读取异常：%s", e)
                break
            arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            if self.channels > 1:
                arr = arr.reshape(-1, self.channels).mean(axis=1)
            out = rs.process(arr)
            if out.size:
                try:
                    self.q.put_nowait(out)
                except queue.Full:
                    # 消费不过来就丢最旧的，保证实时性
                    try:
                        self.q.get_nowait()
                        self.q.put_nowait(out)
                    except Exception:
                        pass

    def read(self, timeout: float = 0.5) -> Optional[np.ndarray]:
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        if self._stream is not None:
            try:
                self._stream.stop_stream()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self.active = False


# ----------------------------------------------------------------------------
# 流式切段（能量 VAD）
# ----------------------------------------------------------------------------

@dataclass
class Segment:
    audio: np.ndarray
    start: float          # 相对本次会话的起始秒
    end: float


class NoiseFloor:
    """滚动噪声底估计。

    看视频时，背景声（音乐/音效/别人的说话声）会把句间停顿填满，
    纯阈值法永远检测不到「停顿」→ 只能靠超长强制切 → 字幕滞后 9 秒以上。

    这里跟踪一个慢速变化的噪声底：明显变低时快速跟随，明显变高时缓慢跟随
    （避免被语音本身污染）。语音阈值 = 噪声底 × 倍数，就能把「回落到背景声
    水平的停顿」识别出来。
    """

    def __init__(self, abs_gate: float = 0.008, ratio: float = 2.5, pct: int = 15):
        self.value: Optional[float] = None
        self.abs_gate = abs_gate
        self.ratio = ratio
        self.pct = pct

    def update(self, rms: np.ndarray) -> None:
        if rms is None or rms.size == 0:
            return
        p = float(np.percentile(rms, self.pct))
        if self.value is None:
            self.value = p
            return
        if p < self.value:
            self.value = 0.5 * self.value + 0.5 * p      # 变安静：快速跟随
        else:
            self.value = 0.97 * self.value + 0.03 * p    # 变吵：慢速跟随

    def thresh(self, rms: np.ndarray) -> float:
        floor = self.value if self.value is not None else self.abs_gate
        t = max(self.abs_gate, floor * self.ratio)
        if rms is not None and rms.size:
            # 再叠一层「相对本段峰值」的下限，防止弱语音被判成静音
            t = max(t, float(np.percentile(rms, 90)) * 0.12)
        return t


class StreamSegmenter:
    """按停顿把连续音频切成句子。

    切点判定：找到第一段「语音」后面跟着 ≥min_silence 的静音 → 在语音末尾(+pad)切开。
    兜底：缓冲超过 max_seg_s 强制切。
    """

    FRAME_MS = 30

    def __init__(self, min_silence_s=0.45, max_seg_s=6.0, min_seg_s=0.3, pad_s=0.12,
                 min_utterance_s=1.2, sr=SR, abs_gate=0.008, noise_ratio=2.5):
        self.sr = sr
        self.min_silence_s = min_silence_s
        self.max_seg_s = max_seg_s
        self.min_seg_s = min_seg_s
        self.pad_s = pad_s
        self.min_utterance_s = min_utterance_s
        self.noise = NoiseFloor(abs_gate=abs_gate, ratio=noise_ratio)
        self.buf = np.zeros(0, dtype=np.float32)
        self.clock = 0.0   # 已切出部分的总秒数
        self.total = 0.0   # 累计输入秒数

    # -- 内部 --
    def _frames_rms(self, x: np.ndarray) -> np.ndarray:
        frame = max(1, int(self.sr * self.FRAME_MS / 1000.0))
        n = len(x) // frame
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        blocks = x[:n * frame].reshape(n, frame)
        return np.sqrt(np.mean(blocks * blocks, axis=1))

    @staticmethod
    def _smooth(rms: np.ndarray, k: int = 3) -> np.ndarray:
        """3 帧(90ms)滑动平均，压掉语音里的瞬时低谷，避免一句话被切成碎段。"""
        if rms.size < k:
            return rms
        return np.convolve(rms, np.ones(k) / k, mode="same")

    @staticmethod
    def _threshold(smooth: np.ndarray, abs_gate: float = 0.008, rel_ratio: float = 0.12) -> float:
        """兜底阈值（无噪声底跟踪时用）。

        绝对门限（底噪）：挡住纯静音和极小的环境噪声。
        相对门限（峰值）：用缓冲里的 p90 能量做基准，挡住背景音乐这种
        「一直有声但不是人声」的情况。

        ⚠ 2026-11-01 踩过的坑：一开始用「低分位 × 倍数」当阈值，
        当缓冲里全是语音时，低分位本身就是语音能量 → 阈值高于语音峰值 →
        整段被判成静音丢掉。相对门限必须用**高**分位（p90）当基准。
        """
        if smooth.size == 0:
            return abs_gate
        hi = float(np.percentile(smooth, 90))
        return max(abs_gate, hi * rel_ratio)

    def _has_speech(self, rms: np.ndarray) -> bool:
        if rms.size == 0:
            return False
        s = self._smooth(rms)
        return float(s.max()) > self._threshold(s)

    # -- 对外 --
    def push(self, x: np.ndarray) -> List[Segment]:
        """喂入新音频，返回本次切出的完整段。

        只有两种情况会切：
          1) 检测到「语音 + ≥min_silence 的停顿」→ 在语音末尾(+pad)切开
          2) 缓冲超过 max_seg_s 还没停 → 强制切，防止无限累积
        """
        if x is None or x.size == 0:
            return []
        self.buf = np.concatenate([self.buf, x])
        self.total += len(x) / self.sr
        out: List[Segment] = []

        frame_len = int(self.sr * self.FRAME_MS / 1000.0)
        pad_frames = max(0, int(self.pad_s * 1000 / self.FRAME_MS))
        max_frames = max(4, int(self.max_seg_s * 1000 / self.FRAME_MS))

        while True:
            rms = self._smooth(self._frames_rms(self.buf))
            if rms.size == 0:
                break
            self.noise.update(rms)
            voiced = rms > self.noise.thresh(rms)
            n = len(voiced)

            idx = np.flatnonzero(voiced)
            if idx.size == 0:
                # 全静音：太长就丢掉前面的静音，别让缓冲无限长
                if n > max_frames:
                    self.buf = self.buf[max_frames * frame_len:]
                    self.clock += max_frames * frame_len / self.sr
                    continue
                break

            # 找出所有「长停顿」切点（词间小停顿不算）
            gap = max(1, int(self.min_silence_s * 1000 / self.FRAME_MS))
            cuts: List[int] = []
            i = int(idx[0])
            while i < n:
                j = i
                last_voiced = i
                broke = False
                while j < n:
                    if voiced[j]:
                        last_voiced = j
                        j += 1
                    elif (j - last_voiced) > gap:
                        cuts.append(last_voiced)
                        broke = True
                        break
                    else:
                        j += 1
                if not broke:
                    cuts.append(n - 1)   # 语音一直持续到缓冲末尾
                    break
                i = j

            # 选第一个「够长」的切点；短句跳过，并进下一句一起出
            # （早期版本遇到短句就 break 掉整个循环 → 永远切不出来，
            #   实测前 11.8 秒一段字幕都没有）
            cut_frame = -1
            prev = -1
            for c in cuts:
                seg_len = (c - prev) * frame_len / self.sr
                if seg_len >= self.min_utterance_s:
                    cut_frame = min(n, c + 1 + pad_frames)
                    break
                prev = c
            if cut_frame < 0:
                if n >= max_frames:
                    cut_frame = max_frames     # 超长兜底强切
                else:
                    break                      # 还没攒够，继续等

            end_sample = min(len(self.buf), cut_frame * frame_len)
            seg_audio = self.buf[:end_sample]
            start = self.clock
            end = self.clock + end_sample / self.sr
            self.buf = self.buf[end_sample:]
            self.clock = end

            if seg_audio.size / self.sr >= self.min_seg_s and self._has_speech(self._frames_rms(seg_audio)):
                out.append(Segment(audio=seg_audio, start=start, end=end))
                log.debug("切出段 %.2f-%.2fs (%.1fs)", start, end, end - start)
            if len(self.buf) == 0:
                break
        return out

    def pending(self) -> np.ndarray:
        """当前还没切完的音频（用于半成品字幕）"""
        return self.buf

    def pending_start(self) -> float:
        return self.clock

    def flush(self) -> Optional[Segment]:
        """停止时把没切完的尾巴强制切一段出来（否则最后一句会丢）。"""
        if self.buf.size == 0:
            return None
        seg = Segment(audio=self.buf, start=self.clock, end=self.clock + len(self.buf) / self.sr)
        self.clock = seg.end
        self.buf = np.zeros(0, dtype=np.float32)
        return seg


# ----------------------------------------------------------------------------
# 语音识别
# ----------------------------------------------------------------------------

class Recognizer:
    def __init__(self, model_dir: Path, device="cuda", compute_type="float16",
                 language="ja", beam_size=1, auto_fallback=True, prompt: str = ""):
        from faster_whisper import WhisperModel
        self.model_dir = Path(model_dir)
        self.language = language
        self.beam_size = beam_size
        self.device = device
        self.compute_type = compute_type
        log.info("加载识别模型 %s (device=%s, compute=%s)", self.model_dir.name, device, compute_type)
        t0 = time.time()
        self.model = WhisperModel(str(self.model_dir), device=device,
                                  compute_type=compute_type, cpu_threads=4)
        try:
            # 预热：真正跑一次推理，把 CUDA/cuDNN 缺失这类问题在启动时就暴露，
            # 而不是等到第一句字幕才崩（2026-11-01 踩过：模型加载成功、首次推理才报错）
            self._warmup()
        except Exception as e:
            if device == "cpu" or not auto_fallback:
                raise
            log.warning("设备 %s 不可用（%s），自动回退 CPU int8", device, e)
            self.model = WhisperModel(str(self.model_dir), device="cpu",
                                      compute_type="int8", cpu_threads=4)
            self.device = "cpu"
            self.compute_type = "int8"
            self._warmup()
        log.info("模型就绪 %.1fs（实际 device=%s / %s）", time.time() - t0, self.device, self.compute_type)
        # ⚠ initial_prompt 在短片段上会被模型**当内容复述出来**
        # （实测出现过识别结果里冒出提示词原文「今日はいい天気です」）。
        # 默认不给提示词，日语识别本身已经够好；要开就在 config 里填。
        self._prompt = prompt or None

    def _warmup(self) -> None:
        silence = np.zeros(SR, dtype=np.float32)
        self.model.transcribe(silence, language=self.language or None, beam_size=1,
                              best_of=1, vad_filter=False, without_timestamps=True)

    def transcribe(self, audio: np.ndarray, fast=False) -> str:
        if audio is None or len(audio) < SR * 0.15:
            return ""
        try:
            segs, _ = self.model.transcribe(
                audio,
                language=self.language or None,
                beam_size=1 if fast else self.beam_size,
                best_of=1,
                vad_filter=False,
                condition_on_previous_text=False,
                temperature=0.0,
                no_speech_threshold=0.6,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.4,
                initial_prompt=self._prompt,
                without_timestamps=True,
            )
            return "".join(s.text for s in segs).strip()
        except Exception as e:
            log.error("识别失败: %s", e)
            return ""


MODEL_ALIASES = {
    # 配置里用的名字 → 本地可能的目录名
    "faster-whisper-base": ["faster-whisper-base", "models--Systran--faster-whisper-base"],
    "base": ["faster-whisper-base", "models--Systran--faster-whisper-base"],
    "faster-whisper-small": ["faster-whisper-small"],
    "small": ["faster-whisper-small"],
}


def _model_root(p: Path) -> Path:
    """faster-whisper 要的是含 model.bin 的那一层。

    本地 base 模型是 HF 缓存布局：models--Systran--faster-whisper-base/snapshots/<hash>/
    真正的权重在 snapshots 下面，不在缓存根上。
    """
    if (p / "model.bin").exists():
        return p
    snaps = p / "snapshots"
    if snaps.is_dir():
        for s in sorted(snaps.iterdir()):
            if (s / "model.bin").exists():
                return s
    return p


def is_hallucination(text: str) -> bool:
    """识别幻觉检测。

    Whisper 在静音/纯噪声上会自说自话，最典型的就是同一个短句重复几十遍
    （实测出现过「お前は、お前は、…」重复 14 次）。
    这类内容必须丢掉，否则会在字幕窗上刷出乱码。

    判据：句子里某个片段出现 ≥3 次 → 幻觉。
    """
    t = (text or "").strip()
    if not t:
        return True
    parts = [p for p in re.split(r"[、,。．\.!！?？\s]+", t) if p]
    if len(parts) >= 3:
        counts = {}
        for p in parts:
            counts[p] = counts.get(p, 0) + 1
        if max(counts.values()) >= 3:
            return True
    # 整串就是同一个短片段反复（没有标点分隔的情况）
    for n in range(1, 9):
        if len(t) >= n * 3 and t[:n] and t.count(t[:n]) >= 3:
            return True
    return False


def resolve_model_dir(cfg: dict) -> Path:
    acfg = cfg.get("asr", {})
    root = resolve_path(acfg.get("models_root", ""))
    name = acfg.get("model", "faster-whisper-base")
    names = MODEL_ALIASES.get(name, [name])
    roots = [root, APP_DIR / "models", APP_DIR.parent / "261013_口播录音转文字工具" / "models"]
    for r in roots:
        for n in names:
            cand = r / n
            if cand.exists():
                real = _model_root(cand)
                if real != r / names[0]:
                    log.info("模型目录：%s", real)
                return real
    raise FileNotFoundError("找不到识别模型：%s（检查 config.json 的 asr.models_root）" % (root / name))


# ----------------------------------------------------------------------------
# 翻译（硅基流动 OpenAI 兼容接口）
# ----------------------------------------------------------------------------

SYS_ZH = (
    "你是实时字幕翻译员。用户给你一句用语音识别转出的外语口语，你要译成简体中文字幕。\n"
    "规则：\n"
    "1. 只输出译文本身，不要解释、不要引号、不要「译文：」之类的前缀。\n"
    "2. 用自然的中文口语，简洁，保留原句的语气词（嗯、诶、那个、吧）。\n"
    "3. 专有名词（产品名、机构名、人名）用常见中文译名，没有公认译名的保留原文。\n"
    "4. 输入来自语音识别，可能有错字或断句错误，请结合上下文理解，不要照字面硬翻。\n"
    "5. 译文长度控制在原句的 0.8～1.2 倍，别扩写也别省略信息。"
)

SYS_JA = (
    "你是实时字幕翻译员。用户给你一句中文口语，你要译成日文字幕。\n"
    "规则：\n"
    "1. 只输出译文本身，不要解释、不要引号、不要「译文：」之类的前缀。\n"
    "2. 用自然的日文口语（です・ます調 或 口語），保留原句语气词。\n"
    "3. 专有名词保留原文或用常见日文写法。\n"
    "4. 输入来自语音识别，可能有错字，请结合上下文理解。\n"
    "5. 译文长度与原句相当。"
)


class Translator:
    def __init__(self, base_url: str, model: str, api_key: Optional[str],
                 target_lang="zh", timeout_s=25, retries=3):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.target_lang = target_lang
        self.timeout_s = timeout_s
        self.retries = retries
        self.system_prompt = SYS_ZH if target_lang == "zh" else SYS_JA
        self.history: List[Tuple[str, str]] = []   # (原文, 译文)
        self.last_error = ""
        self.call_count = 0

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def _post(self, payload: dict) -> dict:
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.api_key,
                     "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
            return json.loads(r.read().decode("utf-8"))

    @staticmethod
    def _clean(text: str) -> str:
        t = (text or "").strip()
        t = re.sub(r"^(译文|翻译|Translation|訳)\s*[:：]\s*", "", t).strip()
        t = t.strip("「」『』\"'“”")
        t = re.sub(r"\s*\n\s*", " ", t)
        return t.strip()

    def translate(self, text: str) -> str:
        src = (text or "").strip()
        if not src:
            return ""
        if not self.ready:
            self.last_error = "没有可用 API Key"
            return ""
        ctx = self.history[-1:] if self.history else []
        parts = []
        if ctx:
            parts.append("【上一句原文】%s" % ctx[0][0])
            parts.append("【上一句译文】%s" % ctx[0][1])
        parts.append("【待翻译】%s" % src)
        user = "\n".join(parts)

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user},
            ],
            "max_tokens": 512,
            "temperature": 0.2,
            "stream": False,
        }
        last_err = ""
        for attempt in range(self.retries):
            try:
                t0 = time.time()
                r = self._post(payload)
                out = self._clean(r["choices"][0]["message"]["content"])
                self.call_count += 1
                self.last_error = ""
                log.info("翻译完成 %.2fs: %s → %s", time.time() - t0, src[:40], out[:40])
                if out:
                    self.history.append((src, out))
                    if len(self.history) > 6:
                        self.history.pop(0)
                return out
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", "ignore")[:200]
                except Exception:
                    pass
                last_err = "HTTP %s %s" % (e.code, body)
                log.warning("翻译 HTTP 错误（第%d次）: %s", attempt + 1, last_err)
                if e.code in (401, 403):
                    break
            except Exception as e:
                last_err = "%s: %s" % (type(e).__name__, e)
                log.warning("翻译失败（第%d次）: %s", attempt + 1, last_err)
            time.sleep(0.6 * (attempt + 1))
        self.last_error = last_err
        return ""

    def list_models(self) -> List[str]:
        """列出可用模型（面板里下拉选）"""
        if not self.ready:
            return []
        try:
            req = urllib.request.Request(self.base_url + "/models",
                                         headers={"Authorization": "Bearer " + self.api_key})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            return [m["id"] for m in data.get("data", [])]
        except Exception as e:
            log.warning("取模型列表失败: %s", e)
            return []

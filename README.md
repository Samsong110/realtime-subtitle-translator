# Realtime Subtitle Translator — 实时翻译字幕窗

Desktop overlay window for real-time speech recognition and translation subtitles. Captures system audio via WASAPI loopback, transcribes locally with faster-whisper, translates each line, and renders click-through subtitles on screen. Recognition runs fully offline; only the translation request leaves the machine.

**Tech stack:** Python, faster-whisper, pyaudiowpatch (WASAPI loopback), tkinter, Pillow

**Quick start:** Windows 10/11, Python 3.10+; install deps per `启动.bat`, set your translation API key in config, then double-click `启动.bat`.

---

> **一句话**：电脑在放什么，桌面就浮出对应字幕。**主要场景：浏览器里的日语视频 → 日文原文 + 中文字幕。**
> 识别全程本地（不联网不上传音频），只有翻译一句走一次硅基流动 API。

---

## 怎么用

1. 双击 `启动.bat`（桌面「工作台」也能点）
2. 控制面板点 **▶ 开始**（首次要加载模型，约 2 秒）
3. 打开浏览器放视频，字幕自动浮在屏幕底部

字幕窗特性：**白字黑边**、**鼠标穿透**（不挡你点任何东西）、**没声音 15 秒自动消失**（不糊在视频上）。

面板里能调：语言、识别模型、翻译模型、字号、透明度、位置（底部/顶部/居中）、显示原文、鼠标穿透、存字幕文件。

---

## 实测数据（2026-11-01，本机：i7 级 CPU + RTX 3070）

| 环节 | 实测 |
|---|---|
| 识别 `faster-whisper-small` / CPU int8 | **RTF 0.14**（19.5 秒音频 2.6 秒） |
| 翻译 `DeepSeek-V4.1-Flash` | **1.4 ~ 2.6 秒** |
| 端到端字幕滞后 | **约 2 ~ 3 秒** |
| 模型加载 | 0.7 ~ 2.1 秒 |

RTF = 识别耗时 ÷ 音频时长，<1 就跟得上播放。0.14 意味着还有 7 倍余量。

识别质量实测（日本語）：

```
原文：ええ、じゃあまずFedoraの最小構成を見ていきます。次にDNFでパッケージを選んで、ここにチェックを入れます。
识别：ええ、じゃあまずFedoraの最小構成を見ていきます。次にDNFでパッケージを選んで、ここにチェックを入れます。
译文：好的，那么首先我们来看看 Fedora 的最小配置。接下来选择 dnf 包，在这里打勾。
```

---

## 工作原理

```
浏览器播放 → Windows 播放设备
                ↓ WASAPI 环回（pyaudiowpatch）
          16kHz 单声道 → 能量 VAD 流式切段（按停顿断句）
                ↓
        faster-whisper（本地 CPU/GPU）→ 日文原文
                ↓                              ↘ 每 1.5 秒出一版「半成品」原文（不等停顿）
        硅基流动 DeepSeek → 中文字幕
                ↓
     PIL 渲染白字黑边 → tkinter 置顶透明窗（鼠标穿透）
```

- **半成品字幕**：说话过程中就滚动显示日文原文，不等停顿；定稿后中文补上。所以画面上永远有一行日文在跟。
- **翻译带上下文**：每句翻译时附上一句原文+译文，术语和语气更连贯。
- **字幕存文件**：默认写 `产出/字幕/YYYY-MM-DD.txt`，看完视频可以直接复制。

---

## 配置（`config.json`）

| 项 | 默认 | 说明 |
|---|---|---|
| `asr.model` | `faster-whisper-small` | 换 `faster-whisper-base` 更快但更容易错 |
| `asr.device` | `cpu` | 填 `cuda` 可用 GPU（需本机装 CUDA 12 运行库） |
| `asr.language` | `ja` | `ja` / `zh` / `en` / `""`（自动） |
| `translate.model` | `deepseek-ai/DeepSeek-V4.1-Flash` | `V3.2` 更稳但延迟波动大 |
| `segment.min_silence_s` | `0.55` | 断句停顿阈值，调小更碎、调大更整 |
| `segment.min_utterance_s` | `1.2` | 短于此长度的碎片不单独翻译 |
| `display.hide_after_s` | `15` | 没声音多久后字幕窗消失 |

**API Key 不写在项目里**。在 `config.json` 的 `translate.api_key` 手动填自己的 key。

---

## 常见问题

**Q：字幕窗看不见？**
A：三个可能——① 浏览器按了 F11 全屏 / 视频全屏播放，**全屏会盖住置顶窗口**，改用「窗口最大化」或非全屏观看；② 没有声音（选错播放设备了，面板里换一个）；③ 字幕被识别成空（语速太快或音乐太多）。

**Q：抓不到浏览器的声音？**
A：必须抓**系统默认播放设备**。浏览器声音走哪个输出设备，面板就选哪个。蓝牙耳机场景要选耳机的 Loopback。

**Q：识别出来是错的？**
A：切 `faster-whisper-small`（已在用）；日语口音重或背景音乐多时，把 `segment.min_silence_s` 调到 0.7 让断句更保守。

**Q：翻译慢？**
A：换 `DeepSeek-V4.1-Flash`（默认）；DeepSeek 偶尔会排队 5~10 秒，属服务端波动。

**Q：字幕乱码 / 冒出重复句子？**
A：已内置幻觉过滤（同一片段重复 3 次以上丢弃）。仍有漏网的话，把 `asr.live_draft` 关掉，只显示定稿。

---

## 文件

```
261101_实时翻译字幕窗\
├─ 启动.bat            ← 双击这个（纯 ASCII，无中文路径坑）
├─ 调试.bat            ← 带控制台，出错时用
├─ main.py             ← GUI：置顶字幕窗 + 控制面板 + 线程编排
├─ core.py             ← 引擎：采集 / 切段 / 识别 / 翻译 / 渲染
├─ config.json         ← 配置
├─ 产出\log.txt        ← 运行日志
├─ 产出\字幕\          ← 字幕存档（每天一个 txt）
└─ 备注\               ← 测试音频、草稿
```

模型不在本目录，复用 `0_项目\261013_口播录音转文字工具\models\`（base 138MB + small 461MB，已在盘）。改 `config.json` 的 `asr.models_root` 可指向别的模型目录。

---

## 隐私

- **音频不联网**：识别在本机完成，只有识别出的**日文句子文本**发给硅基流动做翻译。
- API Key 只在运行时从本地密钥文件读，**不写进本项目任何文件**。
- 字幕存档只写本地 `产出\字幕\`。

## License

MIT — see [LICENSE](LICENSE).

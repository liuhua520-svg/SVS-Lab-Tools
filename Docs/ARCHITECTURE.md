# SVS Lab Tools — 技术架构与代码剖析报告

> 本报告基于对仓库全量源码（后端 Python ≈ 35,100 行 / 前端 Vue+TS ≈ 26,400 行，共约 61,500 行）
> 的静态阅读整理而成，目的是给后续维护者、贡献者或审阅者提供一份可以按图索骥的架构地图，
> 而不是重复 `README.md` 已有的功能/使用说明。
>
> 关于「本工具做什么」「怎么安装/使用」，请看根目录 `README.md`；本报告只回答
> **「代码是怎么组织的」「每个模块负责什么」「关键算法怎么设计的」「有什么工程上的
> 取舍与坑」**。
>
> **相对早期版本的重大架构变更（2026-08）**：Qwen3-ASR / Qwen3-ForcedAligner 已迁入主进程
> （`.mfa_env`）本地加载；WhisperX 迁出为独立微服务 `whisperx_server.py`（`.whisperx_env`，
> 端口 5854）。主服务端口由历史的 `5000` 调整为 `5850`。`qwen3_server.py` 仅保留为下线
> 提示桩，不再被 launcher 拉起。

---

## 目录

1. [项目定位](#1-项目定位)
2. [系统架构总览](#2-系统架构总览)
3. [目录结构详解](#3-目录结构详解)
4. [后端模块地图](#4-后端模块地图)
5. [前端模块地图](#5-前端模块地图)
6. [核心数据流：五种处理模式](#6-核心数据流五种处理模式)
7. [对齐后端适配器架构（alt_aligners.py 深度剖析）](#7-对齐后端适配器架构alt_alignerspy-深度剖析)
8. [音高处理与工程文件生成引擎（tsubaki_processor.py 深度剖析）](#8-音高处理与工程文件生成引擎tsubaki_processorpy-深度剖析)
9. [多语言音素转换体系](#9-多语言音素转换体系)
10. [文本预处理引擎（text_processor.py）](#10-文本预处理引擎text_processorpy)
11. [字幕子系统](#11-字幕子系统)
12. [TTS 子系统](#12-tts-子系统)
13. [MIDI 处理](#13-midi-处理)
14. [设置系统（app_settings.py）](#14-设置系统app_settingspy)
15. [API 路由总表](#15-api-路由总表)
16. [命令行入口（commandline.py）](#16-命令行入口commandlinepy)
17. [打包与分发](#17-打包与分发)
18. [依赖矩阵与环境隔离设计](#18-依赖矩阵与环境隔离设计)
19. [工程亮点](#19-工程亮点)
20. [已知技术债与可改进点](#20-已知技术债与可改进点)

---

## 1. 项目定位

SVS Lab Tools（内部代号 **Tsubaki**）不是一个歌声合成引擎，而是一座「标注 + 音高提取 +
工程文件生成」的桥梁工具：把「一段音频 + 对应文本」转换成可以直接在 Synthesizer V /
VOCALOID4 / OpenUtau 里打开、继续编辑的工程文件。它的核心价值链是：

```
音频 + 文本  ──强制对齐──▶  .lab（音素级时间戳）
                                   │
                                   ├──F0 提取──▶ 音高曲线
                                   │
                                   ▼
                     工程文件生成（SVP / USTX / VSQX）
```

项目主要面向中文用户（文档、界面默认简体中文），同时对 zh / zh-TW / en / ja / ko /
yue（粤语，仅标注环节）提供不同程度的多语言支持。

---

## 2. 系统架构总览

### 2.1 四进程微服务架构（2026-08 后）

这不是一个单体 Flask 应用，而是 **4 个独立 Python 进程**，彼此通过本地 HTTP 通信：

| 进程 | 脚本 | 端口 | 独立环境目录 | 职责 |
|---|---|---|---|---|
| 主服务 | `backend/app.py` | `127.0.0.1:5850` | `.mfa_env`（发布形态下为 `runtime/mfa_env` 等） | HTTP API 网关、MFA、**Qwen3-ASR / Qwen3-ForcedAligner（进程内本地加载）**、PyWORLD/CREPE/RMVPE、工程文件生成、静态前端托管 |
| WhisperX 服务 | `backend/whisperx_server.py` | `127.0.0.1:5854` | `.whisperx_env` | WhisperX 词级时间戳 ASR / 对齐推理 |
| NeMo 服务 | `backend/nemo_server.py` | `127.0.0.1:5852` | `.nemo_env` | NVIDIA NeMo Forced Aligner（CTC 强制对齐）推理 |
| Qwen3-TTS 服务 | `backend/qwen3tts_server.py` | `127.0.0.1:5853` | `.qwen3tts_env` | Qwen3-TTS 三种模式（CustomVoice / VoiceDesign / VoiceClone）语音合成 |

主服务通过 `requests` 以 HTTP 方式调用另外三个服务（常量在 `app.py`）：

- `_WHISPERX_BASE_URL = "http://127.0.0.1:5854"`
- `_NEMO_BASE_URL = "http://127.0.0.1:5852"`
- `_QWEN3TTS_BASE_URL = "http://127.0.0.1:5853"`

前端始终只与 `:5850` 交互，完全不感知后面还有另外三个进程。

**为什么要拆进程 + 多套独立虚拟环境？**  
NeMo / WhisperX / Qwen3-TTS / 主环境各自对 `transformers`、`torch`、`packaging` 等有互斥的硬性要求。历史方案曾是「WhisperX 在主进程、Qwen3 走独立服务」；2026-08 起**反过来**：WhisperX 迁出、Qwen3-ASR/FA 迁入主进程——因为 `qwen-asr` 锁定的 `transformers` 版本与主环境更易协调，而 `whisperx` 对 `transformers==4.39.3` / `faster-whisper` 的约束更难与 qwen 共存。用 HTTP 微服务边界换取「依赖零冲突」，仍是本项目最核心的架构决策。

**已下线**：`backend/qwen3_server.py` 仅打印迁移说明后 `sys.exit(1)`，不再被 `launcher.py` 的 `SERVICES` 列表拉起；旧设置键 `skip_start_qwen3_server` 在读入时会迁移为 `skip_start_whisperx_server`。

### 2.2 进程编排：launcher.py

`launcher.py`（约 731 行）是打包发布形态下的总控进程，职责刻意很「薄」（不 import torch/nemo 等重依赖，PyInstaller 打包体积小）：

- 读取 `backend/settings/app_settings.json` 里的 `skip_start_whisperx_server` /
  `skip_start_nemo_server` / `skip_start_qwen3tts_server`，决定是否拉起对应子进程；
- 用 `subprocess.Popen` 以各自环境解释器分别拉起四个服务（`SERVICES` 列表）：

```text
app        → app.py             + .mfa_env        （永远启动，无 skip_key）
whisperx   → whisperx_server.py + .whisperx_env   （可跳过）
qwen3tts   → qwen3tts_server.py + .qwen3tts_env   （可跳过）
nemo       → nemo_server.py     + .nemo_env       （可跳过）
```

- 轮询 `http://127.0.0.1:5850/api/health` 直到主服务就绪；
- 用 `pywebview` 起原生窗口加载主服务 URL，`pystray` 提供系统托盘；
- 退出时 terminate 已跟踪子进程，并用 `psutil` 按命令行关键字兜底清理孤儿进程（`/restart` 路由会换 PID）。

**Windows Terminal 控制台可见性**：历史上用 `CREATE_NEW_CONSOLE` + `GetConsoleWindow()`/`ShowWindow` 实现「隐藏命令提示符」。在默认终端为 Windows Terminal 的 Win11 上，独立控制台会被 WT 接管，旧句柄隐藏无效。launcher 侧对此有专门注释与适配逻辑，设置页的控制台可见性开关仍按服务区分。

launcher 同时是 **CLI 一次性调用模式**的转发入口：`argv[1] == "cmd"` 时跳过托盘/窗口/四服务常规启动，只把命令转发给 `mfa_env` 下的 `app.py cmd ...`（与 §16 的 `commandline.py` 两端对接）。CLI 路径**不会**自动拉起 whisperx/nemo/qwen3tts；若子命令依赖这些后端，需用户事先启动对应服务。

### 2.3 前后端关系

前端是纯静态 SPA（Vue 3 + Vite 构建产物在 `frontend/dist/`），由 `app.py` 的前端托管路由直接服务：`/` 与非 `/api/*` 路径返回 `index.html`，由 Vue Router 做客户端路由。开发模式下前端可另跑 Vite dev server，axios 打 `:5850`（`flask-cors` 处理跨域）。

---

## 3. 目录结构详解

```
SVS-Lab-Tools-main/
├─ backend/                     # 4 个 Flask 进程相关代码 + 所有处理逻辑，纯 Python，无 ORM/数据库
│  ├─ app.py                    # 主服务：~65+ 个 /api/* 路由，作业状态机，静态资源托管（默认 :5850）
│  ├─ pipeline.py               # AudioProcessingPipeline：串联 MFA/alt-aligner + F0 + 工程导出
│  ├─ mfa_processor.py          # MFAProcessor：调用 MFA 命令行 + 五语言音素后处理
│  ├─ mfa_utils.py              # MFAChecker / 环境与路径探测
│  ├─ mfa_env_sitecustomize.py  # 部署为 .mfa_env 的 sitecustomize：修复 MFA 子进程中 speechbrain LazyModule 等坑
│  ├─ alt_aligners.py           # 替代对齐后端适配器（WhisperX HTTP / Qwen3 本地 / NeMo HTTP）+ 分块/静音修复，全仓最大文件
│  ├─ tsubaki_processor.py      # F0 后处理 + SVP/USTX/VSQX 工程文件生成引擎
│  ├─ phoneme_converter.py      # IPA → ARPABET/假名/Jyutping/Hangul 等音素转换
│  ├─ f0_extractors.py          # CREPE / RMVPE F0 提取（DIO/Harvest 内置于 tsubaki_processor）
│  ├─ midi_processor.py         # MIDI 导入/导出（含歌词事件）
│  ├─ text_processor.py         # 「优化文本」弹窗的纯字符串转换
│  ├─ dictionary_manager.py     # 用户自定义「单词→音素」词典
│  ├─ tts_processor.py          # TTS 引擎注册表 + 分句 + 强制对齐
│  ├─ subtitle_processor.py     # 字幕识别：音频/视频 → SRT/LRC/TXT/LAB
│  ├─ subtitle_import.py        # 字幕导入：SRT/LRC + 音频 → 逐句切片强制对齐
│  ├─ app_settings.py           # 全局设置、HF 镜像/离线、对齐调优、skip_start_* 
│  ├─ commandline.py            # CLI：不起 HTTP，单次执行即退出
│  ├─ whisperx_server.py        # 独立微服务：WhisperX（:5854）
│  ├─ nemo_server.py            # 独立微服务：NeMo Forced Aligner（:5852）
│  ├─ qwen3tts_server.py        # 独立微服务：Qwen3-TTS（:5853）
│  ├─ qwen3_server.py           # 【已下线】仅打印迁移说明后退出
│  ├─ ffmpeg_locator.py         # 系统 PATH / backend/ffmpeg 便携版定位，并注入进程 PATH
│  ├─ unload_scope.py           # 批处理「用完即卸」延迟卸载作用域（对齐/F0 模型）
│  ├─ requirements.txt          # .mfa_env（主服务，含 qwen-asr 等）
│  ├─ requirements-whisperx.txt # .whisperx_env
│  ├─ requirements-nemo.txt     # .nemo_env
│  ├─ requirements-qwen3tts.txt # .qwen3tts_env
│  ├─ requirements-qwen3.txt    # 【废弃说明】原 qwen3 独立环境依赖清单
│  ├─ dictionary/ / zh_dict/    # 词典与中文相关数据
│
├─ frontend/                    # Vue 3 + TypeScript + Element Plus SPA
│  ├─ src/
│  │  ├─ App.vue                # 顶层布局、主题
│  │  ├─ main.ts / i18n.ts      # 入口；五语言文案（i18n 体量最大）
│  │  ├─ router/index.ts        # 路由（含 /subtitle-align）
│  │  └─ components/
│  │     ├─ MFAProcessor.vue    # 主页：对齐+F0+工程
│  │     ├─ DialogueBatch.vue   # 对话/多轨批处理
│  │     ├─ SubtitleRecognizer.vue / SubtitleEditor.vue / SubtitleAligner.vue / SubtitleWaveform.vue
│  │     ├─ DictionaryManager.vue / EnglishG2P.vue / SettingsPage.vue
│  │     ├─ AudioRecordPreview.vue
│  │     ├─ AboutPage.vue / HelpPage.vue
│  │     └─ useSubtitleHistory.ts / useSubtitleEmbed.ts / batchPreviewReuse.ts
│  └─ dist/                     # npm run build 产物，由 app.py 托管
│
├─ launcher.py                  # 进程编排 + 托盘 + 原生窗口（主端口 5850）
├─ build_launcher.bat           # PyInstaller 打包 launcher
├─ pack_runtime.bat             # conda-pack 生成便携 runtime 环境
├─ setup.bat / setup.sh         # 源码运行：环境安装
├─ run.bat / run.sh             # 源码运行：启动
├─ Docs/                        # 多语言 README、LICENSES、ARCHITECTURE 等
├─ NEMO_ALIGNER_INTEGRATION.md / QWEN3-TTS 相关说明 / ACKNOWLEDGMENT.md
└─ README.md
```

---

## 4. 后端模块地图

按代码规模排序（`wc -l`，约数，以当前仓库为准）：

| 文件 | 行数（约） | 一句话职责 |
|---|---:|---|
| `alt_aligners.py` | 6,112 | WhisperX(HTTP) / Qwen3-ASR·FA(本地) / NeMo(HTTP) 适配器 + 分块/静音/对齐修复 |
| `app.py` | 5,828 | Flask 路由、作业状态机、静态托管 |
| `tsubaki_processor.py` | 4,620 | F0 后处理 + SVP/USTX/VSQX 生成 |
| `phoneme_converter.py` | 2,221 | IPA → 目标音素集 |
| `mfa_processor.py` | 1,878 | MFA 调用 + 五语言音素分配 |
| `tts_processor.py` | 1,747 | TTS 引擎 + 分句 + 对齐 |
| `subtitle_processor.py` | 1,657 | ASR 字幕识别、VAD、导出/压制 |
| `text_processor.py` | 1,521 | 纯文本转换 |
| `commandline.py` | 1,420 | CLI 批处理入口 |
| `pipeline.py` | 1,413 | 五种处理模式编排 |
| `mfa_utils.py` | 1,010 | MFA 环境自检等 |
| `app_settings.py` | 879 | 全局设置持久化 |
| `nemo_server.py` | 793 | NeMo 微服务 |
| `f0_extractors.py` | 751 | CREPE / RMVPE |
| `subtitle_import.py` | 711 | 字幕驱动逐句对齐 |
| `qwen3tts_server.py` | 655 | Qwen3-TTS 微服务 |
| `whisperx_server.py` | 638 | WhisperX 微服务 |
| `dictionary_manager.py` | 477 | 自定义词典 CRUD |
| `midi_processor.py` | 289 | MIDI 解析/生成 |
| `mfa_env_sitecustomize.py` | 240 | MFA 子进程 site 钩子补丁 |
| `ffmpeg_locator.py` | 132 | ffmpeg/ffprobe 定位 |
| `unload_scope.py` | 107 | 批处理延迟卸载 |
| `qwen3_server.py` | 40 | 已下线提示桩 |

模块依赖大致三层：

```
app.py（HTTP / 作业）
   │
   ▼
pipeline.py（选对齐后端 → F0 → 导出）
   │                         │
   ▼                         ▼
mfa_processor.py /      tsubaki_processor.py
alt_aligners.py         （F0 + 工程序列化）
   │                         │
   ▼                         ▼
phoneme_converter.py    f0_extractors.py
dictionary_manager.py
```

`text_processor` / `midi_processor` / `subtitle_*` / `tts_processor` 为相对独立旁支；字幕模块刻意与主 MFA 管线解耦。`unload_scope` 主要被对话批处理用来把「每框加载-卸载」合并为「批边界再卸」。

---

## 5. 前端模块地图

标准 Vue 3 `<script setup>` + Element Plus + Vite；**未引入 Pinia/Vuex**，各页通过 axios 直连 `/api/*`，页面间共享状态很少。

| 路由 | 组件 | 规模（约） | 职责 |
|---|---|---:|---|
| `/` | `MFAProcessor.vue` | 5,510 | 上传音频/文本 → 对齐/F0/工程 → 轮询 → 下载 |
| `/dialogue` | `DialogueBatch.vue` | 5,294 | 多轨/多段对话框批处理（音频或 TTS） |
| `/subtitle` | `SubtitleRecognizer.vue` | 1,437 | ASR 识别字幕 → 编辑/导出 |
| `/subtitle-editor` | `SubtitleEditor.vue` | 1,189 | 字幕可视化编辑 + 波形 |
| `/subtitle-align` | `SubtitleAligner.vue` | 1,252 | 字幕驱动对齐（独立页） |
| `/english-g2p` | `EnglishG2P.vue` | 1,116 | 英文 → ARPABET |
| `/settings` | `SettingsPage.vue` | 1,044 | 模型、镜像、对齐调优、跳过微服务等 |
| `/dictionary` | `DictionaryManager.vue` | 902 | 词典 CRUD |
| `/about`、`/help` | About / Help | 396 / 290 | 关于与帮助 |

另有 `AudioRecordPreview.vue`（录音/预览）、`SubtitleWaveform.vue`、`useSubtitleHistory.ts` / `useSubtitleEmbed.ts` / `batchPreviewReuse.ts` 等支撑组件。`i18n.ts`（约 5,620 行）承载 zh / zh-TW / en / ja / ko。主题为 VOCALOID 风格 teal/purple 明暗双主题（CSS 变量）。

---

## 6. 核心数据流：五种处理模式

`pipeline.py` 中 `AudioProcessingPipeline` 对应 `app.py` 暴露的异步作业（内存 job 表：`set_job` / `get_job` / `request_job_cancel`）：

1. **仅标注（mfa-only）** — `POST /api/pipeline/mfa-only`：只对齐，产出 `.lab`。
2. **完整处理（full）** — `POST /api/pipeline/full`：对齐 → F0 → 工程文件。
3. **仅生成工程（project-only）** — `POST /api/pipeline/project-only`：已有 WAV + LAB/MIDI，跳过对齐。
4. **仅 F0（f0-only）** — `POST /api/pipeline/f0-only`：只提取音高（网页侧重概览；CLI 会落盘 CSV）。
5. **对话批处理（dialogue batch）** — `POST /api/dialogue/process`：多 box 完整流程，合并多轨工程（`build_multitrack_project` / `*_sequenced`）。

旁支复用对齐能力：

- **字幕导入对齐**（`subtitle_import.py`）：SRT/LRC + 整段音频 → 按字幕切分再对齐。
- **TTS 跟读对齐**（`tts_processor.synthesize_and_align`）：合成后再强制对齐得到 `.lab`。

`aligner_backend` 可选：`"mfa"` / `"whisperx"` / `"qwen3_asr"` / `"qwen3_aligner"` / `"nemo_aligner"`，由 `_run_alignment()` 分流到 `MFAProcessor` 或 `alt_aligners.get_aligner(backend).align()`。WhisperX / Qwen3-ASR 等路径对参考文本可更宽松（部分后端允许 text 可选）。

---

## 7. 对齐后端适配器架构（alt_aligners.py 深度剖析）

全仓最大、算法密度最高的文件（约 6,100 行），适配器模式：

```python
class AltAlignerBase:                 # align() 抽象接口
class WhisperXAligner(AltAlignerBase):       # HTTP → :5854 whisperx_server
class Qwen3ASRAligner(AltAlignerBase):       # 主进程内 from qwen_asr 本地加载
class Qwen3ForcedAligner(AltAlignerBase):    # 主进程内本地 FA + 长音频分块
class NeMoForcedAligner(AltAlignerBase):     # HTTP → :5852 nemo_server

def get_aligner(backend, device="auto", **kwargs) -> AltAlignerBase  # 工厂 + 实例缓存
def clear_aligner_cache(backend=None) -> int
def get_alt_aligner_status() -> Dict
```

### 7.1 后处理与纠错（篇幅过半）

| 能力方向 | 典型手段 |
|---|---|
| 句子边界 | 注入句间静音，防止音素粘连 |
| 静音精修 | RMS 能量曲线修正 SIL 边界 |
| CTC 伪影 | 修复首尾被拉伸等 |
| 长音频分块 | 在安静点/句界切分；可用 WhisperX 粗对齐先验，避免纯字数比例在中英混排上跑偏 |
| 拼接 | 分块结果拼回全覆盖时间轴；合并过短 span |
| 粒度 | 词/音节 → 字符/mora 级拆分 |
| 文本对齐 | ASR 字数与参考文本不一致时的重绑定 |

另有 CUDA 可用性探测与 OOM/环境错误自动回退 CPU、模型目录解析（`TSUBAKI_MODELS_DIR` → `backend/models/`）、繁简转换前置（opencc，缺失则跳过）、时间轴间隙自动补 SIL 等工程细节。

### 7.2 导入顺序与 MFA 子进程

主进程内加载 Qwen 相关栈时，仍需注意 `speechbrain` 懒加载与 `librosa`/`inspect` 的交互。MFA 通过**独立子进程**调用（`.mfa_env` 的 `python -m montreal_forced_aligner...`），主进程补丁不会带入；因此提供 `mfa_env_sitecustomize.py`，需安装为环境内 `sitecustomize.py`，在 MFA 子进程启动时自动修补 LazyModule 等路径/探测问题。

### 7.3 历史问题（代码注释与结构中可见）

- Qwen3-FA 中英混排 token 顺序错乱；
- 分块仅靠字符比例误差大 → WhisperX 粗对齐先行；
- NeMo `merge_tokens(blank_id)` 传错导致均匀回退；
- 2026-08：WhisperX ↔ Qwen3 主/从进程对调，消除 transformers 版本死锁。

---

## 8. 音高处理与工程文件生成引擎（tsubaki_processor.py 深度剖析）

`TsubakiProcessor` 承担 **F0 后处理**与 **三种工程格式序列化**。

### 8.1 F0 后处理（`_post_process_f0`）

在开启平滑时大致顺序：清除非有限/越界点 → 短静音间隙 log2 域插值桥接 → 软性尖峰剔除 → 有声段中值滤波 + **log2 频率域**移动平均 → 裁剪回 `[f0_floor, f0_ceil]`。另有八度跳变纠错等（DIO/Harvest 常见倍频/半频误判）。

### 8.2 PyWORLD 子进程隔离

`pw.dio` / `harvest` / `stonemask` 为 C++ 扩展，在部分 Windows 上可能触发无法被 `try/except` 捕获的 Access Violation。`_run_pyworld_isolated()` 用 `multiprocessing` spawn 子进程 + Queue 超时，避免拖死主 Flask 进程；失败时返回可控错误并建议切换 CREPE/RMVPE。

### 8.3 F0 后端

| 方法 | 位置 | 特点 |
|---|---|---|
| DIO / Harvest | tsubaki_processor（隔离子进程） | PyWORLD，速度 vs 精度权衡 |
| CREPE | f0_extractors | torchcrepe，full/tiny，CPU/CUDA |
| RMVPE | f0_extractors | 随包架构 + `rmvpe/` 权重 |

### 8.4 工程文件：三种格式 × 多轨/序列

| 格式 | 软件 | 构建 |
|---|---|---|
| `.svp` | Synthesizer V | 单轨 / multitrack / sequenced（blick ≈ 100ns，与 lab 单位对齐） |
| `.ustx` | OpenUtau | 同上（tick，与 BPM 相关） |
| `.vsqx` | VOCALOID4 | 同上；PIT 曲线按音符边界内平滑，避免跨界毛刺 |

`AudioProcessingConfig` dataclass 贯穿 BPM、F0 方法/设备、平滑、是否导出连续音高曲线、短休止符策略等，并与前端字段对应序列化。

---

## 9. 多语言音素转换体系

1. **`mfa_processor.py`**：MFA 对齐后按语言做词→音素后处理（zh/en/ja/ko/yue 分路径，含片假名读音校验等）。
2. **`phoneme_converter.py`**：IPA → 引擎音素集（日语假名合并、英语 ARPABET/VOCALOID4、数字展开、变音符号剥离等）。
3. **`dictionary_manager.py`**：任意命名用户词典，notation 体系（如 synthesizerv / vocaloid），大小写不敏感查找，JSON/CSV 导入导出。

---

## 10. 文本预处理引擎（text_processor.py）

设计原则：纯文本→纯文本，无落盘、无联网、不依赖对齐。按 zh/en/ja/ko 实现数字读法、符号/百分比/温度/年份、英文大小写与分词规整、按标点/句数换行等。入口 `process_text(...)` 供 `/api/text/optimize` 使用。对齐管线内另有按语种的阿拉伯数字→读法转换（与产品样例一致）。

---

## 11. 字幕子系统

### 11.1 识别 — `subtitle_processor.py`

抽取音轨（ffmpeg）→ VAD 切分 → 转写（如 Qwen3-ASR）→ 间隙合并 → 导出 SRT/LRC/TXT/LAB；支持软字幕封装与硬字幕压制。

### 11.2 导入对齐 — `subtitle_import.py`

解析 SRT/LRC/LAB → 时间轴 → 按设置分组 → 切片 WAV → 逐段强制对齐 → 拼完整 `.lab`。前端有独立页 `SubtitleAligner.vue`（`/subtitle-align`）及对应 API（`/api/subtitle-align/*`、`/api/subtitle-import/*`）。

---

## 12. TTS 子系统

`tts_processor.py` 的 `ENGINES` 注册：

| 引擎 | 方式 | 限制 |
|---|---|---|
| Windows SAPI5 | win32com | 仅 Windows |
| EdgeTTS | edge-tts | 需联网 |
| Qwen3-TTS | HTTP `:5853` | 独立 `qwen3tts_env`；CustomVoice / VoiceDesign / VoiceClone |

能力包括引擎探测、讲述人档案（可存参考音频）、中英日韩分句、`synthesize_and_align`（合成后对齐；可选对齐用半音偏移副本提升对齐准确率，不影响最终输出音高）。

---

## 13. MIDI 处理

`midi_processor.py`：解析音符/BPM/歌词事件；或由音素段生成 MIDI（project-only 等场景可用 MIDI 音高替代 F0 判定，并可用 MIDI 自带 BPM）。基于 `mido`。

---

## 14. 设置系统（app_settings.py）

持久化：`backend/settings/app_settings.json`。

- HF 离线/镜像环境变量同步；
- 各服务控制台可见性；
- 对齐后处理调优参数（供 alt_aligners 读取）；
- TTS 分段长度、Qwen3 batch size、模型规格等；
- `skip_start_whisperx_server` / `skip_start_nemo_server` / `skip_start_qwen3tts_server`；兼容旧键 `skip_start_qwen3_server` 的迁移读取。

---

## 15. API 路由总表

主服务默认 `127.0.0.1:5850`。按功能分组（不完全枚举每个方法）：

| 分组 | 代表路由 |
|---|---|
| 系统 | `/api/health`、`/api/debug/runtime`、`/api/mfa/status`、`/api/aligner/status`、`/api/pipeline/status` |
| 管线 | `/api/pipeline/full`、`mfa-only`、`project-only`、`f0-only`、`/api/pipeline/job/<id>`（及 cancel）、`/api/pipeline/formats` |
| 对话 | `/api/dialogue/process` |
| 词典 | `/api/dictionary`、`/<source>`、entry、export、import |
| 文本 | `/api/text/optimize`、`/api/english/extract-g2p` |
| 设置 | `/api/settings` |
| TTS | engines / status / voices / narrators / preview / synthesize_preview / process |
| 模型 | `/api/mfa/download-model/<language>`、`/api/f0/download-rmvpe` |
| 工作区 | `/api/work-dir/files`、`open`、`download/<path>`、`clear` |
| 字幕识别 | upload / recognize / job / export / split_entry / embed / embed-video / cleanup 等 |
| 字幕对齐 | `/api/subtitle-align/status`、`/api/subtitle-align/run`；`/api/subtitle-import/*` |
| 其它 | `/api/align`、`/api/mfa/process`、`/api/upload`、`/api/cmd/exec` |
| 静态 | `/`、`/<path:path>` → SPA |

耗时任务统一「POST → job_id → GET 轮询 → work-dir 下载」；job 表为进程内字典，重启即丢（符合本地单机工具定位）。

---

## 16. 命令行入口（commandline.py）

与网页、`/api/cmd/exec` **共用同一套** `AudioProcessingPipeline` 与词典/设置/字幕函数，避免双实现分叉。

```
启动器.exe cmd ...  →  launcher 转发 →  mfa_env python app.py cmd ...
python app.py cmd ...                 →  commandline.CmdUI(pipeline).run(...)
POST /api/cmd/exec                    →  拼 argv → run_args(...)
```

CLI **只依赖 mfa_env**；需要 WhisperX/NeMo/Qwen3-TTS 时须自行先启动对应微服务。

主要子命令（含别名）：`mfa-only`（lab）、`f0-only`（pitch，落盘 CSV）、`project-only`、`full`、`subtitle`、`asr-subtitle`、`dialogue-batch`、`dict-*`、`settings-get`/`settings-set`。产物默认 `backend/work/`；`-o` 为额外拷贝；`--json` 输出机器可读结果；退出码 0/1/2。

---

## 17. 打包与分发

- `pack_runtime.bat`：conda-pack 将各 conda/venv 打成可重定位的 `runtime/` 目录（开发环境路径不能直接分发）。
- `build_launcher.bat`：PyInstaller 打包 `launcher.py`（与重型 runtime 解耦）。
- 前端需先 `npm run build` 产出 `dist/`。
- `setup.*` / `run.*`：源码直接跑的安装与启动路径。
- `ffmpeg_locator.py`：优先系统 PATH，其次 `backend/ffmpeg`（及常见解压子目录），并写入进程 PATH，供 WhisperX 等依赖 ffmpeg 的库使用。

发布目录布局由 launcher 注释约定：`backend/`、`frontend/`、`runtime/` 与启动器同级。

---

## 18. 依赖矩阵与环境隔离设计

| 环境 | 关键依赖方向 | 说明 |
|---|---|---|
| `.mfa_env` | MFA、主 Flask、**qwen-asr（进程内）**、PyWORLD、torchcrepe 等 | 主环境；不再强绑 whisperx 的旧 transformers |
| `.whisperx_env` | whisperx / faster-whisper 等 | 独立服务 :5854；`requirements-whisperx.txt` |
| `.nemo_env` | nemo_toolkit[asr]、较新的 torch 等 | 独立服务 :5852；版本上限与其它工具冲突故隔离 |
| `.qwen3tts_env` | qwen-tts、常含 CUDA 版 torch | 独立服务 :5853；Python 版本要求可能与主环境不同 |

`requirements-qwen3.txt` 保留为废弃说明。GPU 相关依赖通常在 requirements 中以注释块提供 CUDA/CPU 选项；默认发布常偏向 CPU-only 以降低安装门槛。许可证见 `ACKNOWLEDGMENT.md` 与 `Docs/LICENSES/`；项目自身 MIT。

---

## 19. 工程亮点

1. **微服务级依赖隔离**：HTTP 边界解决深度学习栈版本互斥；2026-08 按「谁更适合与主环境共存」对调 WhisperX / Qwen3 部署位置。
2. **PyWORLD 原生崩溃隔离**：multiprocessing 防止 AV 拖死主进程。
3. **CUDA OOM/环境错误统一探测与 CPU 回退**（主进程适配器与各微服务各自实现）。
4. **Windows 长路径安全**：文件名裁剪到安全长度，避免后续静默失败。
5. **微服务自重启**：先释放端口再拉新进程、旧进程 `os._exit`，减少 bind 竞态。
6. **任务可取消**：长作业定期检查 cancel 标志。
7. **批处理延迟卸载**（`unload_scope`）：对话多框避免 N 次重复加载对齐/F0 模型。
8. **ffmpeg 便携定位**：不强制用户改系统 PATH。
9. **MFA 子进程 sitecustomize**：专治 speechbrain LazyModule 与 MFA 特征提取交叉误报。

---

## 20. 已知技术债与可改进点

- **缺少自动化测试**：未见成体系的 `tests/` / pytest 配置；`alt_aligners` 等高回归风险模块适合补纯函数单测。
- **超大单文件**：`alt_aligners.py`、`app.py`、`tsubaki_processor.py` 仍占后端大头；`app.py` 路由与作业逻辑可拆 `routes/` / `jobs/`。
- **Job 状态仅内存**：重启丢失；多进程部署需外置队列/存储。
- **前端巨型页面组件**：`MFAProcessor.vue`、`DialogueBatch.vue` 持续膨胀时可拆子组件或引入轻量状态管理。
- **pack 脚本注释与现行 env 名**：部分 bat 注释仍提及历史 `.qwen3_env` / 端口 5000 叙事，以 `launcher.py` 的 `SERVICES` 与 `requirements-whisperx.txt` 为准。
- **CPU-only 默认**：无独显时深度学习对齐/F0 明显偏慢，属易用性与性能的产品取舍。

---

*本报告由静态阅读当前仓库源码整理，未运行/未测试代码行为；如有理解偏差以实际源码为准。*

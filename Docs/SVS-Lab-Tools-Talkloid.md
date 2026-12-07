# SVS Lab Tools 是如何让歌声合成引擎“开口说话”的？

> 本报告基于对 `backend/mfa_processor.py`、`backend/alt_aligners.py`、
> `backend/phoneme_converter.py`、`backend/tsubaki_processor.py`、
> `backend/f0_extractors.py`、`backend/midi_processor.py`、`backend/tts_processor.py`、
> `backend/pipeline.py` 等源码的直接阅读整理而成。**让 Synthesizer V、
> OpenUTAU、VOCALOID 这些为唱歌而生的引擎，去说一句台词，而且听起来要像人在
> 说话，不是在唱一段古怪的旋律**。这个方向在虚拟歌手圈子里有个专门的名字，叫
> “说话调教”，英文/日文语境里常写作 Talkloid。全文所有函数名、字段名均对应仓库
> 当前源码，可按标注位置直接查证。
>
> **相对早期版本的源码对齐说明（2026-08 架构之后）**：替代对齐后端中 WhisperX 已迁出为
> 独立 HTTP 服务（`whisperx_server.py`，`.whisperx_env`，`:5854`），Qwen3-ASR /
> Qwen3-ForcedAligner 在主进程（`.mfa_env`）内本地加载；`alt_aligners.py` /
> `phoneme_converter.py` 等行数与若干实现细节已按当前仓库更新。对话批处理工程生成入口
> `build_multitrack_project()` 实际写入的是**同一音轨上背靠背的独立序列**（非多音轨并行）。

---

## 目录

1. [先说清楚：这个工具要解决的是哪个问题](#1-先说清楚这个工具要解决的是哪个问题)
2. [为什么“让引擎说话”比“让引擎唱歌”难得多](#2-为什么让引擎说话比让引擎唱歌难得多)
3. [全链路总览：从一句台词到一份能“说话”的工程文件](#3-全链路总览从一句台词到一份能说话的工程文件)
4. [第一步：强制对齐 —— 精确到毫秒的说话节奏](#4-第一步强制对齐--精确到毫秒的说话节奏)
5. [第二步：音素翻译 —— 把口语的含混发音也如实翻译出来](#5-第二步音素翻译--把口语的含混发音也如实翻译出来)
6. [第三步：音高提取 —— 保留说话本身连续滑动的语调，而不是把它拉直成音阶](#6-第三步音高提取--保留说话本身连续滑动的语调而不是把它拉直成音阶)
7. [第四步：工程文件序列化 —— 让三家引擎把“说话数据”当乐谱执行](#7-第四步工程文件序列化--让三家引擎把说话数据当乐谱执行)
8. [没有真人录音怎么办：内置 TTS 的“跟读”链路](#8-没有真人录音怎么办内置-tts-的跟读链路)
9. [完整案例：一句日语台词如何变成 VOCALOID4 能“说”出来的样子](#9-完整案例一句日语台词如何变成-vocaloid4-能说出来的样子)
10. [对话批处理：面向配音剧/多句台词场景的批量说话生成](#10-对话批处理面向配音剧多句台词场景的批量说话生成)
11. [这套系统的边界：它做的和不做的](#11-这套系统的边界它做的和不做的)
12. [关键代码位置速查表](#12-关键代码位置速查表)

---

## 1. 先说清楚：这个工具要解决的是哪个问题

Synthesizer V、OpenUTAU、VOCALOID 这三款软件，出厂设定都是“歌声合成引擎”——
它们的声库是按照唱歌的发声方式采样、训练出来的，编辑器的默认交互逻辑也是围绕
“写一段旋律、配一段歌词”设计的。但虚拟歌手社区里长期存在一种更小众、但生命力
很强的玩法：不给它谱曲，而是让它像念台词一样，把一句话原原本本“说”出来——
这就是说话调教。做得好的说话调教作品，听感上跟真人配音几乎没有区别；做得不好的，
一耳朵就能听出是“在按拍子唱字”，而不是在说话。

SVS Lab Tools 的立项目的，就是把说话调教这件本来极度依赖人工、逐音符手描的
精细活，变成一条自动化流水线：**输入一段参考语音（真人录音，或者工具内置的
TTS 临时合成）和对应文本，输出一份三款软件都能直接打开播放的工程文件，虚拟歌手
打开就能把这句话“说”出来**。工具处理过程中涉及的强制对齐、音素转换、音高提取、
文件序列化这几个环节，全部是为了这一个目的服务的——尽可能忠实地把参考语音里
“这是人在说话”的证据保留下来，写进歌声引擎能读懂的数字里。

## 2. 为什么“让引擎说话”比“让引擎唱歌”难得多

这里有一个容易被忽略的反直觉之处：唱歌明明是更复杂的艺术形式，为什么让引擎
“说话”反而更难？

原因出在这些引擎的底层设计假设上。唱歌天然是**量化**的——音高被限定在十二平均
律的音阶格子上，音符时值也大致对齐拍子（四分音符、八分音符……），引擎的编辑器
和默认发音逻辑，都是围绕这套量化假设构建的。而人说话完全不是量化的：

- **音高是连续滑动的**。一句话说出口，音高可能在字与字之间不知不觉地爬升半个
  音，又在下一个字骤然回落，中间没有任何“落在哪个音符上”的概念，陈述句结尾
  下坠、疑问句结尾上扬，这些语调曲线本身就是连续的物理量，不是离散的音阶；
- **节奏是不规则的**。重读的字被拖长，虚词、语气词一带而过，同一句话不同的人
  说，甚至同一个人不同心情说，节奏都不一样，完全不讲究拍子的整齐。

如果只是把一句话的文字打进歌声引擎，让它按默认的自带 G2P（字形转发音）和默认
音高唱出来，出来的效果几乎必然是“字正腔圆、卡在整齐节拍上”——这恰恰是唱歌该有
的样子，而不是说话该有的样子。真正让人一耳朵听出“这是在说话”的，恰恰是那些不
规则、连续、极细微的音高滑动和节奏错落，而这些细节，靠人工在编辑器里一个音符
一个音符手动画出来，是极其庞大的工作量——这正是说话调教这门手艺门槛一直很高的
根本原因，也是 SVS Lab Tools 要用自动化去解决的核心问题。

## 3. 全链路总览：从一句台词到一份能“说话”的工程文件

```
参考语音（真人录音 / 工具内置 TTS 临时合成）+ 对应文本
        │
        ▼
┌─────────────────────────┐
│ ① 强制对齐               │  MFAProcessor / alt_aligners.py
│   拿到“这句话每个字什么     │  → .lab（100ns 精度的时间戳 + 音素/音节/单词标签）
│   时候说出口”的精确节奏     │
└─────────────────────────┘
        │
        ▼
┌─────────────────────────┐
│ ② 音素翻译               │  phoneme_converter.py（+ dictionary_manager）
│   把口语里的连读、无声化    │  → ARPABET / VOCALOID4 专属记号 / 假名合并与去母音化 …
│   等含混发音如实翻译出来   │
└─────────────────────────┘
        │
        ▼
┌─────────────────────────┐
│ ③ 音高提取               │  tsubaki_processor.py + f0_extractors.py
│   提取说话本身连续滑动的   │  → 尽量保留原始语调曲线的自然形态，而非强行拉直
│   语调曲线，不强行量化     │
└─────────────────────────┘
        │
        ▼
┌─────────────────────────┐
│ ④ 工程文件序列化          │  tsubaki_processor.py
│  组装成目标引擎的文件结构  │  → .svp / .ustx / .vsqx
└─────────────────────────┘
        │
        ▼
用户在 Synthesizer V / OpenUTAU / VOCALOID4 里打开，点击播放，
虚拟歌手把这句话“说”出来，而不是“唱”出来
```

`pipeline.py` 里的 `AudioProcessingPipeline`（经 `_run_alignment()`）是①的统一入口；
如果连参考语音都没有，`tts_processor.py::synthesize_and_align()` 会先合成一段
语音再送进同一套对齐逻辑（详见第 8 节）；②③④集中在 `TsubakiProcessor`
（`tsubaki_processor.py`）内部顺序执行。下面逐步拆开看。

## 4. 第一步：强制对齐 —— 精确到毫秒的说话节奏

强制对齐（Forced Alignment）指的是：已知一段音频对应的完整文本内容，反推文本里
每个字/音素分别落在音频的哪个时间区间。这与“语音识别”正好相反——语音识别是不
知道说了什么、靠模型去猜；强制对齐是已经知道说了什么，只求精确的时间戳，因此
能做到比自由识别高得多的时间精度。这一点对说话调教尤其关键：说话的语速本来就
比唱歌快、且经常一带而过，时间戳但凡有几十毫秒的误差，说出来的节奏感就会明显
“不对劲”。

默认后端是 MFA（Montreal Forced Aligner），`mfa_processor.py` 里的
`MFAProcessor` 类调用其命令行工具，输出 TextGrid（词层 + 音素层），随后按语言
分别做后处理：`_process_zh_words` 按拼音音节切分，`_process_en_words` 优先用
MFA 音素层的真实时间戳、缺失时用 G2P 兜底并按音素时长权重表分配时间，
`_process_ja_words` / `_process_ko_words` / `_process_yue_words` 分别处理日语假名
音拍、韩语谚文音节、粤语 Jyutping 音节。

当用户不想装 MFA、或者需要更高精度/更快速度时，可以切换到替代后端
（`alt_aligners.py`，约 6,100 行）：

| 后端 id | 部署方式（当前架构） | 特点 |
|---|---|---|
| `whisperx` | HTTP → `whisperx_server.py`（`.whisperx_env`，`:5854`） | 词级 ASR + 对齐，免装词典 |
| `qwen3_asr` | 主进程 `.mfa_env` 本地加载 `qwen_asr` | 中文/多语种识别精度较高 |
| `qwen3_aligner` | 主进程本地 Qwen3-ForcedAligner | 擅长长音频、中英混排；TTS 跟读默认也走这里 |
| `nemo_aligner` | HTTP → `nemo_server.py`（`.nemo_env`，`:5852`） | NVIDIA CTC 强制对齐 |

（2026-08 起 WhisperX 与 Qwen3 的主/从进程位置对调，以化解 `transformers` 版本互斥；
`qwen3_server.py` 已下线，仅保留提示桩。）

四种替代后端产出的原始时间戳质量参差不齐，文件里大量篇幅是后处理纠错：用音频
RMS 能量曲线精修静音边界、避免相邻句子粘连；长音频分块时尽量让切分点落在句子
边界；可用 WhisperX 粗对齐为后续分块提供先验；把词级时间戳进一步拆到字符/音拍
级——最后这一步尤其重要：如果时间戳只精确到整词整句，生成出来的工程文件里只会有
寥寥几个超长音符，“说话”该有的字与字之间的节奏错落根本无从体现。

这一步最终产出统一格式的 `.lab` 文件：每行是「起始时间(100ns) 结束时间(100ns)
标签」，是后续全部步骤的共同输入——它本质上就是这句话被精确到 100 纳秒量级的
“说话节奏谱”。写入 SVP 等工程文件时，再按 tempo 换算成引擎的 musical time
（见第 7 节）。

## 5. 第二步：音素翻译 —— 把口语的含混发音也如实翻译出来

`.lab` 里的标签不是任何合成引擎能直接识别的音素记号，需要先翻译一遍，这一步在
`phoneme_converter.py`（约 2,200 行）里完成，并由 `TsubakiProcessor` 在生成工程时
通过 `apply_phoneme_mode()` / `phoneme_mode` / `ja_devoiced_phoneme` 等开关接入。
这个环节对说话调教格外重要，因为口语里大量存在连读、吞音、轻声这类现象，如果
翻译时把这些含混发音“纠正”成教科书式标准发音，说出来就会失去口语该有的松弛感，
变成“念课文”而不是“说话”。

**英语**：MFA 输出的 IPA 先转成 ARPABET（`EN_IPA_TO_ARPABET` 等路径，
`word_to_arpabet()`），Synthesizer V 可直接使用 ARPABET。VOCALOID4 用自己的一套
音素符号，`arpabet_to_vocaloid4()` 做进一步转换（去重音数字、元音+尾音 `r` 合并、
词首塞音送气形式等）。整词时间跨度可按 `distribute_arpabet_phones()` 的音素时长
权重细分到每个音素——双元音/长元音权重更高、塞音更短，避免简单平均分配。

**日语**：这是三种语言里跟“口语真实感”关系最直接的一支，因为它牵涉到母音無声化
（去母音化）——说快了的时候，很多音节的元音会整个“消失”，只留下一段清辅音气声，
比如“です”末尾的“す”经常并不完整发出元音 “u”。这是典型的、只有说话（而不是
字正腔圆唱歌）才会自然出现的现象。

实现上，MFA 侧用大写 `I`/`U` 标记无声化元音；`build_ja_hiragana_lab()` /
`build_ja_merged_lab()` 等在合并 C+V 时识别这一点；当 `with_devoiced_phoneme=True`
时，`ja_devoiced_onset_to_vocaloid4(onset, vowel, target=...)` 按**目标引擎**查表：

- **VOCALOID4**：依据官方音素表，き/ひ/ぴ 等在后接 /i/ 等条件下有专属去母音化记号
  （如 `k'` / `C` / `p'`），し/ち 对应 `S` / `tS`，ふ固定 `p\`；多数行（如 す→`s`）
  去母音化只是去掉元音、辅音记号不变。写入 VSQX 的 `<p lock="1">` 时必须用官方记号。
- **Synthesizer V**：按 SVP 罗马字体系，去母音化主要是删元音、辅音记号保持
  `sh`/`ch` 等，不采用 VOCALOID4 的 `S`/`tS`；部分 き/ひ/ぴ、く/ふ/ぷ 在 SVP 侧
  还有“保留元音”的特殊分支（见函数内 `target=="synthesizerv"`）。

**中文/粤语/韩语**：分别按拼音音节、Jyutping、谚文拆分等路径处理，不做与日语同级的
“这一次是否无声化”声学判定。

**用户自定义词典**（`dictionary_manager.py`）：可按词典的 `notation`
（`synthesizerv` / `vocaloid`）覆盖单词发音。在 VSQX 写入逻辑里，**若该段落已算出
`seg.devoiced_phoneme`（本次 LAB 里确实发生了去母音化），会优先写成锁定音素**；
词典与 G2P 兜底发生在“没有去母音化结果”的分支里——也就是说，这一次录音里真实发生的
无声化，优先级高于静态词典规则。延音占位 `-` / `ー` 也会被显式锁定为 `-`，避免
引擎自带 G2P 乱猜。

## 6. 第三步：音高提取 —— 保留说话本身连续滑动的语调，而不是把它拉直成音阶

这一步是整套流程里，跟“让引擎说话而不是唱歌”这个目标关系最直接的一环。

`AudioProcessingConfig.f0_method` 支持四种提取方式：DIO、Harvest（均基于
PyWORLD，走隔离子进程）、CREPE、RMVPE（深度学习，见 `f0_extractors.py`）。
DIO/Harvest 因为是编译好的原生扩展，在部分环境下可能触发操作系统级崩溃
（Access Violation），Python 的 `try/except` 完全无法捕获，因此
`_run_pyworld_isolated()` 把这部分计算放进独立子进程，主进程只通过队列收结果并
设超时——即使子进程被系统杀掉，也只表现为超时提示，不会拖垮整个服务。

原始 F0 曲线要经过 `_post_process_f0()` 后处理：清除越界值、给短促静音间隙做
log2 域插值桥接、剔除可疑高频尖峰、对连续有声段做中值滤波去毛刺，再在 **log2
频率域**（而非线性 Hz 域）做移动平均平滑——半音本身是对数关系，log2 域平滑才不会
出现高音区过平滑、低音区欠平滑的失真；另有 `_correct_octave_errors()` 等修正传统
算法常见的倍频/半频误判。平滑强度由 `f0_smooth_window` 等配置控制；`f0_smooth=False`
时可整段跳过后处理。

这里的关键设计取舍是：每个音符最终对应的**整数音高**（MIDI note），在
`refine_pitch` 开启时，取该音符时间区间内有效 F0 转到半音空间后的**中位数**
（`np.median(midi_vals)`）再取整——没有一个大致的整数音高，工程文件里的“音符”
概念本身就无法成立。但真正体现“说话感”的，是这个整数音高之外**剩下的那部分连续
残差**：F0 相对该音符 nominal tone 的偏差，会以 cents 等形式写入音高曲线字段
（SVP 的 `pitchDelta`、USTX 的 `pitd`、VSQX 的 Pitch Bend 控制器 `P`），而不是被
舍弃或量化掉。正是这条连续残差曲线，让最终播放带着说话时真实的起伏和滑动，而不是
卡在整数音符上的直线。`export_pitch_line` 可关闭曲线导出；关闭 `refine_pitch` 时
音符可固定在 `base_pitch`，曲线仍可存相对偏移（与各格式构建函数注释一致）。

可以说，这一步的核心思路始终是“尽量不把说话的语调掰整齐”，这与常规唱歌场景里
往往需要把音高吸附到乐谱音阶上的处理方向，正好是相反的。

## 7. 第四步：工程文件序列化 —— 让三家引擎把“说话数据”当乐谱执行

三种目标格式在时间单位、音符结构、音高曲线载体上各不相同：

- **Synthesizer V（`.svp`）**  
  - LAB 时间戳以 **100ns** 存储；写入工程时经 tempo 换算为 **musical blicks**
    （每四分音符 705,600,000 blicks，`TempoMap.seconds_to_blicks` 等；恒定 BPM 时
    等价于 `seconds * bpm * 705600000 / 60`）。代码里同时保留
    `_BLICKS_PER_SECOND = 10_000_000` 作为“1 秒 = 1e7 个 100ns 单位”的绝对时间常数，
    与 musical time 换算是两层概念，不要混用。  
  - 每个音符含 `onset` / `duration` / `pitch` / `lyric`，可选 `phonemes` 覆盖自带发音。  
  - 音高曲线：`pitchDelta`，`mode="cubic"`，y 为 **float cents**
    （相对 nominal tone 的偏差 ×100），见 `_build_svp_track_payload`。

- **OpenUTAU（`.ustx`）**  
  - 时间轴为 tick（默认与四分音符 480 相关，经 tempo 换算）。  
  - 日语长音、辅音占位等会规范化成 OpenUTAU 延音记号 `+`。  
  - 音高曲线写在 `voice_part["curves"]` 的 **`pitd`**（单位 cents，约 ±1200），
    **不是**音符内部用于过渡的 `pitch.data`。代码注释记录过真实历史 bug：曾误写
    `pitch.data`，且单位曾用 ×1000 而非正确的 ×100，均已按 cents（×100）修复。

- **VOCALOID4（`.vsqx`）**  
  - 时间轴为 tick。  
  - `<p lock="1">` 可**强制锁定**手工指定音素——若不锁定，用户在编辑器里稍改歌词，
    VOCALOID 可能按自带词典重算发音，去母音化等口语效果会被冲掉；因此锁定对说话
    调教是刚需。日语 `devoiced_phoneme`、词典 ARPABET→VOCALOID4、延音 `-`/`ー` 等
    均走锁定写入路径（见 `_build_vsqx_*` 附近注释）。  
  - 音高：`<cc>` 的 **`S`（Pitch Bend Sensitivity）** 与 **`P`（弯音）** 双通道。
    源码中 `PBS = 13`（半音），`P` 通道按 `offset / PBS * 8190` 映射到约 ±8190。  
  - PIT 曲线另有 `vsqx_pitch_smooth_window`（Hann 窗平滑，与用于音符音高判定的
    `f0_smooth_window` 独立）。当前实现在**绝对音高域**上按 F0 采样是否连续分段平滑，
    并在约 2ms 间隔稠密写点，避免编辑器“保持上一值”造成的宽台阶/锯齿；连续发声
    跨音符时不再把“音符边界”一律当作平滑断点（与更早“仅按音符内平滑”的叙述相比，
    以当前 `_build_vsqx_*` 注释与代码为准）。

三种格式虽然文件结构完全不同，但“整数音符音高怎么从 F0 中位数（或 base_pitch）
算出来、残差怎么进曲线”在 `_build_svp_track_payload` /
`_build_ustx_track_payload` / VSQX 构建路径中保持一致的产品语义，保证同一次处理
导出的节奏感与语调走势一致，只是各自遵循目标软件的文件约定。

## 8. 没有真人录音怎么办：内置 TTS 的“跟读”链路

说话调教最现实的一个门槛是：想要的那句台词，往往根本没有现成的真人录音可以用。
SVS Lab Tools 在这一环也做了打通——`tts_processor.py` 集成多种语音合成引擎
（EdgeTTS、Windows SAPI5、以及经 `:5853` 调用的 **Qwen3-TTS** 独立服务），并且
提供了“合成 + 对齐”组合：

- `synthesize_segments_only()`：按句合成音频（统一采样率、句间可补静音，便于 SIL 识别）；
- `align_segments()`：对合并后的音频**按句调用 Qwen3-ForcedAligner**
  （`get_aligner("qwen3_aligner")`），对齐失败时可均匀分配兜底，并配合静音填充等后处理；
- `synthesize_and_align()`：上面两步的一站式封装，输出与真人录音路径相同形态的
  WAV + LAB，再进入 F0 / 工程生成。

也就是说，**参考语音本身也可以是机器合成的**——用户只要打出台词文字、选一个音色，
就能拿到一段带着语调的临时参考，再把其中的节奏与音高特征转移到虚拟歌手工程文件里。
前端“生成预览”可走合成与对齐的分段复用，避免反复点预览时每次都重新合成；“开始处理”
则可走 `synthesize_and_align()` 一步到位。对齐后端与主流程一样受设备/卸载策略影响
（含 Qwen3-FA / Qwen3-TTS 的用完即卸与服务重启等待逻辑）。

## 9. 完整案例：一句日语台词如何变成 VOCALOID4 能“说”出来的样子

用「すき」（喜欢，口语里「す」常被去母音化）走一遍全流程（示意）：

1. **强制对齐**：MFA（或其它后端）对齐一段说「すき」的参考语音（真人或 TTS），
   `_process_ja_words` 等切出音节/音拍区间（例如 `s+u` 与 `k+i` 两段时间戳）；
2. **音素翻译**：若「す」在本次 LAB 里元音被标成无声化（大写 `U`），
   `ja_devoiced_onset_to_vocaloid4("s", "u", target="vocaloid4")` 对 す 行保持辅音
   `s`（官方表无另一套专属记号）；「き」若同样无声化，则走 `k'` 等专属记号分支；
3. **写入音素字段**：在 `ja_devoiced_phoneme` 开启且格式为 VSQX 时，为对应音符写入
   `<p lock="1"><![CDATA[…]]></p>`——锁定后 VOCALOID4 不会因轻触歌词就按词典重算，
   从而保留接近气声/无声化的效果；
4. **音高**：各音节区间 F0 → 中位数整数音高（`refine_pitch` 时），相对 residual 写入
   `<cc>` 的 `P` 序列（`S`=PBS）；  
5. **产物**：打开生成的 `.vsqx`，「す」等被锁定为与本次说话一致的音素，音高带着参考
   语音的起伏——会明显区别于用户随手只打「すき」交给默认 G2P、音高再被吸到规整默认
   音符上的“念课文”版本。

## 10. 对话批处理：面向配音剧/多句台词场景的批量说话生成

`DialogueBatch.vue`（前端）+ `pipeline.process_dialogue_batch()`（后端）支持一次
处理多个对话框；每个框可以是独立参考语音，或先经 TTS 跟读合成再对齐。

工程生成入口是 `TsubakiProcessor.build_multitrack_project()`：名字里虽有
multitrack，**当前语义是把全部对话框写入同一个单音轨工程**，但每个对话框仍是该
音轨下一段**独立序列**（SVP：library group；USTX：voice_part；VSQX：vsPart），
通过时间轴偏移背靠背摆放，**不会**把多框音符拍平合并进同一 notes 列表。第 i 框的
起始时间 = 其前全部对话框**真实音频时长**之和（由各框 wav 时长决定），局部 LAB/MIDI
时间戳仍相对本框从 0 起算，只加整体偏移。这样在编辑器里仍可单独拖动、静音某一句，
适合配音剧、广播剧等多句连续“说”的场景。

（另存在 `*_sequenced` / 真正的 `*_multitrack` 构建辅助函数，供不同拼装策略复用；
对话批处理产品路径以 `build_multitrack_project` 文档字符串描述的“单轨多序列背靠背”
为准。）

批处理过程中可用 `unload_scope.defer_unloads()` 推迟对齐/F0 模型卸载，避免每框
反复加载；对齐阶段结束后再 `flush`，给后续 F0 腾显存。

## 11. 这套系统的边界：它做的和不做的

**它做的**：把参考语音（真人录音或 TTS 合成）里的说话节奏、口语化发音细节、
连续的语调起伏，转换成三种格式各自能理解的显式指令（音符时间、锁定音素、音高
曲线），核心思路始终是“尽量忠实保留说话该有的样子，而不是把它规整成唱歌”。

**它不做的**：不训练、不携带、不修改任何声库，音色完全取决于用户在目标软件里
选择的声库；不做最终波形渲染/合成，产物永远是结构化的工程文件；也不能凭空
“发明”参考语音里不存在的语调或节奏——所有输出都是对参考素材的忠实转换，最终
“像不像在说话”的上限，取决于参考语音本身的自然程度，以及第一步强制对齐的准确度。

## 12. 关键代码位置速查表

| 环节 | 文件 | 关键函数/类 |
|---|---|---|
| 对齐入口路由 | `backend/pipeline.py` | `_run_alignment()`、`AudioProcessingPipeline.process_full()` / `process_dialogue_batch()` |
| MFA 对齐 + 分语言后处理 | `backend/mfa_processor.py` | `MFAProcessor`、`_process_zh_words` / `_process_en_words` / `_process_ja_words` / `_process_ko_words` / `_process_yue_words` |
| 替代对齐后端 + 后处理 | `backend/alt_aligners.py` | `WhisperXAligner`（HTTP）、`Qwen3ASRAligner` / `Qwen3ForcedAligner`（本地）、`NeMoForcedAligner`（HTTP）、`get_aligner()` |
| WhisperX / NeMo / Qwen3-TTS 微服务 | `whisperx_server.py` / `nemo_server.py` / `qwen3tts_server.py` | 端口 5854 / 5852 / 5853 |
| 英语音素转换 | `backend/phoneme_converter.py` | `word_to_arpabet()`、`arpabet_to_vocaloid4()`、`distribute_arpabet_phones()` |
| 日语假名合并 + 去母音化 | `backend/phoneme_converter.py` | `build_ja_hiragana_lab()`、`build_ja_merged_lab()`、`ja_devoiced_onset_to_vocaloid4()`、`apply_phoneme_mode()` |
| 用户自定义词典 | `backend/dictionary_manager.py` | `lookup_word()`、`get_notation()` |
| F0 提取（DIO/Harvest） | `backend/tsubaki_processor.py` | `_run_pyworld_isolated()`、`process_audio_f0()` |
| F0 提取（CREPE/RMVPE） | `backend/f0_extractors.py` | `extract_f0_crepe()`、`RMVPEF0Extractor` |
| F0 后处理 | `backend/tsubaki_processor.py` | `_post_process_f0()`、`_correct_octave_errors()` |
| SVP / USTX / VSQX 生成 | `backend/tsubaki_processor.py` | `_build_svp_track_payload()`、`_build_ustx_track_payload()`、VSQX 构建与 `build_multitrack_project()` |
| TTS 合成 + 跟读对齐 | `backend/tts_processor.py` | `synthesize_and_align()`、`synthesize_segments_only()`、`align_segments()` |
| 对话批处理编排 | `backend/pipeline.py` | `process_dialogue_batch()` |
| 批处理延迟卸载 | `backend/unload_scope.py` | `defer_unloads()`、`unload_or_defer()`、`flush_deferred_unloads()` |
| MIDI 音高映射 | `backend/midi_processor.py` | `parse_midi_notes()`、`map_segment_to_midi_pitch()` |

---

*本报告基于当前仓库源码静态阅读整理，未运行完整流程验证最终“说话感”的听感效果，
函数行为以实际源码为准。*

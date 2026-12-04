# -*- coding: utf-8 -*-
# ── 输出缓冲：必须在任何 print()/logging 调用之前执行 ──────────────────────────
# 【2026-08 变更，修复"直接 python app.py 时命令行只显示启动那几行，
# 之后处理请求产生的日志只在日志文件里能看到，命令行窗口不再更新"】
#
# 原因：Python 判断 sys.stdout 是否连着一个真正的交互式终端（isatty()）
# 来决定用哪种缓冲策略——连着真终端就用行缓冲（每个 \n 就刷新一次），
# 否则退化成全缓冲（攒够几 KB 的内部缓冲区才真正写出去）。这个判断在
# Windows 上并不总是可靠：取决于具体是从哪个壳层／哪种方式启动 cmd，
# 有些路径下 Python 拿到的标准输出实际上是一层管道而不是直连控制台的
# 句柄，isatty() 判断为假，于是退化成全缓冲——启动横幅那几行 print()
# 因为一次性打印的内容凑够了缓冲区大小，被动触发一次刷新，看起来"能
# 输出"，但之后陆续产生的、单条不够长的日志行会一直攒在内部缓冲区里
# 不刷新，只有等缓冲区终于攒满、或者进程退出触发 atexit 清空缓冲区时
# 才会一次性冒出来——命令行窗口因此看起来"卡在启动那几行不动"，但同一
# 份内容其实已经完整写进了日志文件（logging.FileHandler 每次 emit()
# 都会立刻 flush，不受这个问题影响，这也是为什么日志文件里看到的信息
# 反而比命令行窗口更全）。
#
# 用 reconfigure(line_buffering=True) 强制 stdout/stderr 改成行缓冲，
# 不再依赖 isatty() 的自动判断——不管是真实终端、管道还是文件重定向，
# 每打一行就立刻刷新，命令行窗口和日志文件看到的内容始终保持同步。
# Python 3.7+ 才有 TextIOWrapper.reconfigure()（本项目 mfa_env 用的
# Python 版本远高于此，参见 runtime/mfa_env 打包说明），但仍加一层
# hasattr 判断防御，避免极端环境下缺失该方法时直接崩溃退出。
#
# --noconsole 打包后由 launcher.py 拉起时 sys.stdout/sys.stderr 会是
# None（见 launcher.py 里 _spawn() 相关注释）——这种场景下这段代码要
# 判空跳过，不能对 None 调用 reconfigure()。
import sys as _sys_early
for _stream in (_sys_early.stdout, _sys_early.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(line_buffering=True)
        except Exception:
            pass
del _stream, _sys_early
# ─────────────────────────────────────────────────────────────────────────────
# ── 警告过滤：必须在所有其他 import 之前执行 ─────────────────────────────────────
# pyannote.audio.core.io 在 torchcodec DLL 缺失时用 warnings.warn() 发出 UserWarning。
# 该警告消息以 "\n" 开头，因此 re.match(r".*torchcodec", msg) 匹配失败。
# 正确做法：按 module 名过滤，完全绕开消息内容匹配。
import warnings
warnings.filterwarnings("ignore", module=r"pyannote\.audio\.core\.io")
warnings.filterwarnings("ignore", module=r"pyannote\.audio")
warnings.filterwarnings("ignore", module=r"speechbrain\.utils\.torch_audio_backend")
warnings.filterwarnings("ignore", module=r"speechbrain\.utils\.quirks")
# ─────────────────────────────────────────────────────────────────────────────
import os
import re
import shutil
import sys
import uuid
import json
import base64
import logging
import platform
import subprocess
import webbrowser
from urllib.parse import quote
from threading import Thread
from time import sleep
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from flask import Flask, Request, request, jsonify, send_from_directory, abort, Response
from flask_cors import CORS
import requests

from mfa_utils import MFAChecker
from mfa_processor import MFAProcessor
from pipeline import AudioProcessingPipeline
from alt_aligners import get_alt_aligner_status
import dictionary_manager
import app_settings
import tts_processor
import text_processor
import subtitle_processor
import subtitle_import
import commandline

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# 全局 PATH 里没有 ffmpeg 时，改用 backend/ffmpeg 里的便携版，并把它加进本进程 PATH，
# 这样进程内运行的 WhisperX（whisperx.load_audio 依赖 PATH）等也能直接用。
try:
    from ffmpeg_locator import ensure_ffmpeg_on_path as _ensure_ffmpeg_on_path
    _ensure_ffmpeg_on_path()
    subtitle_processor.check_ffmpeg_available()   # 启动时真正运行一次 ffmpeg -version，并把结果打到控制台
except Exception as _ffmpeg_loc_err:   # 定位失败不影响启动，后续检测会给出明确提示
    logger.warning("ffmpeg 定位失败: %s", _ffmpeg_loc_err)


def _parse_align_pitch_shift(raw) -> float:
    """
    解析"对齐辅助移调"表单字段（半音，浮点数，正数升调/负数降调）。
    夹到 [-24, 24] 半音（两个八度）防止极端输入把 librosa.pitch_shift
    的相位声码器算法拖入明显失真区间；0（默认值）表示完全不启用，
    与该功能上线前的行为保持一致。
    """
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if v != v:  # NaN
        return 0.0
    return max(-24.0, min(24.0, v))


def _parse_sentence_gap_sec(raw) -> float:
    """
    解析"句间静音间隔"表单/JSON 字段（秒，浮点数）。用于 TTS跟读（单文件
    页面 /api/tts/process、/api/tts/synthesize_preview，以及对话文本框
    批量处理的 TTS 模式）逐句合成之间插入的静音时长，透传给
    tts_processor.synthesize_segments_only / align_segments /
    synthesize_and_align 的 sentence_gap_sec 参数。

    缺省/非法输入时回退到 tts_processor.DEFAULT_SENTENCE_GAP_SEC（0.35
    秒），与该功能上线前的固定行为一致。夹到 [0, 10] 秒，防止极端输入
    产出异常冗长的静音拖垮合并音频时长。
    """
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return tts_processor.DEFAULT_SENTENCE_GAP_SEC
    if v != v:  # NaN
        return tts_processor.DEFAULT_SENTENCE_GAP_SEC
    return max(0.0, min(10.0, v))


def _decode_subtitle_text(raw: bytes) -> str:
    """
    解码上传的 SRT/LRC 字幕文件字节流。多数字幕文件是 UTF-8（含/不含
    BOM），但仍有相当一部分老字幕（尤其国内翻译组产出的 SRT）是 GBK/GB18030
    编码，直接按 UTF-8 解码会抛异常或产出乱码——依次尝试 utf-8-sig →
    utf-8 → gb18030，都失败则用 utf-8 + errors="replace" 兜底，保证至少
    不会 500，只是极端情况下个别字符显示为替换符。
    """
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _normalize_phoneme_language(raw: str) -> str:
    """合并辅音的语种选项：auto（按 LAB 内容自动判断）/ ja（日语罗马音）/ zh（中文拼音）。"""
    v = (raw or "auto").strip().lower()
    return v if v in ("auto", "ja", "zh") else "auto"


def _normalize_dict_source(raw: str) -> str:
    """
    校验前端传来的 dict_source。

    词典来源现已改为"任意独立词典"（用户在词典管理页面自行创建、命名），
    不再是写死的 synthesizerv/vocaloid 两个选项，因此这里不能再用固定元组
    做大小写不敏感比较——词典名是大小写敏感的用户自定义字符串。
    只做两件事：
      1. "default"（大小写不敏感）→ 统一为 "default" 哨兵值；
      2. 其余值 → 若确实是当前存在的词典名则原样保留，否则安全回退为
         "default"（词典可能已被用户删除，静默回退比 500 报错更安全）。
    """
    value = (raw or "").strip()
    if not value or value.lower() == "default":
        return "default"
    try:
        if dictionary_manager.dictionary_exists(value):
            return value
    except Exception:
        pass
    return "default"


def _parse_box_override(form, index: int) -> Optional[Dict]:
    """
    解析对话文本框批量处理里第 index 个对话框的"单独设置"覆盖值。

    前端（DialogueBatch.vue 的"单独设置"弹窗）仅在该框开启了总开关
    （override_enabled_{i} == "true"）时才提交具体字段；未开启或字段
    完全缺失（如旧版前端）时返回 None，调用方应据此完全回退到整批
    统一的全局设置，与该功能上线前的行为保持一致。

    注意：不包含 bpm——BPM 决定整批对话框合并后的时间轴换算（每段的
    起始位置 = 前面所有对话框真实音频时长之和，换算成 blick/tick 时
    使用同一个 bpm），单独覆盖会破坏时间轴对齐，因此 BPM 恒定使用
    全局设置，不接受每框覆盖（前端弹窗里也没有提供该字段）。

    Returns
    -------
    Optional[Dict]：未开启覆盖时为 None；开启时返回校验/规范化后的字典，
        字段命名与 process_dialogue_batch 里单个 box 需要的覆盖键一致，
        便于调用方直接 dict.update / get 使用。
    """
    enabled = form.get(f"override_enabled_{index}", "false").lower() == "true"

    # 对话框间隔 / TTS 句间间隔的覆盖：这两个字段各自有独立的子开关
    # （override_box_gap_sec_enabled_{i} / override_tts_sentence_gap_sec_enabled_{i}），
    # 不受上面 override_enabled_{i} 总开关约束——用户可能只想单独调这一
    # 框的间隔，不想（也不需要）打开那个更重的"单独设置"弹窗去顺带
    # 决定对齐后端/语言/F0 等一大堆其它字段。因此这里必须在总开关判断
    # 之前先解析这两个字段，即使 enabled 为 False 也要往下走，构造一个
    # 只含这两个覆盖值、其余字段全部是"未覆盖"默认值的返回字典——调用方
    # （process_dialogue_batch）对其它每个字段都是 box_override.get(key,
    # 整批统一值) 的写法，即便 aligner_backend 这类字段在这个"精简"字典
    # 里被填成了看似真实的默认值（如 "mfa"），只要 enabled 为 False，
    # process_dialogue_batch 里各处判断"是否要用 box_override 的这个
    # 字段"实际读取的都是 box_override 整个字典是否为空/None 之外，
    # 关键在于：这些字段的值恰好等于函数签名里的默认值，与"没有覆盖"
    # 时上游走的分支完全一致，不会产生任何实际差异。
    box_gap_sec_override = None
    if form.get(f"override_box_gap_sec_enabled_{index}", "false").lower() == "true":
        try:
            box_gap_sec_override = max(0.0, min(10.0, float(form.get(f"override_box_gap_sec_{index}", 0.35))))
        except (TypeError, ValueError):
            box_gap_sec_override = 0.35

    tts_sentence_gap_sec_override = None
    if form.get(f"override_tts_sentence_gap_sec_enabled_{index}", "false").lower() == "true":
        try:
            tts_sentence_gap_sec_override = max(
                0.0, min(10.0, float(form.get(f"override_tts_sentence_gap_sec_{index}", 0.35)))
            )
        except (TypeError, ValueError):
            tts_sentence_gap_sec_override = 0.35

    if not enabled:
        # 大的"单独设置"总开关未打开：其它字段一律返回 None（调用方按
        # box_override.get(key, 整批统一值) 处理，效果等同于压根没有这个
        # override 字典），但两个间隔覆盖字段若单独打开了，仍需要带出去。
        if box_gap_sec_override is None and tts_sentence_gap_sec_override is None:
            return None
        return {
            "box_gap_sec_override": box_gap_sec_override,
            "tts_sentence_gap_sec_override": tts_sentence_gap_sec_override,
        }

    aligner_backend = form.get(f"override_aligner_backend_{index}", "mfa")
    if aligner_backend not in ("mfa", "whisperx", "qwen3_asr", "qwen3_aligner", "nemo_aligner"):
        aligner_backend = "mfa"

    language = form.get(f"override_language_{index}", "cmn")

    english_word_align = form.get(f"override_english_word_align_{index}", "false").lower() == "true"
    # "关闭英语转片假名"：仅日语（jpn）有意义，非日语语种恒为 False。
    ja_disable_katakana = (
        language == "jpn"
        and form.get(f"override_ja_disable_katakana_{index}", "false").lower() == "true"
    )
    word_phoneme_map = form.get(f"override_word_phoneme_map_{index}", "false").lower() == "true"
    if word_phoneme_map and (language != "jpn" or ja_disable_katakana):
        # 与整批全局提交逻辑一致：开启单词映射音素时自动补上英语单词级
        # 对齐，确保对齐阶段产出整词级 LAB，词典查词才有意义。日语场景
        # 下只有在用户已关闭"英语转片假名"时才生效（否则英语单词已被
        # 转换为片假名读音，不再是可单独映射音素的英语单词）。
        english_word_align = True

    phoneme_mode = form.get(f"override_phoneme_mode_{index}", "none")
    if phoneme_mode not in ("none", "merge", "hiragana", "katakana"):
        phoneme_mode = "none"

    ja_devoiced_phoneme = form.get(f"override_ja_devoiced_phoneme_{index}", "false").lower() == "true"
    phoneme_language = _normalize_phoneme_language(form.get(f"override_phoneme_language_{index}", "auto"))

    dict_source = _normalize_dict_source(form.get(f"override_dict_source_{index}", "default"))

    # 【新增】对齐后端具体模型/批处理大小：与整批统一设置（页面顶部
    # 对应控件）用完全一致的解析/校验规则，只是字段名多了 override_ 前缀
    # 和框序号后缀。此前 aligner_backend 虽然可以按框覆盖，但具体用哪个
    # Whisper 模型、批处理开多大、NeMo 用哪个模型这几项却一直读的是整批
    # 统一值（process_dialogue_batch 里 _run_alignment 调用一直没有接
    # box_override 的这几个键），导致前端"单独设置"弹窗即使加了这几个
    # 控件也不会真正生效，因此弹窗一直没有暴露它们；现在前后端一起补上。
    whisperx_model = form.get(f"override_whisperx_model_{index}", "large-v3")

    try:
        whisperx_batch_size = int(form.get(f"override_whisperx_batch_size_{index}", 16))
    except (TypeError, ValueError):
        whisperx_batch_size = 16
    whisperx_batch_size = max(1, min(64, whisperx_batch_size))

    try:
        qwen3_batch_size_override = int(form.get(f"override_qwen3_batch_size_{index}", 8))
    except (TypeError, ValueError):
        qwen3_batch_size_override = 8
    qwen3_batch_size_override = max(1, min(64, qwen3_batch_size_override))

    nemo_model = form.get(f"override_nemo_model_{index}", "").strip() or None

    try:
        base_pitch = int(form.get(f"override_base_pitch_{index}", 60))
    except (TypeError, ValueError):
        base_pitch = 60

    auto_note_pitch = form.get(f"override_auto_note_pitch_{index}", "true").lower() == "true"
    export_pitch_line = form.get(f"override_export_pitch_line_{index}", "true").lower() == "true"

    f0_method = form.get(f"override_f0_method_{index}", "dio")
    if f0_method not in ("dio", "harvest", "crepe", "rmvpe"):
        f0_method = "dio"

    f0_device = form.get(f"override_f0_device_{index}", "auto")
    if f0_device not in ("auto", "cpu", "cuda"):
        f0_device = "auto"

    crepe_model = form.get(f"override_crepe_model_{index}", "full")
    if crepe_model not in ("full", "tiny"):
        crepe_model = "full"

    precision = form.get(f"override_precision_{index}", "double")
    use_double_precision = precision.lower() == "double"

    f0_smooth = form.get(f"override_f0_smooth_{index}", "true").lower() == "true"

    try:
        f0_smooth_window = int(form.get(f"override_f0_smooth_window_{index}", 5))
    except (TypeError, ValueError):
        f0_smooth_window = 5

    try:
        vsqx_pitch_smooth_window = int(form.get(f"override_vsqx_pitch_smooth_window_{index}", 5))
    except (TypeError, ValueError):
        vsqx_pitch_smooth_window = 5

    try:
        f0_floor = float(form.get(f"override_f0_floor_{index}", 71.0))
    except (TypeError, ValueError):
        f0_floor = 71.0

    try:
        f0_ceil = float(form.get(f"override_f0_ceil_{index}", 800.0))
    except (TypeError, ValueError):
        f0_ceil = 800.0

    fill_short_rests = form.get(f"override_fill_short_rests_{index}", "false").lower() == "true"
    fill_short_rests_max_length = form.get(f"override_fill_short_rests_max_length_{index}", "16")
    if fill_short_rests_max_length not in ("8", "16", "32", "64", "128"):
        fill_short_rests_max_length = "16"

    # box_gap_sec_override / tts_sentence_gap_sec_override 已经在函数顶部
    # （enabled 总开关判断之前）解析过，这里直接复用同一份结果，不重复
    # 解析——它们的取值不受 enabled 与否影响，走到这里说明 enabled 为
    # True，两个变量在当前作用域里仍然有效。

    return {
        "aligner_backend": aligner_backend,
        "language": language,
        "english_word_align": english_word_align,
        "ja_disable_katakana": ja_disable_katakana,
        "word_phoneme_map": word_phoneme_map,
        "phoneme_mode": phoneme_mode,
        "phoneme_language": phoneme_language,
        "ja_devoiced_phoneme": ja_devoiced_phoneme,
        "dict_source": dict_source,
        "whisperx_model": whisperx_model,
        "whisperx_batch_size": whisperx_batch_size,
        "qwen3_batch_size": qwen3_batch_size_override,
        "nemo_model": nemo_model,
        "base_pitch": base_pitch,
        "auto_note_pitch": auto_note_pitch,
        "export_pitch_line": export_pitch_line,
        "f0_method": f0_method,
        "f0_device": f0_device,
        "crepe_model": crepe_model,
        "use_double_precision": use_double_precision,
        "f0_smooth": f0_smooth,
        "f0_smooth_window": f0_smooth_window,
        "vsqx_pitch_smooth_window": vsqx_pitch_smooth_window,
        "f0_floor": f0_floor,
        "f0_ceil": f0_ceil,
        "fill_short_rests": fill_short_rests,
        "fill_short_rests_max_length": fill_short_rests_max_length,
        "box_gap_sec_override": box_gap_sec_override,
        "tts_sentence_gap_sec_override": tts_sentence_gap_sec_override,
    }


def _parse_fill_short_rests(form) -> Tuple[bool, str]:
    """解析"填充短休止符"开关及其"最大长度"阈值，供各条 form-data 路由
    （/api/pipeline/full、/api/pipeline/project-only、/api/tts/process、
    /api/subtitle-import/align、/api/dialogue/process 的整批默认值）复用，
    避免五处重复同样的解析/校验代码。

    form 可以是 request.form（Flask MultiDict）或普通 dict（如 TTS 的
    JSON payload，调用方需先转换成同样支持 .get 的对象）。
    """
    fill_short_rests = str(form.get("fill_short_rests", "false")).lower() == "true"
    fill_short_rests_max_length = str(form.get("fill_short_rests_max_length", "16"))
    if fill_short_rests_max_length not in ("8", "16", "32", "64", "128"):
        fill_short_rests_max_length = "16"
    return fill_short_rests, fill_short_rests_max_length


mfa_is_running = False

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIST = (BASE_DIR.parent / "frontend" / "dist").resolve()
WORK_DIR = (BASE_DIR / "work").resolve()

WINDOWS_SAFE_PATH_LIMIT = 248
WORK_DIR.mkdir(parents=True, exist_ok=True)

# 对话文本框批量处理（/api/dialogue/process）单次请求可携带上千个 multipart
# 字段（box_count 上限 1000 × 每框 ~15-20 个 override_*/tts_* 字段 + 文件），
# 远超 Werkzeug 2.2.3+ 引入、且自 Werkzeug 3.1 起在 Request 类上默认启用的
# max_form_parts（默认 1000）。该限制与 MAX_CONTENT_LENGTH（总请求体大小）
# 无关，是独立的字段"个数"上限，超出时同样抛 RequestEntityTooLarge（413），
# 且发生在 request.form 解析阶段，早于任何业务代码执行——traceback 里最先
# 访问 request.form 的那一行（如 box_count）看起来像是"罪魁祸首"，实际只是
# 最先触发解析的位置。同时 Werkzeug 3.1 起 max_form_memory_size（单个非文件
# 字段的大小上限）默认从"无限制"收紧为 500KB，可能影响 word_phoneme_map/
# qwen3_tts_options 等较大的 JSON 字符串字段。
#
# 注意：这两个限制自 Flask 3.1 起才能通过 app.config["MAX_FORM_PARTS"] /
# app.config["MAX_FORM_MEMORY_SIZE"] 配置；当前环境是 Flask 2.3.3 + Werkzeug
# 3.1.8（pip list 确认），版本不匹配导致 Flask 完全不读取这两个 config 键，
# 设置了也不会生效。Flask 2.3.3 尚未实现 Flask issue #5625 那次改动。
# 因此改为直接子类化 Werkzeug/Flask 的 Request 类，在类属性层面设置，这两个
# 属性从 Werkzeug 2.2.3 起就存在于 Request 类上，与 Flask 版本无关。
class _DialogueBatchRequest(Request):
    max_form_parts = 10000
    max_form_memory_size = 10 * 1024 * 1024


app = Flask(__name__, static_folder=str(FRONTEND_DIST), static_url_path="/static")
app.request_class = _DialogueBatchRequest
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024
CORS(app, supports_credentials=True)

mfa_processor = MFAProcessor()
pipeline = AudioProcessingPipeline(str(WORK_DIR))
from threading import Thread, Lock
from datetime import datetime

JOB_LOCK = Lock()
JOBS = {}

# 「导入字幕」批量拆分会话：session_id -> {"dir": str, "slices": [wav_path, ...]}
# 生命周期很短（用户拆分后立刻在前端下载各切片、随后调用 /cleanup 删除），
# 不需要像 JOBS 那样做状态轮询，纯粹是切片路径的登记表。
SUBTITLE_IMPORT_SESSIONS: Dict[str, Dict] = {}

def set_job(job_id: str, **kwargs):
    with JOB_LOCK:
        JOBS[job_id] = {
            **JOBS.get(job_id, {}),
            **kwargs,
        }


def append_job_box_update(job_id: str, box_result: dict):
    """
    往 job["box_updates"] 追加一条对话框状态更新，而不是像 set_job() 那样
    整体替换某个字段。

    背景：对话文本框批量处理里，每个对话框各自完成对齐/F0 提取的时间点
    可能非常接近（后端处理循环里几乎没有间隔），而前端轮询间隔是固定的
    （目前 1.5 秒一次）。如果像之前那样只用 set_job(..., last_box=xxx)
    把"最新一个对话框的结果"整体覆盖写入 job 对象，那么两次轮询之间如果
    有多个对话框先后完成，前面几个的完成事件会被后面的直接覆盖掉、永远
    不会被前端看到——用户就会看到"只有最后一个框被标记已完成，之前几个
    明明也处理完了却一直停在处理中"。

    这里改成维护一个只增不减的列表，每条更新都追加进去、任何时候都不会
    被后面的更新覆盖掉；前端每次轮询时把 job_updates_cursor 之后的新增
    条目全部取出来依次应用，就不会漏掉任何一个对话框的完成事件，也不用
    依赖轮询频率与后端处理速度的相对快慢。
    """
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            job = {}
            JOBS[job_id] = job
        updates = job.get("box_updates")
        if updates is None:
            updates = []
            job["box_updates"] = updates
        updates.append(box_result)


def get_job(job_id: str):
    with JOB_LOCK:
        return JOBS.get(job_id)


# ── 任务取消（协作式）─────────────────────────────────────────────────────
# 后台任务大多是若干顺序阶段（对齐 → F0 提取 → 工程文件生成，或批量模式下
# 逐个对话框）拼起来的一次同步调用，中途没有可以直接杀掉的句柄。这里用一个
# "取消标记"实现协作式取消：点击停止只是把 job 标记为 cancel_requested，
# 真正在跑的阶段不会被打断，但流水线在每个阶段边界（以及批量模式下每处理完
# 一个对话框）都会检查这个标记，一旦发现就提前退出、把 job 标记为
# status="cancelled"。MFA 对齐额外做了子进程句柄保留，取消时会尝试直接
# terminate，不必等这一步跑完。
def request_job_cancel(job_id: str) -> bool:
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return False
        # 已经结束的任务不允许"取消"（避免覆盖 done/failed 的最终结果）
        if job.get("status") in ("done", "failed", "cancelled"):
            return False
        job["cancel_requested"] = True
        proc = job.get("_proc")  # 若当前阶段持有子进程句柄（如 MFA），尝试直接终止
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        return True


def is_job_cancel_requested(job_id: str) -> bool:
    with JOB_LOCK:
        job = JOBS.get(job_id)
        return bool(job and job.get("cancel_requested"))


def set_job_process_handle(job_id: str, proc):
    """登记当前阶段正在运行的子进程句柄，供 request_job_cancel 直接 terminate。
    阶段结束后应调用 set_job_process_handle(job_id, None) 清除。"""
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job is not None:
            job["_proc"] = proc


# ─────────────────────────────────────────────────────────────────────────────
# TTS 分段预览缓存："预览"按钮只做 TTS 合成（tts_processor.
# synthesize_segments_only），不做 Qwen3-FA 对齐；这里把合成产物（分句
# 音频目录 + 最终使用的句子列表 + 拼接后的完整音频路径）按 preview_id 缓存
# 起来，供随后点击"开始处理"时直接复用——不用把同一段文本合成两遍。
#
# 复用条件很严格：/api/tts/process 会比对当前提交的 text/engine/voice/
# rate/pitch/volume/language 与缓存条目是否完全一致，任何一项对不上都视为
# 预览已过期，直接忽略 preview_id，退回"先合成再对齐"的完整流程（对应用户
# 没有手动点过预览、或者点完预览后又改动过文本/参数的情况）。
#
# 可反复复用：只要参数没变，用户可以不重新生成预览、连续多次点击"开始
# 处理"，每次都复用同一份缓存的分句音频（调用方各自复制副本去对齐，不
# 触碰缓存原件，见 run_tts_pipeline_job）。缓存条目只有在参数不匹配（视
# 为过期）时才会被主动清理；否则和其它条目一样，只受下面的
# "超过上限就清掉最旧的" LRU 策略约束——用户点"重新生成预览"会产生一个
# 新的 preview_id，旧条目会在缓存满 _TTS_PREVIEW_MAX_ENTRIES 后被自然淘汰。
_TTS_PREVIEW_CACHE: Dict[str, dict] = {}
_TTS_PREVIEW_LOCK = Lock()
_TTS_PREVIEW_MAX_ENTRIES = 8


def _tts_preview_cleanup_dir(entry: dict) -> None:
    """删除一条预览缓存对应的磁盘产物（分句音频目录 + 拼接后的 WAV）。"""
    segments_dir = entry.get("segments_dir")
    if segments_dir:
        shutil.rmtree(segments_dir, ignore_errors=True)
    wav_path = entry.get("wav_path")
    if wav_path:
        try:
            Path(wav_path).unlink(missing_ok=True)
        except Exception:
            pass


def _normalize_preview_text(text: str) -> str:
    """
    预览复用比对用的文本规范化：统一换行（\r\n / \r → \n）并去掉首尾空白。
    Windows 文本框 / JSON body / multipart form 之间经常出现换行符风格不一致，
    导致肉眼相同的文本长度差十几个字符（例如 295→307）、复用被误判失败。
    """
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _tts_preview_store(entry: dict) -> str:
    # 入库前规范化 text，保证后续日志/比对一致。
    if "text" in entry and isinstance(entry["text"], str):
        entry = {**entry, "text": _normalize_preview_text(entry["text"])}
    preview_id = uuid.uuid4().hex
    with _TTS_PREVIEW_LOCK:
        _TTS_PREVIEW_CACHE[preview_id] = entry
        if len(_TTS_PREVIEW_CACHE) > _TTS_PREVIEW_MAX_ENTRIES:
            oldest_id = min(_TTS_PREVIEW_CACHE, key=lambda k: _TTS_PREVIEW_CACHE[k]["created_at"])
            if oldest_id != preview_id:
                stale = _TTS_PREVIEW_CACHE.pop(oldest_id, None)
                if stale:
                    _tts_preview_cleanup_dir(stale)
    return preview_id


def _tts_preview_take(preview_id: str, expected: dict,
                      ignore_keys: Optional[set] = None) -> Optional[dict]:
    """
    读取一条预览记录，仅当其合成参数与当前提交的 expected 一致时才返回。

    ignore_keys：仅在用户明确同意复用旧音频时跳过 text。
    换行格式差异先规范化；真正的文本变化不能被静默忽略。
    不匹配也不删除缓存，用户恢复原参数后仍能再次复用。
    """
    if not preview_id:
        return None
    with _TTS_PREVIEW_LOCK:
        entry = _TTS_PREVIEW_CACHE.get(preview_id)
    if not entry:
        logger.info(f"[预览复用] preview_id={preview_id} 在缓存中不存在（可能已被 LRU 淘汰，或进程重启后缓存已清空）")
        return None
    skip = set(ignore_keys or set())

    expected_norm = dict(expected)
    if "text" in expected_norm and isinstance(expected_norm["text"], str):
        expected_norm["text"] = _normalize_preview_text(expected_norm["text"])

    for key, value in expected_norm.items():
        if key in skip:
            continue
        entry_val = entry.get(key)
        if key == "text":
            entry_val = _normalize_preview_text(entry_val)
        if entry_val != value:
            old_v, new_v = entry.get(key), expected.get(key)
            logger.info(f"[预览复用] 字段 '{key}' 不一致：预览时={old_v!r} 本次={new_v!r}")
            return None

    # 诊断：text 实际是否一致（不影响复用结论）
    cached_text = entry.get("text") or ""
    incoming_text = expected_norm.get("text") or ""
    if cached_text != incoming_text:
        logger.info(
            f"[预览复用] text 有差异但仍复用（长度 {len(cached_text)} → {len(incoming_text)}，"
            f"用户已确认复用；对齐沿用预览的分句文本和音频）"
        )
    else:
        logger.info(f"[预览复用] preview_id={preview_id} 命中缓存，参数一致")
    return entry


# ─────────────────────────────────────────────────────────────────────────────
# VSQX 声库自动选择
# ─────────────────────────────────────────────────────────────────────────────
_VSQX_SINGER_MAP = {
    # 完整处理模式（mode="full"）——按语种选择
    # 元组格式：(声库名, 声库ID, Bank Select编号)
    # Bank Select 由 VOCALOID4 在安装时分配，与安装顺序有关，下列值为常见默认值
    "en":  ("MIKU_V4_English",         "BMLTD846MLYP2MEK", 1),
    "eng": ("MIKU_V4_English",         "BMLTD846MLYP2MEK", 1),
    "ja":  ("MIKU_V4X_Original_EVEC",  "BCNFCY43LB2LZCD4", 0),
    "jpn": ("MIKU_V4X_Original_EVEC",  "BCNFCY43LB2LZCD4", 0),
    "ko":  ("SeeU_SV01_KOR",           "BX77CNBZLBPHZX97", 2),
    "kor": ("SeeU_SV01_KOR",           "BX77CNBZLBPHZX97", 2),
    # 中文 / 粤语 → 默认（回退值）
}
_VSQX_DEFAULT_FULL          = ("MIKU_V4_Chinese",        "BNGE7CP7EMTRSNC3", 4)  # cmn / yue / 其他
_VSQX_DEFAULT_PROJECT_ONLY  = ("MIKU_V4X_Original_EVEC", "BCNFCY43LB2LZCD4", 0)  # 仅生成工程固定日语声库


def _select_vsqx_singer(language: str, mode: str = "full"):
    """
    按语种（language）和处理模式（mode）返回 (vsqx_singer, vsqx_singer_id, vsqx_singer_bs)。

    完整处理 (mode="full"):
      en / eng  →  MIKU_V4_English        / BMLTD846MLYP2MEK / bs=1
      ja / jpn  →  MIKU_V4X_Original_EVEC / BCNFCY43LB2LZCD4 / bs=0
      ko / kor  →  SeeU_SV01_KOR          / BX77CNBZLBPHZX97 / bs=2
      其他      →  MIKU_V4_Chinese         / BNGE7CP7EMTRSNC3 / bs=4

    仅生成工程 (mode="project_only"):
      固定       →  MIKU_V4X_Original_EVEC / BCNFCY43LB2LZCD4 / bs=0

    注意：Bank Select (bs) 由 VOCALOID4 在安装声库时自动分配，与安装顺序相关。
    上列 bs 值为常见默认值，若用户系统上声库 bs 编号不同，需在前端手动传入 vsqx_singer_bs 覆盖。
    """
    if mode == "project_only":
        return _VSQX_DEFAULT_PROJECT_ONLY
    return _VSQX_SINGER_MAP.get((language or "").lower(), _VSQX_DEFAULT_FULL)

def abs_norm(path: str) -> str:
    return os.path.abspath(os.path.normpath(path))


def path_len(path: str) -> int:
    return len(abs_norm(path))


def sanitize_stem(name: str) -> str:
    stem = os.path.splitext(os.path.basename(name))[0]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem)
    stem = re.sub(r"\s+", "_", stem).strip("._ ")
    return stem or uuid.uuid4().hex[:12]


def fit_stem_to_limit(base_dir: str, stem: str, limit: int = WINDOWS_SAFE_PATH_LIMIT) -> str:
    base_abs = abs_norm(base_dir)
    fixed_overhead = len(base_abs) + 1 + 4
    max_stem_len = limit - fixed_overhead
    if max_stem_len < 8:
        raise ValueError("工作目录太深，无法在 248 字符限制内保存文件。")

    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip("._ ")
    return stem or uuid.uuid4().hex[:12]


def build_job_paths(original_filename: str):
    stem = sanitize_stem(original_filename)
    
    # 【优化】为文件名注入 6 位随机标识符，彻底避免连续点击时发生文件覆盖/锁死冲突
    unique_suffix = uuid.uuid4().hex[:6]
    stem = f"{stem}_{unique_suffix}"
    
    stem = fit_stem_to_limit(str(WORK_DIR), stem)

    wav_path = WORK_DIR / f"{stem}.wav"
    lab_path = WORK_DIR / f"{stem}.lab"

    if path_len(str(wav_path)) > WINDOWS_SAFE_PATH_LIMIT or path_len(str(lab_path)) > WINDOWS_SAFE_PATH_LIMIT:
        raise ValueError("生成后的文件路径仍然超过 248 字符，请把项目目录放得更浅一些。")

    return stem, wav_path, lab_path

@app.after_request
def disable_keepalive(response):
    """
    强制告诉浏览器关闭当前连接，不复用 TCP Socket。
    彻底解决 Werkzeug 开发服务器在连续上传大文件时，因 Keep-Alive 复用导致的 Connection Reset (Failed to fetch) 问题。
    """
    response.headers["Connection"] = "close"
    return response

@app.errorhandler(404)
@app.errorhandler(405)
def api_error_as_json(e):
    """
    对 /api/* 路径的 404/405 错误统一返回 JSON，而不是回退到 SPA 的 index.html。
    避免前端 fetch().json() 因为收到 HTML (<!doctype ...) 而抛出
    'Unexpected token < is not valid JSON' 的问题。
    """
    if request.path.startswith("/api/"):
        code = getattr(e, "code", 500) or 500
        return jsonify({
            "error": getattr(e, "name", "Error"),
            "message": getattr(e, "description", str(e)),
        }), code
    raise e


@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def serve_frontend(path):
    if path.startswith("api/"):
        abort(404)

    full_path = (FRONTEND_DIST / path).resolve()
    if path and full_path.is_file():
        return send_from_directory(str(FRONTEND_DIST), path)

    index_path = FRONTEND_DIST / "index.html"
    if index_path.is_file():
        return send_from_directory(str(FRONTEND_DIST), "index.html")

    return jsonify({
        "error": "前端文件未找到",
        "message": "请在 frontend/ 目录下执行 npm install && npm run build",
        "expected_dir": str(FRONTEND_DIST)
    }), 404


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "version": "2.0.0",
        "app": "Audio Processing Aligner with MFA + PyWORLD"
    }), 200


@app.route("/api/debug/runtime", methods=["GET"])
def debug_runtime():
    return jsonify({
        "python_executable": sys.executable,
        "python_version": sys.version,
        "conda_prefix": os.environ.get("CONDA_PREFIX", ""),
        "env_dir": str(MFAChecker.env_dir()),
    }), 200


@app.route("/api/mfa/status", methods=["GET"])
def mfa_status():
    return jsonify(MFAChecker.get_status()), 200


@app.route("/api/pipeline/status", methods=["GET"])
def pipeline_status():
    try:
        status = pipeline.get_status()
        return jsonify({
            "success": True,
            "status": status
        }), 200
    except Exception as e:
        logger.error(f"查询状态失败: {e}", exc_info=True)
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


# 新增
@app.route("/api/aligner/status", methods=["GET"])
def aligner_status():
    """检查所有对齐后端（MFA / Qwen3）的可用状态"""
    try:
        mfa_ok, mfa_msg = MFAChecker.check_mfa_installed()
        alt_status = get_alt_aligner_status()
        return jsonify({
            "success": True,
            "backends": {
                "mfa": {
                    "available": mfa_ok,
                    "message": mfa_msg,
                    "requires_text": True,
                    "description": "Montreal Forced Aligner（传统音素对齐）",
                },
                **alt_status,
            }
        }), 200
    except Exception as e:
        logger.error(f"查询对齐器状态失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/align", methods=["POST"]) # 请替换为你实际的对齐接口路由
def align_audio():
    global mfa_is_running # 必须声明 global 才能修改这个全局变量
    
    # 1. 检查锁状态
    if mfa_is_running:
        return jsonify({
            "success": False, 
            "error": "上一个对齐任务正在运行中，请勿重复提交或频繁刷新页面！"
        }), 429
        
    try:
        # 2. 上锁
        mfa_is_running = True
        logger.info("MFA 对齐任务开始执行，全局锁已启用。")
        
        # 3. 这里执行你原本的对齐逻辑
        # ... 原来的 pipeline 运行代码 ...
        
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"对齐失败: {e}")
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        # 4. 无论成功还是失败，最终一定要释放锁
        mfa_is_running = False
        logger.info("MFA 对齐任务结束，全局锁已释放。")

@app.route("/api/pipeline/job/<job_id>", methods=["GET"])
def pipeline_job_status(job_id):
    job = get_job(job_id)

    if not job:
        return jsonify({
            "success": False,
            "error": "任务不存在"
        }), 404

    # _proc 是内部使用的子进程句柄（用于取消时 terminate），不是可序列化的
    # JSON 值，也不应该暴露给前端——轮询响应里过滤掉。
    safe_job = {k: v for k, v in job.items() if k != "_proc"}
    return jsonify({
        "success": True,
        "job": safe_job
    }), 200


@app.route("/api/pipeline/job/<job_id>/cancel", methods=["POST"])
def pipeline_job_cancel(job_id):
    """
    请求取消一个正在排队/运行中的后台任务（协作式取消，见 request_job_cancel
    上方注释）。任务会在下一个阶段边界（或批量模式下处理完当前对话框后）
    检测到取消标记并提前结束，status 变为 "cancelled"；如果该阶段持有子
    进程句柄（如 MFA 对齐），会尝试直接 terminate，无需等待整段跑完。

    任务已经是终态（done/failed/cancelled）时返回 404，前端应当把这种
    情况当作"已经结束，无需再取消"处理。
    """
    job = get_job(job_id)
    if not job:
        return jsonify({"success": False, "error": "任务不存在"}), 404

    ok = request_job_cancel(job_id)
    if not ok:
        return jsonify({"success": False, "error": "任务已结束，无法取消"}), 409

    return jsonify({"success": True, "status": "cancel_requested"}), 200


@app.route("/api/pipeline/formats", methods=["GET"])
def pipeline_formats():
    """获取支持的输出格式"""
    try:
        formats = pipeline.get_supported_formats()
        return jsonify({
            "success": True,
            "formats": formats
        }), 200
    except Exception as e:
        logger.error(f"查询格式失败: {e}", exc_info=True)
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


# =====================================================================
# 单词 → 音素 用户词典（功能 1）
# 支持任意数量、任意命名的独立词典（不支持 OpenUTAU）。
# =====================================================================

@app.route("/api/dictionary", methods=["GET"])
def dictionary_list_all():
    """列出所有独立词典（{name, notation, count}）。"""
    return jsonify({"success": True, "dictionaries": dictionary_manager.list_dictionaries()}), 200


@app.route("/api/dictionary", methods=["POST"])
def dictionary_create():
    """创建一本新的独立词典。body: {"name": "...", "notation": "synthesizerv"|"vocaloid"}"""
    data = request.get_json(force=True, silent=True) or {}
    name = data.get("name", "")
    notation = data.get("notation", "synthesizerv")
    try:
        created = dictionary_manager.create_dictionary(name, notation)
        return jsonify({"success": True, "dictionary": created}), 201
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/dictionary/<source>", methods=["DELETE"])
def dictionary_delete_all(source):
    """删除整本独立词典。"""
    existed = dictionary_manager.delete_dictionary(source)
    if not existed:
        return jsonify({"success": False, "error": "词典不存在"}), 404
    return jsonify({"success": True}), 200


@app.route("/api/dictionary/<source>", methods=["PATCH"])
def dictionary_rename(source):
    """重命名一本独立词典。body: {"name": "新名称"}"""
    data = request.get_json(force=True, silent=True) or {}
    new_name = data.get("name", "")
    try:
        renamed = dictionary_manager.rename_dictionary(source, new_name)
        return jsonify({"success": True, "dictionary": renamed}), 200
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/dictionary/<source>", methods=["GET"])
def dictionary_list(source):
    """列出指定来源词典的全部词条"""
    try:
        entries = dictionary_manager.list_entries(source)
        return jsonify({
            "success": True,
            "source": source,
            "entries": entries,
            "count": len(entries),
        }), 200
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/dictionary/<source>/entry", methods=["POST"])
def dictionary_upsert(source):
    """新增或更新单个词条"""
    data = request.get_json(force=True, silent=True) or {}
    word = data.get("word", "")
    phonemes = data.get("phonemes", "")
    try:
        dictionary_manager.upsert_entry(source, word, phonemes)
        return jsonify({"success": True}), 200
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/dictionary/<source>/entry", methods=["DELETE"])
def dictionary_delete(source):
    """删除单个词条"""
    data = request.get_json(force=True, silent=True) or {}
    word = data.get("word", "") or request.args.get("word", "")
    try:
        existed = dictionary_manager.delete_entry(source, word)
        if not existed:
            return jsonify({"success": False, "error": "词条不存在"}), 404
        return jsonify({"success": True}), 200
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


def _safe_filename_component(name: str) -> str:
    """把任意词典名转成可安全放进 Content-Disposition 的文件名片段。"""
    import re as _re
    cleaned = _re.sub(r'[\\/:*?"<>|\r\n]+', "_", (name or "dictionary").strip()) or "dictionary"
    return cleaned[:80]


def _ascii_fallback_filename(name: str) -> str:
    """
    生成一个仅含 ASCII 字符的文件名，用作 Content-Disposition 里传统
    filename= 参数的取值。

    【中文词典名无法下载 CSV 的根因修复】HTTP 头的取值按规范只能是
    ASCII 字节（RFC 6266），此前 filename= 参数直接塞入原始中文字符，
    是一个非法的头内容——Chrome 等浏览器在解析到这种非法 filename=
    时会把整个 Content-Disposition 头判定为不可用（哪怕后面还带着
    合法的 filename* 扩展参数），表现出来就是点击"导出 CSV"没有反应，
    文件下载不下来。
    真正的中文文件名交给 filename*=UTF-8''... 这个符合 RFC 5987 编码
    规则的扩展参数传递，支持它的浏览器都会优先使用并正确显示中文
    文件名；这里的 filename= 只是给不支持 filename* 的极少数客户端
    兜底，所以把非 ASCII 字符都替换掉，保证整个头都是合法 ASCII。
    """
    ascii_only = name.encode("ascii", "ignore").decode("ascii").strip()
    ascii_only = "".join(ch if ch.isalnum() or ch in "_-." else "_" for ch in ascii_only)
    ascii_only = ascii_only.strip("_") or "dictionary"
    return ascii_only[:80]


@app.route("/api/dictionary/<source>/export", methods=["GET"])
def dictionary_export(source):
    """导出词典。?format=json（默认，直接返回 JSON）或 ?format=csv（文件下载）"""
    fmt = request.args.get("format", "json").lower()
    safe_name = _safe_filename_component(source)
    try:
        if fmt == "csv":
            csv_text = dictionary_manager.export_csv(source)
            # 加 UTF-8 BOM，避免 Excel 等工具把含中文/日文音素的 CSV 误判成
            # 其他编码打开后出现乱码（这也是此前"CSV 词典无法正常使用"
            # 反馈的常见成因之一）。
            csv_bytes = ("\ufeff" + csv_text).encode("utf-8")
            ascii_name = _ascii_fallback_filename(safe_name)
            return Response(
                csv_bytes,
                mimetype="text/csv",
                headers={
                    "Content-Disposition": (
                        f"attachment; filename={ascii_name}_dictionary.csv; "
                        f"filename*=UTF-8''{quote(safe_name)}_dictionary.csv"
                    )
                },
            )
        data = dictionary_manager.export_json(source)
        return jsonify({"success": True, "source": source, "data": data}), 200
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


def _extract_entries_from_json_payload(payload: object, source: str):
    """
    尽量宽松地从导入的 JSON 中解析出 {WORD: phonemes} 词条字典。

    支持三种常见形状：
      1) 扁平格式：{"WORD": "phones", ...}
      2) 本模块 export_json() 的单词典格式：{"notation": "...", "entries": {...}}
      3) 旧版 / 带词典名包裹的格式：{"<某词典名>": {"notation":...,"entries":{...}}}
         或 {"<某词典名>": {"WORD": "phones", ...}}
         —— 包裹键若与目标词典名 source 不同也没关系，只要值是合法词条结构
         就按第一个匹配的取用，方便用户重命名后再导入。
    """
    if not isinstance(payload, dict) or not payload:
        return None

    # 形状 2
    if isinstance(payload.get("entries"), dict):
        return payload["entries"]

    # 形状 3：优先精确匹配 source，否则取第一个看起来像词典的值
    candidates = [payload[source]] if source in payload else list(payload.values())
    for inner in candidates:
        if isinstance(inner, dict):
            if isinstance(inner.get("entries"), dict):
                return inner["entries"]
            if inner and all(not isinstance(v, dict) for v in inner.values()):
                return inner

    # 形状 1：扁平词条字典（值全部是字符串/非 dict）
    if all(not isinstance(v, dict) for v in payload.values()):
        return payload

    return None


@app.route("/api/dictionary/<source>/import", methods=["POST"])
def dictionary_import(source):
    """
    导入词典。若目标词典名不存在会自动创建。支持两种方式：
      1) multipart/form-data 上传文件（file 字段，.csv 或 .json），
         可选 overwrite / notation 表单字段（notation 仅在自动创建新词典
         时生效，默认 true / synthesizerv）
      2) application/json 请求体
         {"entries": {"WORD": "phones", ...}, "overwrite": true, "notation": "..."}
    """
    try:
        if "file" in request.files:
            f = request.files["file"]
            overwrite = request.form.get("overwrite", "true").lower() != "false"
            notation = request.form.get("notation", "synthesizerv")
            filename = (f.filename or "").lower()
            raw = f.read().decode("utf-8-sig")

            if filename.endswith(".json"):
                payload = json.loads(raw)
                entries = _extract_entries_from_json_payload(payload, source)
                if entries is None:
                    return jsonify({"success": False, "error": "JSON 格式不正确，未能解析出词条"}), 400
                added, updated = dictionary_manager.bulk_import(source, entries, overwrite=overwrite, notation=notation)
            else:
                added, updated = dictionary_manager.import_csv_text(source, raw, overwrite=overwrite, notation=notation)
        else:
            payload = request.get_json(force=True, silent=True) or {}
            entries = payload.get("entries", {})
            overwrite = bool(payload.get("overwrite", True))
            notation = payload.get("notation", "synthesizerv")
            added, updated = dictionary_manager.bulk_import(source, entries, overwrite=overwrite, notation=notation)

        return jsonify({"success": True, "added": added, "updated": updated}), 200
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logger.error(f"词典导入失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": f"导入失败: {str(e)}"}), 500


# =====================================================================
# 文本优化弹窗（"优化文本"按钮）：纯文本转换，只影响调用方传入的这一段
# 文本本身，不落盘、不触碰 MFA / TTS / 对齐 / 词典等任何其它后端流程。
# =====================================================================

@app.route("/api/text/optimize", methods=["POST"])
def text_optimize():
    """
    文本优化弹窗统一入口。body: {"text": "...", "action": "smart" |
    "number_only" | "digit_to_words" | "symbol_only" | "add_spaces" |
    "strip_symbols" | "newline_after_comma" | "newline_after_period" |
    "newline_every_n" | "hyphen_to_space" | "add_spaces_uppercase" |
    "uppercase_to_lowercase" | "lowercase_to_uppercase" |
    "capitalize_words" | "traditional_to_simplified" |
    "simplified_to_traditional" | "english_to_katakana" |
    "english_to_hiragana" | "ja_kanji_to_katakana" |
    "ja_kanji_to_hiragana" | "hiragana_to_katakana" |
    "katakana_to_hiragana", "language":
    "cmn"|"yue"|"eng"|"jpn"|"kor"（仅
    smart/number_only/digit_to_words/symbol_only 需要，其余 action 与
    语种无关，可不传）, "n": 2（仅 newline_every_n 需要，表示"每几句插入
    一次换行"，不传时默认 2）}
    """
    data = request.get_json(force=True, silent=True) or {}
    text = data.get("text", "")
    action = data.get("action", "")
    language = data.get("language", "zh")
    n = data.get("n", 2)
    result = text_processor.process_text(text, action, language, n)
    return jsonify(result), (200 if result.get("success") else 400)


# =====================================================================
# 英文 G2P：将英文文本转换为 ARPABET 音素序列
# =====================================================================

_g2p_en_instance = None

def _get_g2p_en():
    """惰性加载 g2p_en.G2p 实例（首次调用较慢，之后复用）。"""
    global _g2p_en_instance
    if _g2p_en_instance is None:
        from g2p_en import G2p
        _g2p_en_instance = G2p()
    return _g2p_en_instance


@app.route("/api/english/extract-g2p", methods=["POST"])
def english_extract_g2p():
    """
    英文文本 -> ARPABET 音素转换接口。
    请求体: { text, case_sensitive, include_numbers, split_by_space }
    返回体: { results: [ { word, arpa }, ... ] }
    """
    try:
        data = request.get_json(force=True) or {}
        text = (data.get("text") or "").strip()
        case_sensitive = bool(data.get("case_sensitive", False))
        include_numbers = bool(data.get("include_numbers", True))
        split_by_space = bool(data.get("split_by_space", True))

        if not text:
            return jsonify({"results": []})

        if split_by_space:
            words = [w for w in text.split(" ") if w]
        else:
            words = re.findall(r"[A-Za-z']+|\d+", text)

        g2p = _get_g2p_en()
        results = []
        for raw_word in words:
            lookup_word = raw_word if case_sensitive else raw_word.lower()

            if raw_word.isdigit() and not include_numbers:
                results.append({"word": raw_word, "arpa": ""})
                continue

            try:
                phonemes = g2p(lookup_word)
                # g2p_en 会在词间插入空格 token，以及标点原样返回，需过滤为纯音素
                arpa_tokens = [p for p in phonemes if p != " " and re.match(r"^[A-Z]+[0-2]?$", p)]
                arpa = " ".join(arpa_tokens)
            except Exception as inner_e:
                logging.warning(f"G2P conversion failed for word '{raw_word}': {inner_e}")
                arpa = ""

            results.append({"word": raw_word, "arpa": arpa})

        return jsonify({"results": results})

    except Exception as e:
        logging.exception("english_extract_g2p failed")
        return jsonify({"error": str(e)}), 500


# =====================================================================
# 应用设置：模型自动更新 / 镜像站下载（功能 2）
# =====================================================================

# WhisperX / NeMo Forced Aligner / Qwen3-TTS 微服务的固定本地地址（与
# alt_aligners.py 里 WhisperXAligner.DEFAULT_ENDPOINT /
# NeMoForcedAligner.DEFAULT_ENDPOINT、tts_processor.py 里
# QWEN3_TTS_BASE_URL 使用的端口保持一致）。
#
# 【2026-08 起】Qwen3-ASR / Qwen3-ForcedAligner 已迁入本进程（.mfa_env）
# 内本地加载，不再是独立微服务，因此不再需要一个可探活/可 /restart 的
# 基地址——它俩的 HF_HUB_OFFLINE / HF_ENDPOINT 生效方式与本进程自身完全
# 一致，保存新设置后无法像独立微服务那样自我重启生效，需要用户手动重启
# 整个程序（见 app_settings.py 模块顶部说明、下方 update_settings() 里
# 返回的 restart 结果）。WhisperX 反过来迁出为独立微服务
# （whisperx_server.py / .whisperx_env），新增 _WHISPERX_BASE_URL。
_WHISPERX_BASE_URL = "http://127.0.0.1:5854"
_NEMO_BASE_URL = "http://127.0.0.1:5852"
_QWEN3TTS_BASE_URL = "http://127.0.0.1:5853"


def _restart_microservice(base_url: str, display_name: str) -> Dict[str, str]:
    """
    尝试让一个独立运行的微服务（Qwen3-ASR / NeMo）自我重启，以应用刚保存的
    模型下载设置（HF_HUB_OFFLINE / HF_ENDPOINT 只在进程启动时读取一次）。

    这两个微服务是否在运行完全取决于用户是否手动开了对应的独立
    conda/venv 终端窗口——没开不算错误，只是"无需重启"。

    Returns
    -------
    {"status": "restarted" | "not_running" | "failed", "detail": str}
    """
    try:
        # 先探活：微服务可能压根没启动，这是正常情况
        requests.get(base_url + "/", timeout=1.5)
    except requests.exceptions.RequestException:
        return {"status": "not_running", "detail": ""}

    try:
        requests.post(base_url + "/restart", timeout=3)
        logger.info(f"已触发 {display_name} 微服务重启 ({base_url})")
        return {"status": "restarted", "detail": ""}
    except requests.exceptions.RequestException as e:
        logger.warning(f"触发 {display_name} 微服务重启失败: {e}")
        return {"status": "failed", "detail": str(e)}


@app.route("/api/settings", methods=["GET"])
def get_settings():
    try:
        settings = app_settings.load_settings()
        return jsonify({"success": True, "settings": settings}), 200
    except Exception as e:
        logger.error(f"读取设置失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/settings", methods=["POST"])
def update_settings():
    """
    更新设置并写入共享配置文件，然后自动尝试重启 WhisperX / NeMo /
    Qwen3-TTS 三个独立微服务进程，让 HF_HUB_OFFLINE / HF_ENDPOINT 立即
    生效——不再需要用户手动去关闭再重开那几个独立终端窗口。

    每个微服务是否成功重启（或本来就没在运行）会在返回的 "restart"
    字段里分别标出，前端据此展示准确的结果提示。

    【2026-08 起】Qwen3-ASR / Qwen3-ForcedAligner 已迁入本进程（app.py）
    内本地加载，不再是可以单独重启的微服务，因此不出现在 restart_result
    里——这两项的新下载设置需要用户手动重启整个程序才会生效，前端应在
    提示文案中单独说明，不要让用户误以为它们和 WhisperX/NeMo/Qwen3-TTS
    一样"保存即生效"。
    """
    data = request.get_json(force=True, silent=True) or {}
    try:
        settings = app_settings.save_settings(data)

        # 【2026-08 起】launcher.py 改用 CREATE_NO_WINDOW 拉起本进程，不再
        # 分配任何控制台窗口，所以下面这次调用在正常发布环境下是无操作
        # （GetConsoleWindow() 返回空句柄，函数直接返回 False，不算错误）。
        # 保留这次调用只是为了兼容"直接用 `python app.py` 在真实终端里
        # 调试"的场景——这种场景下确实有一个真实控制台窗口，调用仍然有效。
        try:
            app_settings.apply_console_visibility()
        except Exception as e:
            logger.warning(f"⚠️  设置控制台窗口显示状态失败（不影响服务本身运行）: {e}")

        restart_result = {
            "whisperx": _restart_microservice(_WHISPERX_BASE_URL, "WhisperX"),
            "nemo": _restart_microservice(_NEMO_BASE_URL, "NeMo Forced Aligner"),
            "qwen3tts": _restart_microservice(_QWEN3TTS_BASE_URL, "Qwen3-TTS"),
        }

        return jsonify({
            "success": True,
            "settings": settings,
            "restart": restart_result,
            "message": "设置已保存",
        }), 200
    except Exception as e:
        logger.error(f"保存设置失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/upload", methods=["POST"])
def upload_wav_and_text():
    """上传音频和文本（仅保存，不处理）"""
    try:
        if "audio_file" not in request.files:
            return jsonify({"error": "缺少 audio_file"}), 400
        if "text" not in request.form:
            return jsonify({"error": "缺少 text"}), 400

        audio_file = request.files["audio_file"]
        text = request.form.get("text", "").strip()

        if not audio_file or not text:
            return jsonify({"error": "输入无效"}), 400

        stem, wav_path, lab_path = build_job_paths(audio_file.filename or "audio.wav")

        audio_file.save(str(wav_path))
        lab_path.write_text(text + "\n", encoding="utf-8")

        return jsonify({
            "success": True,
            "stem": stem,
            "wav_path": str(wav_path),
            "lab_path": str(lab_path),
            "lab": text,
            "lab_content": text,
            "message": "已保存同名 wav / lab"
        }), 200

    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("上传保存失败: %s", e, exc_info=True)
        return jsonify({"error": f"保存失败: {str(e)}"}), 500


@app.route("/api/mfa/process", methods=["POST"])
def process_mfa():
    """MFA 自动标注处理"""
    try:
        if "audio_file" not in request.files:
            return jsonify({"error": "缺少 audio_file"}), 400
        if "text" not in request.form:
            return jsonify({"error": "缺少 text"}), 400

        audio_file = request.files["audio_file"]
        text = request.form.get("text", "").strip()
        language = request.form.get("language", "cmn")

        if not audio_file or not text:
            return jsonify({"error": "输入无效"}), 400

        result = mfa_processor.process(audio_file, text, language)

        if result.get("success"):
            return jsonify(result), 200

        return jsonify({
            "success": False,
            "error": result.get("error", "处理失败"),
            "processing_time_ms": result.get("processing_time", 0)
        }), 500

    except Exception as e:
        logger.error("处理错误: %s", e, exc_info=True)
        return jsonify({"error": f"处理出错: {str(e)}"}), 500

def run_pipeline_job(
    job_id: str,
    wav_path: str,
    text: str,
    language: str,
    output_format: str,
    project_title: str,
    bpm: float,
    base_pitch: int,
    f0_method: str,
    f0_smooth: bool,
    f0_smooth_window: int,
    use_double_precision: bool,
    f0_floor: float,
    f0_ceil: float,
    refine_pitch: bool,
    export_pitch_line: bool,
    f0_device: str = "auto",
    crepe_model: str = "full",
    aligner_backend: str = "mfa",
    whisperx_model: str = "large-v3",
    nemo_model: str = "",
    english_word_align: bool = False,
    ja_disable_katakana: bool = False,
    vsqx_singer: str = "MIKU_V4_Chinese",
    vsqx_singer_id: str = "BNGE7CP7EMTRSNC3",
    vsqx_singer_bs: int = 4,
    word_phoneme_map: bool = False,
    dict_source: str = "default",
    vsqx_pitch_smooth_window: int = 5,
    whisperx_batch_size: int = 16,
    qwen3_batch_size: int = 8,
    aligner_device: str = "auto",
    align_pitch_shift_semitones: float = 0.0,
    fill_short_rests: bool = False,
    fill_short_rests_max_length: str = "16",
):
    try: # <--- Added the missing try block here
        class FileStorageWrapper:
            def __init__(self, local_path):
                self.path = os.path.abspath(local_path)
                self.filename = os.path.basename(local_path)

            def save(self, dst):
                # 如果目标路径和当前文件路径不同，则执行复制
                import shutil
                if os.path.abspath(dst) != self.path:
                    shutil.copy(self.path, dst)

            def seek(self, *args, **kwargs):
                # 兼容 pipeline.py 里的 audio_file.seek(0)
                pass

        # 将路径字符串包装为兼容的对象
        compat_audio_file = FileStorageWrapper(wav_path)
        # ========================================

        result = pipeline.process_full(
            audio_file=compat_audio_file,  # 这里改为传入包装后的对象
            text=text,
            language=language,
            output_format=output_format,
            project_title=project_title,
            bpm=bpm,
            base_pitch=base_pitch,
            f0_method=f0_method,
            f0_smooth=f0_smooth,
            f0_smooth_window=f0_smooth_window,
            use_double_precision=use_double_precision,
            f0_floor=f0_floor,
            f0_ceil=f0_ceil,
            refine_pitch=refine_pitch,
            export_pitch_line=export_pitch_line,
            vsqx_pitch_smooth_window=vsqx_pitch_smooth_window,
            f0_device=f0_device,
            crepe_model=crepe_model,
            aligner_backend=aligner_backend,
            aligner_device=aligner_device,
            whisperx_model=whisperx_model,
            whisperx_batch_size=whisperx_batch_size,
            qwen3_batch_size=qwen3_batch_size,
            nemo_model=(nemo_model or None),
            english_word_align=english_word_align,
            ja_disable_katakana=ja_disable_katakana,
            vsqx_singer=vsqx_singer,
            vsqx_singer_id=vsqx_singer_id,
            vsqx_singer_bs=vsqx_singer_bs,
            word_phoneme_map=word_phoneme_map,
            dict_source=dict_source,
            align_pitch_shift_semitones=align_pitch_shift_semitones,
            fill_short_rests=fill_short_rests,
            fill_short_rests_max_length=fill_short_rests_max_length,
            cancel_check=lambda: is_job_cancel_requested(job_id),
            on_process_start=lambda proc: set_job_process_handle(job_id, proc),
            stage_cb=lambda stage, status: set_job(job_id, stage=stage, stage_status=status),
        )

        if result.get("success"):
            set_job(
                job_id,
                status="done",
                finished_at=datetime.now().isoformat(),
                result=result,
            )
        elif result.get("stage") == "cancelled":
            set_job(
                job_id,
                status="cancelled",
                finished_at=datetime.now().isoformat(),
                error=result.get("error", "用户已取消"),
                result=result,
            )
        else:
            set_job(
                job_id,
                status="failed",
                finished_at=datetime.now().isoformat(),
                error=result.get("error"),
                result=result,
            )

    except Exception as e:
        logger.exception("后台任务异常")

        set_job(
            job_id,
            status="failed",
            finished_at=datetime.now().isoformat(),
            error=str(e),
        )


@app.route("/api/pipeline/full", methods=["POST"])
def pipeline_full_process():
    """
    MFA + F0 + 工程文件生成
    异步后台任务版
    """
    try:
        if "audio_file" not in request.files:
            return jsonify({"error": "缺少 audio_file"}), 400

        if "text" not in request.form:
            return jsonify({"error": "缺少 text"}), 400

        audio_file = request.files["audio_file"]
        text = request.form.get("text", "").strip()

        language = request.form.get("language", "cmn")
        output_format = request.form.get("format", "sv")
        project_title = request.form.get("title", "Project")

        bpm = float(request.form.get("bpm", 120))
        base_pitch = int(request.form.get("base_pitch", 60))

        f0_method = request.form.get("f0_method", "dio")
        f0_smooth = request.form.get("f0_smooth", "true").lower() == "true"

        f0_device = request.form.get("f0_device", "auto")
        crepe_model = request.form.get("crepe_model", "full")

        f0_smooth_window = int(
            request.form.get("f0_smooth_window", 5)
        )

        use_double_precision = (
            request.form.get("precision", "single").lower()
            == "double"
        )

        f0_floor = float(request.form.get("f0_floor", 71.0))
        f0_ceil = float(request.form.get("f0_ceil", 800.0))

        fill_short_rests, fill_short_rests_max_length = _parse_fill_short_rests(request.form)

        # 【修复】前端发送的是 auto_note_pitch，而非 refine_pitch
        refine_pitch = (
            request.form.get("auto_note_pitch", "false").lower()
            == "true"
        )

        # 【修复】前端发送的 export_pitch_line 决定是否将 F0 曲线写入工程文件
        export_pitch_line = (
            request.form.get("export_pitch_line", "true").lower()
            == "true"
        )

        # VSQX PIT 曲线平滑窗口（仅 output_format == vsqx 时生效，其余格式忽略）
        vsqx_pitch_smooth_window = int(
            request.form.get("vsqx_pitch_smooth_window", 5)
        )

        aligner_backend = request.form.get("aligner_backend", "mfa")
        if aligner_backend not in ("mfa", "whisperx", "qwen3_asr", "qwen3_aligner", "nemo_aligner"):
            aligner_backend = "mfa"

        # 【修复】此路由此前从未解析 aligner_device 表单字段，导致提交到
        # /api/pipeline/full 的任务无论前端"对齐工具运行设备"选择什么，
        # 实际都会按 run_pipeline_job 的默认值 "auto" 静默运行——与
        # pipeline.py 里 WhisperX/Qwen3-FA/NeMo-FA 曾经历过的
        # aligner_device 失效是同一类问题。这里补齐解析，写法与下方
        # 其它路由（如 process_mfa_only 对应路由）保持一致。
        aligner_device = request.form.get("aligner_device", "").strip() or "auto"

        whisperx_model = request.form.get("whisperx_model", "large-v3")
        if whisperx_model not in ("large-v3", "large-v3-turbo", "large-v2", "medium", "small", "base", "tiny"):
            whisperx_model = "large-v3"

        # WhisperX 推理批大小：仅在 device 实际解析为 cuda 时才真正影响显存
        # 占用，CPU 模式下该值基本不产生效果，但依然接受并透传（不强制
        # 覆盖），避免前端/后端逻辑不一致。夹到 [1, 64] 防止误输入极端值。
        try:
            whisperx_batch_size = int(request.form.get("whisperx_batch_size", 16))
        except (TypeError, ValueError):
            whisperx_batch_size = 16
        whisperx_batch_size = max(1, min(whisperx_batch_size, 64))

        # Qwen3-ASR / Qwen3-ForcedAligner / NeMo Forced Aligner 共用批大小：
        # 语义与 whisperx_batch_size 不完全相同（Qwen3-ASR 直接对应
        # max_inference_batch_size；Qwen3-FA / NeMo-FA 只作为显存不足自动
        # 降级重试的参考值，见 alt_aligners.py / nemo_server.py 里的
        # 说明），但校验规则保持一致。
        try:
            qwen3_batch_size = int(request.form.get("qwen3_batch_size", 8))
        except (TypeError, ValueError):
            qwen3_batch_size = 8
        qwen3_batch_size = max(1, min(qwen3_batch_size, 64))

        # NeMo Forced Aligner 模型覆盖（可选）：留空则由 NeMoForcedAligner
        # 按语言使用内置默认模型（见 alt_aligners.NeMoForcedAligner.LANGUAGE_MODELS）
        nemo_model = request.form.get("nemo_model", "").strip()

        english_word_align = request.form.get("english_word_align", "false").lower() == "true"
        # "关闭英语转片假名"：仅日语（jpn）有意义，其它语种恒为 False。
        ja_disable_katakana = (
            language == "jpn"
            and request.form.get("ja_disable_katakana", "false").lower() == "true"
        )
        word_phoneme_map   = request.form.get("word_phoneme_map",   "false").lower() == "true"

        # 对齐辅助移调（半音）：仅影响送入对齐后端的临时音频副本，不影响
        # F0 提取或最终工程文件音高。
        align_pitch_shift_semitones = _parse_align_pitch_shift(
            request.form.get("align_pitch_shift_semitones", 0)
        )

        # 【解耦】前端不再要求用户手动开启"英语单词级对齐"开关才能使用
        # "单词映射音素"/词典来源功能——只要用户开启了 word_phoneme_map，
        # 就在后端自动补上 english_word_align=True（日语场景下，只有在
        # 用户已关闭"英语转片假名"时才会补，因为否则英语单词已被转换为
        # 片假名读音，不再是可单独映射音素的英语单词）；用户仍可手动开启
        # english_word_align 以获得其独立效果（英语单词直接输出而不拆分
        # 为 ARPABET），两者互不冲突，取或即可。
        if word_phoneme_map and (language != "jpn" or ja_disable_katakana):
            english_word_align = True

        dict_source = _normalize_dict_source(request.form.get("dict_source", "default"))

        vsqx_singer    = request.form.get("vsqx_singer",    "MIKU_V4_Chinese")
        vsqx_singer_id = request.form.get("vsqx_singer_id", "BNGE7CP7EMTRSNC3")
        vsqx_singer_bs = int(request.form.get("vsqx_singer_bs", 4))

        # 输出格式为 vsqx 时，按语种自动覆盖声库（忽略前端传值，保证正确性）
        if output_format == "vsqx":
            vsqx_singer, vsqx_singer_id, vsqx_singer_bs = _select_vsqx_singer(language, "full")
            logger.info(
                "VSQX 声库自动选择 [language=%s]: %s / %s / bs=%d",
                language, vsqx_singer, vsqx_singer_id, vsqx_singer_bs,
            )

        stem, wav_path, lab_path = build_job_paths(audio_file.filename or "audio.wav")

        audio_file.save(str(wav_path))

        lab_path.write_text(
            text + "\n",
            encoding="utf-8"
        )

        job_id = uuid.uuid4().hex

        set_job(
            job_id,
            status="queued",
            created_at=datetime.now().isoformat(),
            stage="align",
            stage_status="start",
        )

        Thread(
            target=run_pipeline_job,
            daemon=True,
            args=(
                job_id,
                str(wav_path),
                text,
                language,
                output_format,
                project_title,
                bpm,
                base_pitch,
                f0_method,
                f0_smooth,
                f0_smooth_window,
                use_double_precision,
                f0_floor,
                f0_ceil,
                refine_pitch,
                export_pitch_line,
                f0_device,
                crepe_model,
                aligner_backend,
                whisperx_model,
                nemo_model,
                english_word_align,
            ),
            # 【修复位置参数错位 bug】english_word_align 之后的字段全部改用
            # 关键字参数传递，摆脱位置参数顺序依赖。
            #
            # 原因：run_pipeline_job 签名里 ja_disable_katakana 排在
            # english_word_align 和 vsqx_singer 之间（第 23 位），但这里的
            # args 元组过去把 vsqx_singer 及其后续字段都按位置往后排，没有
            # 对应在第 23 位插入 ja_disable_katakana 的值。结果 args 元组
            # 第 23 项（本想传 vsqx_singer）被顶替去匹配 ja_disable_katakana
            # 形参，而 kwargs 里又显式传了一次 ja_disable_katakana，导致：
            #   TypeError: run_pipeline_job() got multiple values for
            #   argument 'ja_disable_katakana'
            # 即使没有这个报错暴露问题，vsqx_singer 之后的所有字段也会
            # 依次错位一格（例如 vsqx_singer_bs 的值被塞进 word_phoneme_map
            # 这个布尔形参），是"跑起来但结果全错"的隐蔽坑。只要函数签名
            # 里还留有位置参数，插入新形参就有重蹈覆辙的风险；改成清一色
            # 关键字参数后，以后插入新字段、调整顺序都不会再影响已有调用。
            kwargs=dict(
                vsqx_singer=vsqx_singer,
                vsqx_singer_id=vsqx_singer_id,
                vsqx_singer_bs=vsqx_singer_bs,
                word_phoneme_map=word_phoneme_map,
                dict_source=dict_source,
                vsqx_pitch_smooth_window=vsqx_pitch_smooth_window,
                whisperx_batch_size=whisperx_batch_size,
                align_pitch_shift_semitones=align_pitch_shift_semitones,
                qwen3_batch_size=qwen3_batch_size,
                aligner_device=aligner_device,
                fill_short_rests=fill_short_rests,
                fill_short_rests_max_length=fill_short_rests_max_length,
                ja_disable_katakana=ja_disable_katakana,
            ),
        ).start()

        return jsonify(
            {
                "success": True,
                "job_id": job_id,
                "status": "queued",
            }
        ), 202

    except Exception as e:
        logger.exception("完整流程启动失败")
        return jsonify({"error": str(e)}), 500
    

# =====================================================================
# 替换原有的 pipeline_mfa_only 函数，新增 run_mfa_only_job 异步任务
# =====================================================================

def run_mfa_only_job(job_id: str, wav_path: str, text: str, language: str,
                     aligner_backend: str = "mfa", f0_device: str = "auto",
                     whisperx_model: str = "large-v3",
                     nemo_model: str = "",
                     english_word_align: bool = False,
                     ja_disable_katakana: bool = False,
                     whisperx_batch_size: int = 16,
                     qwen3_batch_size: int = 8,
                     aligner_device: Optional[str] = None,
                     align_pitch_shift_semitones: float = 0.0):
    try:
        set_job(
            job_id,
            status="running",
            started_at=datetime.now().isoformat(),
            stage="align",
            stage_status="start",
        )

        # 伪造 FileStorage 包装器，兼容 pipeline 的写入逻辑
        class FileStorageWrapper:
            def __init__(self, local_path):
                self.path = os.path.abspath(local_path)
                self.filename = os.path.basename(local_path)

            def save(self, dst):
                import shutil
                if os.path.abspath(dst) != self.path:
                    shutil.copy(self.path, dst)

            def seek(self, *args, **kwargs):
                pass

        compat_audio_file = FileStorageWrapper(wav_path)

        # 执行对齐标注
        result = pipeline.process_mfa_only(compat_audio_file, text, language,
                                           aligner_backend=aligner_backend,
                                           f0_device=f0_device,
                                           aligner_device=aligner_device,
                                           whisperx_model=whisperx_model,
                                           whisperx_batch_size=whisperx_batch_size,
                                           qwen3_batch_size=qwen3_batch_size,
                                           nemo_model=(nemo_model or None),
                                           english_word_align=english_word_align,
                                           ja_disable_katakana=ja_disable_katakana,
                                           align_pitch_shift_semitones=align_pitch_shift_semitones,
                                           cancel_check=lambda: is_job_cancel_requested(job_id),
                                           on_process_start=lambda proc: set_job_process_handle(job_id, proc))

        if result.get("success"):
            set_job(
                job_id,
                status="done",
                stage="align",
                stage_status="done",
                finished_at=datetime.now().isoformat(),
                result=result,
            )
        elif result.get("stage") == "cancelled":
            set_job(
                job_id,
                status="cancelled",
                finished_at=datetime.now().isoformat(),
                error=result.get("error", "用户已取消"),
                result=result,
            )
        else:
            set_job(
                job_id,
                status="failed",
                finished_at=datetime.now().isoformat(),
                error=result.get("error"),
                result=result,
            )

    except Exception as e:
        logger.exception("后台MFA任务异常")
        set_job(
            job_id,
            status="failed",
            finished_at=datetime.now().isoformat(),
            error=str(e),
        )


@app.route("/api/pipeline/mfa-only", methods=["POST"])
def pipeline_mfa_only():
    """仅执行 MFA 标注 (异步后台任务轮询版)"""
    try:
        if "audio_file" not in request.files:
            return jsonify({"error": "缺少 audio_file"}), 400

        audio_file = request.files["audio_file"]
        text = request.form.get("text", "").strip()
        language = request.form.get("language", "cmn")

        aligner_backend = request.form.get("aligner_backend", "mfa")
        if aligner_backend not in ("mfa", "whisperx", "qwen3_asr", "qwen3_aligner", "nemo_aligner"):
            aligner_backend = "mfa"
        f0_device = request.form.get("f0_device", "auto")

        # 对齐工具（WhisperX/Qwen3/NeMo）运行设备，与 f0_device（F0 提取设备）解耦。
        # 未提交该字段时传 None，让 pipeline._run_alignment 按约定回退到 f0_device。
        aligner_device = request.form.get("aligner_device", "").strip() or None

        whisperx_model = request.form.get("whisperx_model", "large-v3")
        if whisperx_model not in ("large-v3", "large-v3-turbo", "large-v2", "medium", "small", "base", "tiny"):
            whisperx_model = "large-v3"

        try:
            whisperx_batch_size = int(request.form.get("whisperx_batch_size", 16))
        except (TypeError, ValueError):
            whisperx_batch_size = 16
        whisperx_batch_size = max(1, min(whisperx_batch_size, 64))

        # Qwen3-ASR / Qwen3-ForcedAligner / NeMo Forced Aligner 共用批大小
        # （语义说明见 pipeline.py _run_alignment() 顶部注释）。
        try:
            qwen3_batch_size = int(request.form.get("qwen3_batch_size", 8))
        except (TypeError, ValueError):
            qwen3_batch_size = 8
        qwen3_batch_size = max(1, min(qwen3_batch_size, 64))

        # NeMo Forced Aligner 模型覆盖（可选）：留空则由 NeMoForcedAligner
        # 按语言使用内置默认模型
        nemo_model = request.form.get("nemo_model", "").strip()

        english_word_align = request.form.get("english_word_align", "false").lower() == "true"
        # "关闭英语转片假名"：仅日语（jpn）有意义。
        ja_disable_katakana = (
            language == "jpn"
            and request.form.get("ja_disable_katakana", "false").lower() == "true"
        )

        # 对齐辅助移调（半音）：仅影响送入对齐后端的临时音频副本。
        align_pitch_shift_semitones = _parse_align_pitch_shift(
            request.form.get("align_pitch_shift_semitones", 0)
        )

        # WhisperX / Qwen3-ASR 支持纯 ASR 模式，文本可选；
        # Qwen3-ForcedAligner / NeMo Forced Aligner 都是强制对齐，必须提供参考文本
        text_optional = aligner_backend in ("whisperx", "qwen3_asr")
        if not audio_file or (not text and not text_optional):
            return jsonify({"error": "输入无效（MFA / Qwen3-ForcedAligner / NeMo Forced Aligner 模式需要文本）"}), 400

        # 1. 马上保存文件，生成路径
        stem, wav_path, lab_path = build_job_paths(audio_file.filename or "audio.wav")
        audio_file.save(str(wav_path))

        # 2. 创建任务 ID
        job_id = uuid.uuid4().hex
        set_job(
            job_id,
            status="queued",
            created_at=datetime.now().isoformat(),
        )

        logger.info(f"标注模式启动 (backend={aligner_backend})，投递后台任务: {job_id}")

        # 3. 启动后台线程执行耗时任务
        #
        # 【修复】此前这里用位置参数调用 run_mfa_only_job，随着函数签名
        # 后续新增字段（qwen3_batch_size），位置参数的写法很容易在插入新
        # 字段时因为顺序错位而导致参数串位（例如 aligner_device 被错误
        # 地填进 qwen3_batch_size 的位置）。改成全部按关键字传递，彻底
        # 消除这一类风险，后续再新增字段也不会影响到这里。
        Thread(
            target=run_mfa_only_job,
            daemon=True,
            kwargs=dict(
                job_id=job_id,
                wav_path=str(wav_path),
                text=text,
                language=language,
                aligner_backend=aligner_backend,
                f0_device=f0_device,
                whisperx_model=whisperx_model,
                nemo_model=nemo_model,
                english_word_align=english_word_align,
                ja_disable_katakana=ja_disable_katakana,
                whisperx_batch_size=whisperx_batch_size,
                qwen3_batch_size=qwen3_batch_size,
                aligner_device=aligner_device,
                align_pitch_shift_semitones=align_pitch_shift_semitones,
            ),
        ).start()

        # 4. 立即返回 job_id 供前端轮询
        return jsonify({
            "success": True,
            "job_id": job_id,
            "status": "queued",
            "aligner_backend": aligner_backend,
        }), 202

    except Exception as e:
        logger.error("标注模式异常: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


def run_project_only_job(
    job_id: str,
    wav_path: str,
    lab_path: str,
    output_format: str,
    project_title: str,
    bpm: float,
    base_pitch: int,
    f0_method: str,
    f0_smooth: bool,
    f0_smooth_window: int,
    use_double_precision: bool,
    f0_floor: float,
    f0_ceil: float,
    refine_pitch: bool,
    export_pitch_line: bool,
    f0_device: str,
    crepe_model: str,
    phoneme_mode: str,
    midi_path: str,           # MIDI 文件路径（空字符串 = 未导入）
    lyrics_text: str = "",
    vsqx_singer: str = "MIKU_V4_Chinese",
    vsqx_singer_id: str = "BNGE7CP7EMTRSNC3",
    vsqx_singer_bs: int = 4,
    word_phoneme_map: bool = False,
    dict_source: str = "default",
    vsqx_pitch_smooth_window: int = 5,
    ja_devoiced_phoneme: bool = False,
    fill_short_rests: bool = False,
    fill_short_rests_max_length: str = "16",
    cancel_check: Optional[Callable[[], bool]] = None,   # ← 协作式取消：透传给
                                                           # process_project_only 的
                                                           # F0/工程文件生成阶段边界。
    phoneme_language: str = "auto",   # 合并辅音语种：auto / ja / zh
):
    try:
        set_job(
            job_id,
            status="running",
            started_at=datetime.now().isoformat(),
            stage="f0",
            stage_status="start",
        )

        result = pipeline.process_project_only(
            wav_path=wav_path,
            lab_path=lab_path,
            output_format=output_format,
            project_title=project_title,
            bpm=bpm,
            base_pitch=base_pitch,
            f0_method=f0_method,
            f0_smooth=f0_smooth,
            f0_smooth_window=f0_smooth_window,
            use_double_precision=use_double_precision,
            f0_floor=f0_floor,
            f0_ceil=f0_ceil,
            refine_pitch=refine_pitch,
            export_pitch_line=export_pitch_line,
            vsqx_pitch_smooth_window=vsqx_pitch_smooth_window,
            f0_device=f0_device,
            crepe_model=crepe_model,
            phoneme_mode=phoneme_mode,
            midi_path=midi_path or None,
            vsqx_singer=vsqx_singer,
            vsqx_singer_id=vsqx_singer_id,
            vsqx_singer_bs=vsqx_singer_bs,
            word_phoneme_map=word_phoneme_map,
            dict_source=dict_source,
            ja_devoiced_phoneme=ja_devoiced_phoneme,
            phoneme_language=phoneme_language,
            fill_short_rests=fill_short_rests,
            fill_short_rests_max_length=fill_short_rests_max_length,
            stage_cb=lambda stage, status: set_job(job_id, stage=stage, stage_status=status),
            cancel_check=cancel_check,
        )

        if result.get("success"):
            # 统一补齐前端常见字段
            result.setdefault("project_path", result.get("project_path") or result.get("output_path"))
            result.setdefault("project_format", result.get("project_format", output_format))
            result.setdefault("requested_format", output_format)
            result.setdefault("project_title", project_title)
            set_job(
                job_id,
                status="done",
                finished_at=datetime.now().isoformat(),
                result=result,
            )
        elif result.get("stage") == "cancelled":
            set_job(
                job_id,
                status="cancelled",
                finished_at=datetime.now().isoformat(),
                error=result.get("error", "用户已取消"),
                result=result,
            )
        else:
            set_job(
                job_id,
                status="failed",
                finished_at=datetime.now().isoformat(),
                error=result.get("error", "工程生成失败"),
                result=result,
            )

    except Exception as e:
        logger.exception("后台工程文件任务异常")
        set_job(
            job_id,
            status="failed",
            finished_at=datetime.now().isoformat(),
            error=str(e),
        )


@app.route("/api/pipeline/project-only", methods=["POST"])
def pipeline_project_only():
    """
    仅执行工程文件生成（异步后台任务版）：
    - 需要 WAV
    - LAB / MIDI 至少提供一个
    - 支持三种上传方式：
      1) wav_file + lab_file
      2) wav_file + midi_file
      3) wav_file + notation_file（自动按扩展名识别 .lab / .mid / .midi）
    """
    try:
        # 读取工程参数
        output_format = request.form.get("format", "sv")
        project_title = request.form.get("title", "Project")
        bpm = float(request.form.get("bpm", 120))
        base_pitch = int(request.form.get("base_pitch", 60))
        f0_method = request.form.get("f0_method", "dio")
        f0_smooth = request.form.get("f0_smooth", "true").lower() == "true"
        f0_smooth_window = int(request.form.get("f0_smooth_window", 5))
        use_double_precision = request.form.get("precision", "single").lower() == "double"
        f0_floor = float(request.form.get("f0_floor", 71.0))
        f0_ceil = float(request.form.get("f0_ceil", 800.0))
        fill_short_rests, fill_short_rests_max_length = _parse_fill_short_rests(request.form)
        f0_device = request.form.get("f0_device", "auto")
        crepe_model = request.form.get("crepe_model", "full")
        refine_pitch = request.form.get("auto_note_pitch", "false").lower() == "true"
        export_pitch_line = request.form.get("export_pitch_line", "false").lower() == "true"
        vsqx_pitch_smooth_window = int(request.form.get("vsqx_pitch_smooth_window", 5))
        phoneme_mode = request.form.get("phoneme_mode", "none")
        lyrics_text = request.form.get("lyrics_text", "").strip()
        # 仅生成工程模式无语种上下文，固定使用日语声库；前端仍可显式覆盖
        vsqx_singer, vsqx_singer_id, vsqx_singer_bs = _select_vsqx_singer("", "project_only")
        vsqx_singer    = request.form.get("vsqx_singer",    vsqx_singer)
        vsqx_singer_id = request.form.get("vsqx_singer_id", vsqx_singer_id)
        vsqx_singer_bs = int(request.form.get("vsqx_singer_bs", vsqx_singer_bs))
        word_phoneme_map = request.form.get("word_phoneme_map", "false").lower() == "true"
        ja_devoiced_phoneme = request.form.get("ja_devoiced_phoneme", "false").lower() == "true"
        phoneme_language = _normalize_phoneme_language(request.form.get("phoneme_language", "auto"))

        dict_source = _normalize_dict_source(request.form.get("dict_source", "default"))

        if phoneme_mode not in ("none", "merge", "hiragana", "katakana"):
            logger.warning(f"未知 phoneme_mode '{phoneme_mode}'，回退到 'none'")
            phoneme_mode = "none"

        # 兼容两种输入方式：
        # 1) 前端上传文件：wav_file（必选）+ lab_file / midi_file / notation_file（二选一）
        # 2) 已有路径：wav_path（必选）+ lab_path / midi_path（二选一）
        wav_path = request.form.get("wav_path")
        lab_path = request.form.get("lab_path") or ""
        midi_path = ""

        wav_file = request.files.get("wav_file")
        lab_file = request.files.get("lab_file")
        midi_file = request.files.get("midi_file")
        notation_file = request.files.get("notation_file")

        if wav_file is not None:
            stem, wav_path_obj, lab_path_obj = build_job_paths(wav_file.filename or "audio.wav")
            wav_file.save(str(wav_path_obj))
            wav_path = str(wav_path_obj)

            def _save_notation_as_path(storage):
                nonlocal lab_path, midi_path
                if storage is None or not storage.filename:
                    return
                filename = storage.filename.lower()
                if filename.endswith(".lab"):
                    storage.save(str(lab_path_obj))
                    lab_path = str(lab_path_obj)
                elif filename.endswith(".mid") or filename.endswith(".midi"):
                    midi_stem = sanitize_stem(storage.filename)
                    midi_stem = fit_stem_to_limit(str(WORK_DIR), f"{midi_stem}_{uuid.uuid4().hex[:6]}")
                    midi_path_obj = WORK_DIR / f"{midi_stem}.mid"
                    storage.save(str(midi_path_obj))
                    midi_path = str(midi_path_obj)
                else:
                    raise ValueError("notation_file 只支持 .lab / .mid / .midi")

            # 优先使用统一入口 notation_file；没有的话再兼容旧字段
            if notation_file is not None and notation_file.filename:
                _save_notation_as_path(notation_file)
            else:
                _save_notation_as_path(lab_file)
                _save_notation_as_path(midi_file)

        if not wav_path:
            return jsonify({"error": "请提供 wav_file 或 wav_path"}), 400

        # ── 格式校验 + 文件存在性校验 ─────────────────────────────────────
        supported_formats = pipeline.get_supported_formats().get("formats", [])
        if output_format not in supported_formats:
            return jsonify({
                "error": f"不支持的格式: {output_format}",
                "supported": supported_formats
            }), 400

        if not os.path.exists(wav_path):
            return jsonify({"error": f"WAV 文件不存在: {wav_path}"}), 400

        lab_exists = bool(lab_path and os.path.exists(lab_path))
        midi_exists = bool(midi_path and os.path.exists(midi_path))

        if not lab_exists and not midi_exists:
            return jsonify({
                "error": "请提供 LAB 文件或 MIDI 文件（至少提供其中一个）",
                "hint": "通过 lab_file / notation_file 上传 LAB，或通过 midi_file / notation_file 上传 MIDI"
            }), 400

        logger.info(
            "工程文件模式启动 (异步): format=%s wav=%s lab=%s midi=%s",
            output_format,
            wav_path,
            lab_path or "(无 LAB)",
            midi_path or "(无 MIDI)",
        )

        job_id = uuid.uuid4().hex
        set_job(
            job_id,
            status="queued",
            created_at=datetime.now().isoformat(),
        )

        Thread(
            target=run_project_only_job,
            daemon=True,
            args=(
                job_id,
                wav_path,
                lab_path or "",
                output_format,
                project_title,
                bpm,
                base_pitch,
                f0_method,
                f0_smooth,
                f0_smooth_window,
                use_double_precision,
                f0_floor,
                f0_ceil,
                refine_pitch,
                export_pitch_line,
                f0_device,
                crepe_model,
                phoneme_mode,
                midi_path,
                lyrics_text,
                vsqx_singer,
                vsqx_singer_id,
                vsqx_singer_bs,
                word_phoneme_map,
                dict_source,
                vsqx_pitch_smooth_window,
                ja_devoiced_phoneme,
                fill_short_rests,
                fill_short_rests_max_length,
                lambda: is_job_cancel_requested(job_id),
                phoneme_language,
            ),
        ).start()

        return jsonify({
            "success": True,
            "job_id": job_id,
            "status": "queued",
        }), 202

    except Exception as e:
        logger.error("工程文件生成异常: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/pipeline/f0-only", methods=["POST"])
def pipeline_f0_only():
    """仅执行 F0 提取"""
    try:
        wav_path = request.form.get("wav_path")
        method = request.form.get("method", "dio")
        f0_device = request.form.get("f0_device", "auto")
        crepe_model = request.form.get("crepe_model", "full")
        f0_floor = float(request.form.get("f0_floor", 71.0))
        f0_ceil = float(request.form.get("f0_ceil", 800.0))

        if not wav_path:
            return jsonify({"error": "缺少 wav_path"}), 400

        if method not in ["dio", "harvest", "crepe", "rmvpe"]:
            return jsonify({
                "error": f"不支持的方法: {method}",
                "supported": ["dio", "harvest", "crepe", "rmvpe"]
            }), 400

        # 验证文件存在
        if not os.path.exists(wav_path):
            return jsonify({"error": f"WAV 文件不存在: {wav_path}"}), 400

        logger.info(f"F0 提取模式启动: {method} 方法")
        result = pipeline.process_f0_only(
            wav_path,
            method=method,
            f0_floor=f0_floor,
            f0_ceil=f0_ceil,
            f0_device=f0_device,
            crepe_model=crepe_model,
        )

        if result.get("success"):
            return jsonify(result), 200

        return jsonify({
            "success": False,
            "error": "F0 提取失败",
            "processing_time": result.get("processing_time", 0)
        }), 500

    except Exception as e:
        logger.error("F0 提取模式异常: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# =====================================================================
# 对话文本框批量处理（功能 3）
# 每个对话框：左侧文本/LAB 导入，右侧音频导入；顶部"高级设置"与单文件
# 处理页面共用同一套后端对齐参数。处理结果合并写入*同一个*多音轨工程
# 文件（每个对话框对应一条独立音轨），而不是分别导出多个独立工程文件。
# =====================================================================

def run_dialogue_batch_job(job_id: str, boxes, input_mode: str = "audio", **kwargs):
    """
    对话文本框批量处理后台任务入口：把整个任务（含 TTS 跟读模式下逐框调用的
    tts_processor.align_segments，以及随后的 pipeline.process_dialogue_batch）
    包进「用完即卸」批量作用域，让对齐模型在整批对齐结束后才卸载一次，
    而不是每个对话框各卸载/重载一次。详见 unload_scope.py。
    """
    from unload_scope import defer_unloads
    with defer_unloads():
        return _run_dialogue_batch_job_impl(job_id, boxes, input_mode=input_mode, **kwargs)


def _run_dialogue_batch_job_impl(job_id: str, boxes, input_mode: str = "audio", **kwargs):
    """
    对话文本框批量处理后台任务。

    input_mode == "tts" 时，boxes 里标记了 "tts" 信息（讲述人/音色/语速/
    音调/音量）但尚未提供 audio_path 的对话框，先在这里逐个处理：如果该
    框的 tts 信息里带有 preview_segments_dir（用户之前手动点过这个框的
    "生成预览"，且提交时参数未变），直接调用 tts_processor.align_segments()
    复用已合成好的分句音频，只做 Qwen3-FA 对齐；否则调用
    tts_processor.synthesize_and_align() 一次性完成合成 + 对齐。处理完成后
    回填 box["audio_path"] / box["lab_path"]，再原样复用现有的
    pipeline.process_dialogue_batch()（对它来说，这些音轨看起来就是
    "已提供 WAV + LAB"，会直接跳过对齐，进入 F0 提取 + 工程文件生成）。
    这样不需要改动 pipeline.py 里的批量处理逻辑本身。
    """
    try:
        set_job(
            job_id,
            status="running",
            started_at=datetime.now().isoformat(),
            progress={"done": 0, "total": len(boxes)},
            stage="tts" if input_mode == "tts" else "align",
            stage_status="start",
            box_index=None,
        )

        pre_failed: list = []

        # TTS跟读句间静音间隔（秒）：仅 input_mode == "tts" 时有意义，且
        # 不是 pipeline.process_dialogue_batch() 认识的参数（那边只接受
        # 框间间隔 box_gap_sec）——必须在这里先从 kwargs 里弹出，避免
        # 随后 pipeline.process_dialogue_batch(**kwargs) 时被当成未知
        # 关键字参数导致 TypeError。input_mode == "audio" 时这个键可能
        # 压根不在 kwargs 里（旧前端/该请求未提交），pop 的默认值兜底。
        tts_sentence_gap_sec = kwargs.pop("tts_sentence_gap_sec", tts_processor.DEFAULT_SENTENCE_GAP_SEC)

        if input_mode == "tts":
            language = kwargs.get("language", "cmn")
            aligner_device = kwargs.get("aligner_device")
            english_word_align = kwargs.get("english_word_align", False)
            ja_disable_katakana = kwargs.get("ja_disable_katakana", False)

            tts_boxes = [b for b in boxes if b.get("tts")]
            total_tts = len(tts_boxes)
            for done_tts, box in enumerate(tts_boxes, start=1):
                if is_job_cancel_requested(job_id):
                    set_job(
                        job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                        error="用户已取消",
                        result={"success": False, "error": "用户已取消", "stage": "cancelled",
                                "cancelled_at_stage": "tts"},
                    )
                    return

                tts_info = box["tts"]
                # 对齐辅助移调（半音）：每个对话框独立生效，未提交时默认 0。
                box_align_pitch_shift_semitones = box.get("align_pitch_shift_semitones", 0.0)
                # 该对话框的"单独设置"：TTS跟读固定使用 Qwen3-ForcedAligner
                # （不支持覆盖 aligner_backend），但语言 / 英语单词级对齐仍
                # 可按框覆盖，与"音频跟读"模式语义一致。
                box_override = box.get("override") or {}
                box_language = box_override.get("language", language)
                box_english_word_align = box_override.get("english_word_align", english_word_align)
                box_ja_disable_katakana = (
                    box_override.get("ja_disable_katakana", ja_disable_katakana)
                    if box_language == "jpn" else False
                )
                # 该对话框自己的"TTS 句间间隔"覆盖值（秒）：未开启覆盖
                # （override 里没有这个键，或值为 None）时回退到整批统一的
                # tts_sentence_gap_sec；开启后只影响这一个对话框内部的
                # 逐句合成，不影响其它框。与上面 box_gap_sec_override（框间
                # 间隔）是两个独立维度，互不影响。
                box_sentence_gap_sec_override = box_override.get("tts_sentence_gap_sec_override")
                box_sentence_gap_sec = (
                    tts_sentence_gap_sec if box_sentence_gap_sec_override is None
                    else max(0.0, min(10.0, float(box_sentence_gap_sec_override)))
                )
                set_job(
                    job_id, status="running",
                    progress={"done": 0, "total": len(boxes)},
                    tts_progress={"done": done_tts - 1, "total": total_tts},
                    stage="tts", stage_status="start", box_index=box.get("index"),
                )
                # 文件名带上引擎标签，与单文件页面（/api/tts/process）保持
                # 一致的命名习惯，方便用户从文件名分辨这份产物是用哪个引擎
                # 合成的（narrator 对应 Windows SAPI5 讲述人引擎）。
                # 旧前端（未提交 voice_source_tag）时 tts_info 里不会有这个
                # 键，按 engine 兜底，不影响旧请求。
                voice_source_tag = tts_info.get("voice_source_tag") or (
                    "qwen3tts" if tts_info.get("engine") == "qwen3_tts"
                    else "narrator" if tts_info.get("engine") == "windows_sapi"
                    else "edgetts"
                )
                stem = f"dlg_tts_{voice_source_tag}_{box.get('index', 0):03d}_{uuid.uuid4().hex[:6]}"

                if tts_info.get("preview_segments_dir") and tts_info.get("preview_sentences") and tts_info.get("preview_wav_path"):
                    # 这一框之前手动点过"生成预览"，分句音频已经在磁盘上——
                    # 只需要对齐，不重新调用 TTS 引擎合成一遍。
                    #
                    # 与单文件页面（/api/tts/process）一致：preview_segments_dir /
                    # preview_wav_path 指向的是这一框预览缓存的原始产物，用户
                    # 可能不改文本/参数、反复点击共享的"开始处理"（因为批量
                    # 页面没有单框对齐接口，每次点击都会带上这一框仍然有效的
                    # tts_preview_id_i 一起提交）。这里同样只复制副本去对齐/
                    # 使用，不触碰缓存原件，原件的生命周期交给 _tts_preview_take
                    # 的过期校验或 LRU 淘汰处理。
                    set_job(job_id, stage="align", stage_status="start", box_index=box.get("index"))
                    preview_segments_dir = tts_info["preview_segments_dir"]
                    job_segments_dir = str(WORK_DIR / f"{stem}_segs")
                    shutil.copytree(preview_segments_dir, job_segments_dir)
                    align_result = tts_processor.align_segments(
                        segments_dir=job_segments_dir,
                        sentences=tts_info["preview_sentences"],
                        language=box_language,
                        aligner_device=aligner_device,
                        english_word_align=box_english_word_align,
                        ja_disable_katakana=box_ja_disable_katakana,
                        sentence_gap_sec=box_sentence_gap_sec,
                        align_pitch_shift_semitones=box_align_pitch_shift_semitones,
                        cancel_check=lambda: is_job_cancel_requested(job_id),
                        work_dir=str(WORK_DIR), stem=stem,
                    )
                    shutil.rmtree(job_segments_dir, ignore_errors=True)
                    set_job(job_id, stage="align", stage_status="done", box_index=box.get("index"))

                    if align_result.get("stage") == "cancelled":
                        set_job(
                            job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                            error=align_result.get("error", "用户已取消"), result=align_result,
                        )
                        return

                    if align_result.get("success"):
                        final_wav_path = str(WORK_DIR / f"{stem}.wav")
                        shutil.copyfile(tts_info["preview_wav_path"], final_wav_path)
                        final_lab_path = str(WORK_DIR / f"{stem}.lab")
                        Path(final_lab_path).write_text(align_result["lab_content"], encoding="utf-8")
                        tts_result = {
                            "success": True,
                            "wav_path": final_wav_path,
                            "lab_path": final_lab_path,
                            "lab_content": align_result["lab_content"],
                            "audio_duration": tts_processor.get_wav_duration_100ns(final_wav_path),
                            "sentence_count": align_result["sentence_count"],
                            "warnings": align_result["warnings"],
                        }
                    else:
                        tts_result = align_result
                else:
                    # 没有先手动预览（或预览已过期）：先合成分句音频，再
                    # 整体交给 Qwen3-FA 对齐，一次做完。stage_cb 在内部从
                    # "合成"切到"对齐"时回调一次，让该框的 job.stage 与
                    # 实际阶段保持同步（而不是整段过程都显示"TTS 合成中"）。
                    def _box_stage_cb(stage: str, _idx=box.get("index")) -> None:
                        set_job(job_id, stage=stage, stage_status="start", box_index=_idx)

                    tts_result = tts_processor.synthesize_and_align(
                        text=tts_info.get("text", ""), language=box_language,
                        voice=tts_info.get("voice", ""),
                        engine=tts_info.get("engine", "") or tts_processor.DEFAULT_ENGINE,
                        work_dir=str(WORK_DIR), stem=stem,
                        rate=tts_info.get("rate", "+0%"),
                        volume=tts_info.get("volume", "+0%"),
                        pitch=tts_info.get("pitch", "+0Hz"),
                        aligner_device=aligner_device,
                        english_word_align=box_english_word_align,
                        ja_disable_katakana=box_ja_disable_katakana,
                        sentence_gap_sec=box_sentence_gap_sec,
                        align_pitch_shift_semitones=box_align_pitch_shift_semitones,
                        qwen3_tts_options=tts_info.get("qwen3_tts_options"),
                        stage_cb=_box_stage_cb,
                        cancel_check=lambda: is_job_cancel_requested(job_id),
                    )
                    set_job(job_id, stage="align", stage_status="done", box_index=box.get("index"))

                    if tts_result.get("stage") == "cancelled":
                        set_job(
                            job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                            error=tts_result.get("error", "用户已取消"), result=tts_result,
                        )
                        return

                if tts_result.get("success"):
                    box["audio_path"] = tts_result["wav_path"]
                    # 若该对话框本身已手动提供了 LAB / MIDI（TTS 模式下较少见，
                    # 但保留兼容：例如想用 TTS 音频套用已有的节奏标注），
                    # 优先保留用户提供的 LAB / MIDI，不用 TTS 自动对齐结果覆盖。
                    if not box.get("lab_path") and not box.get("midi_path"):
                        box["lab_path"] = tts_result["lab_path"]
                else:
                    box["_tts_error"] = tts_result.get("error", "TTS 合成/对齐失败")

            set_job(
                job_id, status="running",
                progress={"done": 0, "total": len(boxes)},
                tts_progress={"done": total_tts, "total": total_tts},
            )

            # TTS 合成/对齐失败的框直接标记为 failed，不再进入
            # process_dialogue_batch（它没有音频可用，会被当成"未提供音频"
            # 静默跳过，丢失具体失败原因，这里提前拦下来显式报错）。同时
            # 通过 append_job_box_update 实时通知前端，不用等整批全部处理
            # 完才在最终结果里看到这个框失败了。
            for box in tts_boxes:
                if not box.get("audio_path"):
                    failed_entry = {
                        "index": box.get("index"),
                        "status": "failed",
                        "error": box.get("_tts_error", "TTS 合成/对齐失败"),
                    }
                    pre_failed.append(failed_entry)
                    append_job_box_update(job_id, failed_entry)
            boxes = [b for b in boxes if not (b.get("tts") and not b.get("audio_path"))]

        def _progress_cb(done, total, box_result):
            # process_dialogue_batch 里 F0 提取阶段复用了同一个 progress_cb，
            # 调用形态有两种，用 box_result 的内容区分：
            #   1) {"stage": "f0", "track_title": ...} —— 整批共享的
            #      "正在提取第几个音轨"进度，没有 index 字段。
            #   2) 某个对话框自己的最终结果字典（含 index，status 已经是
            #      "done"/"failed"/"skipped_*"）—— 无论是对齐/LAB/MIDI
            #      导入阶段就已经确定终态的框，还是音高提取真正做完后才
            #      补发一次"done"的框，都在这里统一走 append_job_box_update，
            #      追加进只增不减的 box_updates 列表，不会被后续更新覆盖掉。
            if isinstance(box_result, dict) and box_result.get("stage") == "f0":
                set_job(
                    job_id,
                    status="running",
                    stage="f0",
                    f0_progress={"done": done, "total": total, "track_title": box_result.get("track_title", "")},
                )
            else:
                set_job(job_id, status="running", progress={"done": done, "total": total})
                append_job_box_update(job_id, box_result)

        def _stage_cb(stage, status, box_index):
            set_job(job_id, status="running", stage=stage, stage_status=status, box_index=box_index)

        set_job(job_id, status="running", stage="align", stage_status="start", box_index=None, box_updates=[])

        result = pipeline.process_dialogue_batch(
            boxes, progress_cb=_progress_cb,
            cancel_check=lambda: is_job_cancel_requested(job_id),
            on_process_start=lambda proc: set_job_process_handle(job_id, proc),
            stage_cb=_stage_cb,
            **kwargs,
        )

        if pre_failed:
            result["boxes"] = pre_failed + result.get("boxes", [])
            result["failed_count"] = result.get("failed_count", 0) + len(pre_failed)

        if result.get("success"):
            set_job(
                job_id,
                status="done",
                stage="done",
                stage_status="done",
                finished_at=datetime.now().isoformat(),
                result=result,
            )
        elif result.get("stage") == "cancelled":
            set_job(
                job_id,
                status="cancelled",
                finished_at=datetime.now().isoformat(),
                error=result.get("error", "用户已取消"),
                result=result,
            )
        else:
            set_job(
                job_id,
                status="failed",
                finished_at=datetime.now().isoformat(),
                error=result.get("error"),
                result=result,
            )

    except Exception as e:
        logger.exception("对话文本框批量处理后台任务异常")
        set_job(
            job_id,
            status="failed",
            finished_at=datetime.now().isoformat(),
            error=str(e),
        )


@app.route("/api/dialogue/process", methods=["POST"])
def dialogue_process():
    """
    对话文本框批量处理（异步后台任务版，与其他 pipeline 路由共用
    /api/pipeline/job/<job_id> 轮询进度）。

    请求为 multipart/form-data：
      - input_mode      : "audio"（默认，沿用原有"音频跟读"流程）或
                          "tts"（"TTS跟读"：不提供 audio_{i}，改为提供
                          tts_text_{i} / tts_voice_{i} / tts_rate_{i} /
                          tts_pitch_{i} / tts_volume_{i}，由后端调用
                          EdgeTTS 合成 + Qwen3-FA 对齐生成音频与 LAB）
      - box_count       : 对话框总数
      - text_{i}        : 第 i 个对话框的台词文本（可选；tts 模式下缺省时回退使用 tts_text_{i}）
      - audio_{i}       : 第 i 个对话框的音频文件（input_mode=audio 时必需之一；
                          缺失则该对话框跳过；每框限 1 个音频）
      - tts_text_{i}    : 第 i 个对话框的台词文本（input_mode=tts 时必填）
      - tts_engine_{i}  : 第 i 个对话框使用的 TTS 引擎（"edge_tts" / "windows_sapi" /
                          "qwen3_tts"，默认 edge_tts）
      - tts_narrator_id_{i} : 第 i 个对话框是否选择了"讲述人"预设（非空
                          字符串即视为选中）；仅用于决定该框最终产物文件名
                          的引擎/来源标签（tts_narrator/tts_edgetts/
                          tts_qwen3tts），不影响实际合成参数（合成参数
                          仍由 tts_engine_{i}/tts_voice_{i} 等字段决定，
                          讲述人预设的字段由前端展开后一并提交）
      - tts_voice_{i}   : 第 i 个对话框使用的音色 id（Custom Voice / EdgeTTS /
                          讲述人时必填；engine="qwen3_tts" 且模式为
                          voice_design/voice_clone 时不需要）
      - tts_rate_{i} / tts_pitch_{i} / tts_volume_{i} : 语速/音调/音量（可选，默认 +0%/+0Hz/+0%，
                          engine="qwen3_tts" 时不使用，会被忽略）
      - qwen3_tts_options_{i} : 第 i 个对话框的 Qwen3-TTS 专用参数，仅
                          tts_engine_{i}="qwen3_tts" 时读取，JSON 字符串，
                          字段见 tts_processor._qwen3_tts_synth_to_file()
                          顶部说明（mode/instruct/ref_text/x_vector_only/
                          size/device 等）；voice_clone 模式的参考音频
                          通过下面的 ref_audio_{i} 文件字段单独上传，不放
                          进这个 JSON 里（避免 base64 把 form 字段撑得
                          过大），与 /api/tts/process 的单文件版本一致。
      - ref_audio_{i}   : 可选文件字段，第 i 个对话框 tts_engine_{i}=
                          "qwen3_tts" 且 qwen3_tts_options_{i}.mode=
                          "voice_clone" 时必填（若该框的预设已指定
                          ref_audio_path 则可不传文件，直接在
                          qwen3_tts_options_{i} 里带路径）。
      - tts_preview_id_{i} : 该框手动点击"生成预览"（/api/tts/synthesize_preview）
                          后返回的缓存凭证（可选）。若提交的合成参数
                          （text/engine/voice/rate/pitch/volume/language）
                          与预览时完全一致，后台任务会直接复用预览阶段
                          已合成好的分句音频去对齐，不重新合成；参数
                          对不上或缺省时，退回"先合成再对齐"的完整流程。
      - lab_{i}         : 第 i 个对话框的 LAB 标注文件（可选；提供时跳过对齐，
                          直接使用该 LAB 生成对应音轨——最高优先级）
      - mid_{i}         : 第 i 个对话框的 MIDI 文件（可选；无 lab_{i} 时提供则跳过对齐，
                          从 MIDI 音符自动生成段落 + 读取 BPM/音高；.mid/.midi）
      - notation_{i}    : 统一入口，等价于 lab_{i} / mid_{i} 之一（按扩展名自动识别，
                          与 /api/pipeline/project-only 的 notation_file 语义一致）；
                          若同时提供 lab_{i}/mid_{i}，以它们为准。
      - processing_mode : "full"（默认，完整处理：无 LAB/MIDI 的框走对齐）或
                          "project-only"（仅生成工程：跳过对齐，无 LAB/MIDI 的框直接跳过）。
                          input_mode="tts" 时强制视为 "full"（TTS 音频当场合成，
                          不存在"仅生成工程"这种依赖已有音频的场景）。
      - phoneme_mode    : "none"（默认）/"merge"/"hiragana"/"katakana"，仅对来自
                          LAB 的段落、且输出格式非 USTX 时生效
      - format          : "sv" / "vsqx" / "ustx"（USTX 原生支持多音轨）
      - 其余参数与 /api/pipeline/full 基本一致（language / title / bpm / f0_* /
        aligner_backend / word_phoneme_map / dict_source 等），对全部对话框统一生效。
        input_mode="tts" 时对齐固定使用 Qwen3-ForcedAligner，aligner_backend
        字段会被忽略。
      - override_enabled_{i}  : 第 i 个对话框是否开启"单独设置"（"true"/"false"，
                          默认 "false"）。开启时，下列 override_* 字段会覆盖该框
                          自己的对齐后端/语言/词典/音素转换/F0 等设置，其余对话框
                          不受影响，仍使用上面整批统一的全局参数。不支持覆盖 bpm
                          （BPM 决定整批对话框合并后的时间轴换算，必须全局统一）。
      - override_aligner_backend_{i} / override_language_{i} /
        override_english_word_align_{i} / override_word_phoneme_map_{i} /
        override_phoneme_mode_{i} / override_dict_source_{i} /
        override_whisperx_model_{i} / override_whisperx_batch_size_{i} /
        override_qwen3_batch_size_{i} / override_nemo_model_{i} /
        override_base_pitch_{i} / override_auto_note_pitch_{i} /
        override_export_pitch_line_{i} / override_f0_method_{i} /
        override_f0_device_{i} / override_crepe_model_{i} / override_precision_{i} /
        override_f0_smooth_{i} / override_f0_smooth_window_{i} /
        override_vsqx_pitch_smooth_window_{i} / override_f0_floor_{i} /
        override_f0_ceil_{i} : 仅在 override_enabled_{i}="true" 时读取，字段语义
                          与同名的整批全局参数一致。override_whisperx_model_{i} 等
                          四项仅在该框 override_aligner_backend_{i} 对应需要它们
                          的后端时才有意义（WhisperX 用 model/batch_size，
                          Qwen3-ASR/Qwen3-FA/NeMo-FA 用 qwen3_batch_size，
                          NeMo-FA 额外用 nemo_model），但无论如何都按同一套
                          "缺省时回退整批统一值"规则解析，不要求前端按后端
                          精确挑选提交哪些字段。
    """
    try:
        box_count = int(request.form.get("box_count", 0))
        if box_count <= 0:
            return jsonify({"error": "box_count 必须大于 0"}), 400
        if box_count > 1000:
            return jsonify({"error": "对话框数量过多（上限 1000）"}), 400

        input_mode = request.form.get("input_mode", "audio")
        if input_mode not in ("audio", "tts"):
            input_mode = "audio"

        language = request.form.get("language", "cmn")
        output_format = request.form.get("format", "sv")
        if output_format not in ("sv", "vsqx", "ustx", "utau"):
            return jsonify({
                "error": f"对话文本框批量处理暂不支持输出格式: {output_format}（仅支持 sv / vsqx / ustx，多音轨概念不适用于 MIDI 标准文件）"
            }), 400
        if output_format == "utau":
            output_format = "ustx"

        processing_mode = request.form.get("processing_mode", "full")
        if processing_mode not in ("full", "project-only"):
            processing_mode = "full"
        if input_mode == "tts":
            # TTS跟读的音频是当场合成的，不存在"仅生成工程（复用已有音频）"
            # 这个概念，统一按完整处理走（对齐 + F0 + 工程文件）。
            processing_mode = "full"

        phoneme_mode = request.form.get("phoneme_mode", "none")
        if phoneme_mode not in ("none", "merge", "hiragana", "katakana"):
            logger.warning(f"未知 phoneme_mode '{phoneme_mode}'，回退到 'none'")
            phoneme_mode = "none"
        ja_devoiced_phoneme = request.form.get("ja_devoiced_phoneme", "false").lower() == "true"
        phoneme_language = _normalize_phoneme_language(request.form.get("phoneme_language", "auto"))

        project_title = request.form.get("title", "Dialogue Project")

        bpm = float(request.form.get("bpm", 120))
        base_pitch = int(request.form.get("base_pitch", 60))
        f0_method = request.form.get("f0_method", "dio")
        f0_smooth = request.form.get("f0_smooth", "true").lower() == "true"
        f0_device = request.form.get("f0_device", "auto")
        crepe_model = request.form.get("crepe_model", "full")
        f0_smooth_window = int(request.form.get("f0_smooth_window", 5))
        use_double_precision = request.form.get("precision", "single").lower() == "double"
        f0_floor = float(request.form.get("f0_floor", 71.0))
        f0_ceil = float(request.form.get("f0_ceil", 800.0))
        fill_short_rests, fill_short_rests_max_length = _parse_fill_short_rests(request.form)
        refine_pitch = request.form.get("auto_note_pitch", "false").lower() == "true"
        export_pitch_line = request.form.get("export_pitch_line", "true").lower() == "true"
        vsqx_pitch_smooth_window = int(request.form.get("vsqx_pitch_smooth_window", 5))

        # 相邻两个对话框在合并时间轴上的静音间隔（秒），整批统一生效
        # （与 BPM 一样不支持按框覆盖）。默认 0.35 秒，与 TTS 跟读的句间
        # 静音默认值（tts_processor.DEFAULT_SENTENCE_GAP_SEC）一致。
        # 兼容旧前端（未提交该字段）：缺省时按 0.35 处理，不影响未升级
        # 客户端的既有行为预期（此前虽然实际是 0 间隔，但用户此前也从未
        # 显式依赖"背靠背无缝衔接"这一细节，0.35 是与 TTS 跟读一致的
        # 更合理默认值）。
        try:
            box_gap_sec = float(request.form.get("box_gap_sec", 0.35))
        except (TypeError, ValueError):
            box_gap_sec = 0.35
        box_gap_sec = max(0.0, min(box_gap_sec, 10.0))

        # TTS跟读（input_mode="tts"）逐句合成的句间静音间隔（秒），整批
        # 统一生效。与上面的 box_gap_sec 是两个独立的概念：box_gap_sec
        # 控制"对话框与对话框之间"的间隔，这里控制"同一个对话框内部，
        # 句子与句子之间"的间隔（透传给 tts_processor.synthesize_and_align /
        # align_segments 的 sentence_gap_sec 参数）。仅 input_mode="tts"
        # 时有意义，"音频跟读"模式下该字段会被忽略。默认 0.35 秒，与
        # tts_processor.DEFAULT_SENTENCE_GAP_SEC 保持一致。
        try:
            tts_sentence_gap_sec = float(request.form.get("tts_sentence_gap_sec", 0.35))
        except (TypeError, ValueError):
            tts_sentence_gap_sec = 0.35
        tts_sentence_gap_sec = max(0.0, min(tts_sentence_gap_sec, 10.0))

        aligner_backend = request.form.get("aligner_backend", "mfa")
        if aligner_backend not in ("mfa", "whisperx", "qwen3_asr", "qwen3_aligner", "nemo_aligner"):
            aligner_backend = "mfa"

        # 对齐工具（WhisperX/Qwen3/NeMo）运行设备，与 f0_device（F0 提取设备）解耦。
        # 未提交该字段时传 None，让 pipeline._run_alignment 按约定回退到 f0_device。
        aligner_device = request.form.get("aligner_device", "").strip() or None

        whisperx_model = request.form.get("whisperx_model", "large-v3")
        if whisperx_model not in ("large-v3", "large-v3-turbo", "large-v2", "medium", "small", "base", "tiny"):
            whisperx_model = "large-v3"

        try:
            whisperx_batch_size = int(request.form.get("whisperx_batch_size", 16))
        except (TypeError, ValueError):
            whisperx_batch_size = 16
        whisperx_batch_size = max(1, min(whisperx_batch_size, 64))

        # Qwen3-ASR / Qwen3-ForcedAligner / NeMo Forced Aligner 共用批大小
        # （语义说明见 pipeline.py _run_alignment() 顶部注释）。
        try:
            qwen3_batch_size = int(request.form.get("qwen3_batch_size", 8))
        except (TypeError, ValueError):
            qwen3_batch_size = 8
        qwen3_batch_size = max(1, min(qwen3_batch_size, 64))

        nemo_model = request.form.get("nemo_model", "").strip()
        english_word_align = request.form.get("english_word_align", "false").lower() == "true"
        # "关闭英语转片假名"：仅日语（jpn）有意义。
        ja_disable_katakana = (
            language == "jpn"
            and request.form.get("ja_disable_katakana", "false").lower() == "true"
        )
        word_phoneme_map   = request.form.get("word_phoneme_map",   "false").lower() == "true"

        # 对齐辅助移调（半音）：现为每个对话框独立生效，见下方
        # "逐个对话框保存音频 / LAB / MIDI 文件" 循环里的 align_pitch_shift_{i}
        # 解析（音频跟读走 pipeline._run_alignment，TTS跟读走
        # tts_processor.align_segments / synthesize_and_align，均已支持
        # 按每个对话框传入各自的移调值；仅影响送入对齐后端的临时音频
        # 副本，不影响最终 WAV / F0 / 工程文件音高）。

        # USTX 没有 phonemes 字段，词典/单词映射对其无意义；即便前端已隐藏
        # 相关控件，这里仍显式兜底关闭，防止残留表单值被误提交生效。
        if output_format == "ustx":
            word_phoneme_map = False

        # 【解耦】前端不再要求用户手动开启"英语单词级对齐"开关才能使用
        # "单词映射音素"/词典来源功能——只要用户开启了 word_phoneme_map，
        # 就在后端自动补上 english_word_align=True（日语场景下，只有在
        # 用户已关闭"英语转片假名"时才会补）；用户仍可手动开启
        # english_word_align 以获得其独立效果（英语单词直接输出而不拆分
        # 为 ARPABET），两者互不冲突，取或即可。
        if word_phoneme_map and (language != "jpn" or ja_disable_katakana):
            english_word_align = True

        dict_source = _normalize_dict_source(request.form.get("dict_source", "default"))

        vsqx_singer    = request.form.get("vsqx_singer",    "MIKU_V4_Chinese")
        vsqx_singer_id = request.form.get("vsqx_singer_id", "BNGE7CP7EMTRSNC3")
        vsqx_singer_bs = int(request.form.get("vsqx_singer_bs", 4))
        if output_format == "vsqx":
            # 【修复】此前不论 processing_mode 一律按 "full" 模式选声库，
            # 导致"仅生成工程"(project-only) 模式下也被按语种选中文声库，
            # 而不是与单文件仅生成工程页面一致的日语声库。现在按
            # processing_mode 区分：project-only → 固定日语声库（忽略语种，
            # 与 _select_vsqx_singer("", "project_only") 语义一致）；
            # full → 按语种选择（en/ja/ko 各自声库，cmn/yue 等回退中文）。
            singer_mode = "project_only" if processing_mode == "project-only" else "full"
            vsqx_singer, vsqx_singer_id, vsqx_singer_bs = _select_vsqx_singer(language, singer_mode)

        # ── 逐个对话框保存音频 / LAB / MIDI 文件到工作目录 ─────────────────
        boxes = []
        for i in range(box_count):
            text = request.form.get(f"text_{i}", "").strip()
            audio_file = request.files.get(f"audio_{i}")
            lab_file = request.files.get(f"lab_{i}")
            mid_file = request.files.get(f"mid_{i}")
            notation_file = request.files.get(f"notation_{i}")
            # 对齐辅助移调（半音）：每个对话框独立提交，未提交时（如旧版
            # 前端缓存）默认为 0，与该功能上线前行为一致。
            box_align_pitch_shift_semitones = _parse_align_pitch_shift(
                request.form.get(f"align_pitch_shift_{i}", 0)
            )

            # 该对话框的"单独设置"覆盖值（对齐后端/语言/英语单词级对齐/
            # 词典/音素转换/高级设置，不含 BPM）；未开启时为 None。提前到
            # 这里解析（而不是等到循环末尾）是因为下面 TTS 预览复用校验
            # 需要该框的有效语言（box_override 里的 language，未开启覆盖
            # 时才回退到整批统一的 language）来判断能否复用已生成的预览。
            box_override = _parse_box_override(request.form, i)
            box_effective_language = (box_override or {}).get("language", language)

            audio_path = None
            lab_path = None
            midi_path = None
            tts_info = None

            if input_mode == "tts":
                tts_text = request.form.get(f"tts_text_{i}", "").strip() or text
                tts_voice = request.form.get(f"tts_voice_{i}", "").strip()
                tts_engine_i = request.form.get(f"tts_engine_{i}", "").strip() or tts_processor.DEFAULT_ENGINE

                # Qwen3-TTS 专用参数：与 /api/tts/process 同款解析逻辑。
                # Voice Design / Voice Clone 两种模式不使用"预设音色"，
                # 不要求 tts_voice；其余情况（Custom Voice / EdgeTTS /
                # 讲述人）仍然必须有音色才视为这个框"已配置"。
                box_qwen3_tts_options = None
                box_qwen3_voice_required = True
                box_qwen3_mode = ""
                if tts_engine_i == "qwen3_tts":
                    raw_opts = request.form.get(f"qwen3_tts_options_{i}", "").strip()
                    try:
                        box_qwen3_tts_options = json.loads(raw_opts) if raw_opts else {}
                    except Exception:
                        return jsonify({"error": f"第 {i} 个对话框的 qwen3_tts_options 不是合法的 JSON"}), 400
                    box_qwen3_mode = (box_qwen3_tts_options.get("mode") or "custom_voice").strip()
                    box_qwen3_voice_required = box_qwen3_mode not in ("voice_design", "voice_clone")

                    # Voice Clone 模式：参考音频可以随表单上传（ref_audio_{i}
                    # 文件字段），落盘到 WORK_DIR 下的临时子目录，路径写回
                    # options 供 tts_processor 使用；如果前端已经给了
                    # ref_audio_path（复用"语音预设管理"里保存好的预设，
                    # 参考音频早已落盘），则跳过，不要求重新上传文件。
                    if box_qwen3_mode == "voice_clone" and not box_qwen3_tts_options.get("ref_audio_path"):
                        box_ref_audio_file = request.files.get(f"ref_audio_{i}")
                        if box_ref_audio_file and box_ref_audio_file.filename:
                            ref_dir = WORK_DIR / "_tts_ref_audio"
                            ref_dir.mkdir(parents=True, exist_ok=True)
                            ref_ext = Path(box_ref_audio_file.filename).suffix or ".wav"
                            ref_path = ref_dir / f"ref_{uuid.uuid4().hex[:10]}{ref_ext}"
                            box_ref_audio_file.save(str(ref_path))
                            box_qwen3_tts_options["ref_audio_path"] = str(ref_path)
                        elif not box_qwen3_tts_options.get("ref_audio_base64"):
                            return jsonify({"error": f"第 {i} 个对话框（Voice Clone 模式）需要提供参考音频"}), 400

                if tts_text and (tts_voice or (tts_engine_i == "qwen3_tts" and not box_qwen3_voice_required)):
                    tts_rate_i = request.form.get(f"tts_rate_{i}", "+0%")
                    tts_pitch_i = request.form.get(f"tts_pitch_{i}", "+0Hz")
                    tts_volume_i = request.form.get(f"tts_volume_{i}", "+0%")
                    tts_info = {
                        "text": tts_text,
                        "voice": tts_voice,
                        "engine": tts_engine_i,
                        "rate": tts_rate_i,
                        "pitch": tts_pitch_i,
                        "volume": tts_volume_i,
                        "qwen3_tts_options": box_qwen3_tts_options,
                        # 【文件名后缀标签】与 /api/tts/process（单文件页面）同款
                        # 逻辑：纯粹按这一框的引擎三选一区分，与是否套用了语音
                        # 预设无关（详见 /api/tts/process 里的【历史教训】注释）。
                        "voice_source_tag": (
                            "qwen3tts" if tts_engine_i == "qwen3_tts"
                            else "narrator" if tts_engine_i == "windows_sapi"
                            else "edgetts"
                        ),
                    }
                    text = tts_text

                    # 若前端带上了这一框的 tts_preview_id_{i}（用户点过这个
                    # 框的"生成预览"），且这次提交的合成参数与预览时完全
                    # 一致，直接复用预览阶段已经生成好的分句音频，后台
                    # 任务对这一框只需要做对齐；否则（没点过预览 / 点完
                    # 预览后又改了文本或参数）退回"先合成再对齐"的完整
                    # 流程——与 /api/tts/process 的单文件复用逻辑一致。
                    # 注意：这里用 box_effective_language（该框自己的有效
                    # 语言）而不是整批统一的 language 做匹配——若该框单独
                    # 设置了不同的语言，用全局 language 比对会永远不匹配，
                    # 导致预览被误判为"参数已变化"而白白重新合成一遍。
                    # qwen3_tts_options 同单文件版本一样序列化成 JSON
                    # 字符串参与比对，确保 Instruct / 参考音频等任一改动
                    # 都会让旧预览失效。
                    box_preview_id = request.form.get(f"tts_preview_id_{i}", "").strip()
                    # 仅在逐框弹窗明确确认后，允许沿用旧音频及其合成参数。
                    box_force_reuse = request.form.get(
                        f"force_preview_reuse_{i}", ""
                    ).lower() in ("1", "true", "yes")
                    box_preview_entry = _tts_preview_take(
                        box_preview_id,
                        {
                            "text": tts_text, "engine": tts_engine_i, "voice": tts_voice,
                            "rate": tts_rate_i, "volume": tts_volume_i, "pitch": tts_pitch_i,
                            "language": box_effective_language,
                            "qwen3_tts_options_json": json.dumps(box_qwen3_tts_options or {}, sort_keys=True),
                            "sentence_gap_sec": tts_sentence_gap_sec,
                        },
                        ignore_keys={
                            "text", "engine", "voice", "rate", "volume", "pitch",
                            "language", "qwen3_tts_options_json", "sentence_gap_sec",
                        } if box_force_reuse else None,
                    ) if box_preview_id else None
                    if box_preview_id and (
                        not box_preview_entry
                        or not box_preview_entry.get("sentences")
                        or not Path(box_preview_entry.get("segments_dir") or "").is_dir()
                        or not Path(box_preview_entry.get("wav_path") or "").is_file()
                    ):
                        return jsonify({
                            "success": False, "code": "TTS_PREVIEW_NOT_REUSABLE",
                            "error": f"第 {i + 1} 个对话框的预览已失效或参数不一致，已停止整批提交，未重新合成。请重新生成该框预览。",
                        }), 409
                    if box_preview_entry:
                        tts_info["preview_segments_dir"] = box_preview_entry["segments_dir"]
                        tts_info["preview_sentences"] = box_preview_entry["sentences"]
                        tts_info["preview_wav_path"] = box_preview_entry["wav_path"]
                        # 复用意味着保留旧声音/旧文本/旧停顿，而不是拿新参数
                        # 解释旧音频。语言和间隔同时用于后续对齐及工程生成。
                        text = tts_info["text"] = box_preview_entry["text"]
                        for key in ("engine", "voice", "rate", "pitch", "volume"):
                            tts_info[key] = box_preview_entry[key]
                        tts_info["voice_source_tag"] = (
                            "qwen3tts" if tts_info["engine"] == "qwen3_tts"
                            else "narrator" if tts_info["engine"] == "windows_sapi"
                            else "edgetts"
                        )
                        box_override = dict(box_override or {})
                        box_override["language"] = box_preview_entry["language"]
                        box_override["tts_sentence_gap_sec_override"] = box_preview_entry["sentence_gap_sec"]
                # TTS 模式下极少见但仍保留兼容：若该框另外手动提供了 LAB/MIDI，
                # 走下面同一套 _save_lab / _save_midi 保存逻辑，随后在
                # run_dialogue_batch_job 里会优先沿用用户提供的 LAB/MIDI，
                # 不用 TTS 自动对齐结果覆盖。
            elif audio_file is not None and audio_file.filename:
                _stem, wav_path_obj, _lab_path_obj = build_job_paths(
                    audio_file.filename or f"dialogue_{i}.wav"
                )
                audio_file.save(str(wav_path_obj))
                audio_path = str(wav_path_obj)

            def _save_lab(storage):
                nonlocal lab_path
                lab_stem = sanitize_stem(storage.filename)
                lab_stem = fit_stem_to_limit(str(WORK_DIR), f"{lab_stem}_{uuid.uuid4().hex[:6]}")
                lab_path_obj = WORK_DIR / f"{lab_stem}.lab"
                storage.save(str(lab_path_obj))
                lab_path = str(lab_path_obj)

            def _save_midi(storage):
                nonlocal midi_path
                midi_stem = sanitize_stem(storage.filename)
                midi_stem = fit_stem_to_limit(str(WORK_DIR), f"{midi_stem}_{uuid.uuid4().hex[:6]}")
                midi_path_obj = WORK_DIR / f"{midi_stem}.mid"
                storage.save(str(midi_path_obj))
                midi_path = str(midi_path_obj)

            # 统一入口 notation_{i}：按扩展名自动识别为 LAB 或 MIDI
            if notation_file is not None and notation_file.filename:
                fname = notation_file.filename.lower()
                if fname.endswith(".lab") or fname.endswith(".txt"):
                    _save_lab(notation_file)
                elif fname.endswith(".mid") or fname.endswith(".midi"):
                    _save_midi(notation_file)

            # 显式字段 lab_{i} / mid_{i}：优先于 notation_{i} 的识别结果
            if lab_file is not None and lab_file.filename:
                _save_lab(lab_file)
            if mid_file is not None and mid_file.filename:
                _save_midi(mid_file)

            # 该对话框的"单独设置"覆盖值已在本次循环开头解析好（box_override /
            # box_effective_language），此处直接复用，避免重复解析同一批表单字段。

            boxes.append({
                "index": i,
                "text": text,
                "audio_path": audio_path,
                "lab_path": lab_path,
                "midi_path": midi_path,
                "tts": tts_info,
                "align_pitch_shift_semitones": box_align_pitch_shift_semitones,
                "override": box_override,
            })

        if input_mode == "tts":
            if not any(b["tts"] for b in boxes):
                return jsonify({"error": "请至少为一个对话框输入台词文本并选择音色后再开始处理"}), 400
        elif not any(b["audio_path"] for b in boxes):
            return jsonify({"error": "请至少为一个对话框提供音频文件后再开始处理"}), 400

        if processing_mode == "project-only" and not any(
            b["audio_path"] and (b["lab_path"] or b["midi_path"]) for b in boxes
        ):
            return jsonify({
                "error": "「仅生成工程」模式下，请至少为一个对话框同时提供音频与 LAB / MIDI 文件"
            }), 400

        job_id = uuid.uuid4().hex
        set_job(
            job_id,
            status="queued",
            created_at=datetime.now().isoformat(),
        )

        logger.info(
            f"对话文本框批量处理启动 (input_mode={input_mode}, mode={processing_mode}, "
            f"backend={aligner_backend}, format={output_format}, boxes={box_count})，"
            f"投递后台任务: {job_id}"
        )

        Thread(
            target=run_dialogue_batch_job,
            daemon=True,
            kwargs=dict(
                job_id=job_id,
                boxes=boxes,
                input_mode=input_mode,
                language=language,
                output_format=output_format,
                project_title=project_title,
                bpm=bpm,
                base_pitch=base_pitch,
                f0_method=f0_method,
                f0_smooth=f0_smooth,
                f0_smooth_window=f0_smooth_window,
                use_double_precision=use_double_precision,
                f0_floor=f0_floor,
                f0_ceil=f0_ceil,
                refine_pitch=refine_pitch,
                export_pitch_line=export_pitch_line,
                vsqx_pitch_smooth_window=vsqx_pitch_smooth_window,
                f0_device=f0_device,
                crepe_model=crepe_model,
                aligner_backend=aligner_backend,
                aligner_device=aligner_device,
                whisperx_model=whisperx_model,
                whisperx_batch_size=whisperx_batch_size,
                qwen3_batch_size=qwen3_batch_size,
                nemo_model=(nemo_model or None),
                processing_mode=processing_mode,
                phoneme_mode=phoneme_mode,
                phoneme_language=phoneme_language,
                ja_devoiced_phoneme=ja_devoiced_phoneme,
                english_word_align=english_word_align,
                ja_disable_katakana=ja_disable_katakana,
                vsqx_singer=vsqx_singer,
                vsqx_singer_id=vsqx_singer_id,
                vsqx_singer_bs=vsqx_singer_bs,
                word_phoneme_map=word_phoneme_map,
                dict_source=dict_source,
                fill_short_rests=fill_short_rests,
                fill_short_rests_max_length=fill_short_rests_max_length,
                box_gap_sec=box_gap_sec,
                tts_sentence_gap_sec=tts_sentence_gap_sec,
            ),
        ).start()

        return jsonify({
            "success": True,
            "job_id": job_id,
            "status": "queued",
            "box_count": box_count,
        }), 202

    except Exception as e:
        logger.exception("对话文本框批量处理启动失败")
        return jsonify({"error": str(e)}), 500


# =====================================================================
# TTS跟读（讲述人 + EdgeTTS）
#   与其它对齐后端不同：TTS跟读不需要用户上传音频——文本本身就是"标注
#   来源"，音频由 EdgeTTS 合成。整体思路：
#     文本 → 按句切分 → EdgeTTS 逐句合成 → Qwen3-FA 逐句对齐 → 按偏移
#     拼接成完整 WAV + LAB（见 tts_processor.synthesize_and_align）→
#     （完整处理模式下）直接复用现成的 pipeline.process_project_only()
#     做 F0 提取 + 工程文件生成，不需要在 pipeline.py 里另写一套流程。
# =====================================================================

@app.route("/api/tts/engines", methods=["GET"])
def tts_engines():
    """
    获取全部已注册 TTS 引擎（讲述人 / EdgeTTS / 后续可扩展）及其可用性，
    供前端渲染"选择 TTS"下拉框。
    """
    try:
        return jsonify({"success": True, "engines": tts_processor.list_engines()}), 200
    except Exception as e:
        logger.error(f"获取 TTS 引擎列表失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/tts/status", methods=["GET"])
def tts_status():
    """检查指定 TTS 引擎是否已安装可用。?engine= 不传时默认检查 EdgeTTS
    （向后兼容旧前端）。"""
    engine = request.args.get("engine", "").strip() or tts_processor.DEFAULT_ENGINE
    ok, msg = tts_processor.check_available(engine)
    return jsonify({"success": True, "available": ok, "message": msg}), 200


@app.route("/api/tts/voices", methods=["GET"])
def tts_voices():
    """
    获取指定 TTS 引擎的音色列表。?engine= 指定引擎（默认 EdgeTTS，向后兼容
    旧前端）；?language= 传内部语言短代码（cmn/eng/jpn/kor/yue 等）时按语
    种大类过滤，不传则返回全部音色。
    """
    try:
        engine = request.args.get("engine", "").strip() or tts_processor.DEFAULT_ENGINE
        language = request.args.get("language", "").strip() or None
        voices = tts_processor.list_voices(engine, language)
        return jsonify({"success": True, "voices": voices}), 200
    except ImportError as e:
        return jsonify({"success": False, "error": f"引擎依赖未安装: {e}"}), 500
    except Exception as e:
        logger.error(f"获取 TTS 音色列表失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/tts/narrators", methods=["GET"])
def tts_narrators_list():
    """获取全部"讲述人"档案（名字 + 音色 + 语速/音调/音量）"""
    try:
        return jsonify({"success": True, "narrators": tts_processor.list_narrators()}), 200
    except Exception as e:
        logger.error(f"获取讲述人列表失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/tts/narrators", methods=["POST"])
def tts_narrators_upsert():
    """新建 / 更新一个讲述人档案（语音预设）。
    body: {id?, name, engine?, voice, rate, pitch, volume, language,
           qwen3_tts_mode?, qwen3_tts_instruct?, qwen3_tts_emotion?,
           qwen3_tts_seed?, qwen3_tts_ref_text?,
           qwen3_tts_x_vector_only?, qwen3_tts_size?,
           qwen3_tts_ref_audio_base64?, qwen3_tts_ref_audio_ext?}

    qwen3_tts_ref_audio_base64：仅 Voice Clone 模式（engine="qwen3_tts" 且
    qwen3_tts_mode="voice_clone"）保存参考音频时使用，落盘持久化到
    tts_processor.NARRATOR_REF_AUDIO_DIR；编辑已有预设且不重新上传时可
    省略该字段，沿用旧文件。
    """
    try:
        payload = request.get_json(force=True, silent=True) or {}
        record = tts_processor.upsert_narrator(
            payload,
            ref_audio_base64=payload.get("qwen3_tts_ref_audio_base64") or None,
            ref_audio_ext=payload.get("qwen3_tts_ref_audio_ext") or ".wav",
        )
        return jsonify({"success": True, "narrator": record}), 200
    except Exception as e:
        logger.error(f"保存讲述人失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/tts/narrators/<narrator_id>", methods=["DELETE"])
def tts_narrators_delete(narrator_id: str):
    """删除一个讲述人档案"""
    try:
        ok = tts_processor.delete_narrator(narrator_id)
        if not ok:
            return jsonify({"success": False, "error": "讲述人不存在"}), 404
        return jsonify({"success": True}), 200
    except Exception as e:
        logger.error(f"删除讲述人失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/tts/narrators/<narrator_id>/ref_audio", methods=["GET"])
def tts_narrators_ref_audio_serve(narrator_id: str):
    """
    提供"语音预设管理"里 Voice Clone 预设已保存参考音频的播放/下载访问。

    编辑一个已保存的 Voice Clone 预设时，前端拿到的只是预设记录本身
    （包含 qwen3_tts_ref_audio_path 这个服务端文件路径字符串），浏览器
    本地并不持有对应的 File 对象——AudioRecordPreview.vue 播放/下载
    功能靠 currentFile（本地 File）或 sourceUrl（服务端可访问 URL）二选
    一驱动，这里补上后者，让"编辑预设时预览/下载已保存的参考音频"这个
    场景有 URL 可用，对应 /api/subtitle/media/<id>/<filename> 那个字幕
    媒体播放路由的同款模式，只是这里按 narrator_id 定位、不需要额外的
    filename 路径参数（讲述人档案里参考音频文件名固定是
    "{narrator_id}{原始扩展名}"，upsert_narrator() 落盘时就是这么命名的，
    一个讲述人最多只有一份参考音频，不存在“同一个 narrator_id 下选哪个
    文件”的歧义，因此不需要在 URL 里再暴露一层文件名）。
    """
    try:
        narrators = tts_processor.list_narrators()
        record = next((n for n in narrators if n.get("id") == narrator_id), None)
        if not record:
            return jsonify({"error": "讲述人不存在"}), 404

        ref_audio_path = record.get("qwen3_tts_ref_audio_path") or ""
        if not ref_audio_path:
            return jsonify({"error": "该讲述人没有保存参考音频"}), 404

        file_path = Path(ref_audio_path).resolve()
        ref_dir = tts_processor.NARRATOR_REF_AUDIO_DIR.resolve()
        # 路径安全校验：解析后的真实路径必须落在参考音频目录内，防止
        # narrator 记录被篡改（或历史脏数据）导致越权访问目录外文件，
        # 与 subtitle_media_serve() 的校验方式一致。
        if not str(file_path).startswith(str(ref_dir)) or not file_path.is_file():
            return jsonify({"error": "参考音频文件不存在"}), 404

        return send_from_directory(str(file_path.parent), file_path.name)
    except Exception as e:
        logger.error(f"讲述人参考音频访问失败: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/tts/preview", methods=["POST"])
def tts_preview():
    """
    试听预览：只合成一小段音频（不切句、不对齐），直接返回音频字节流，
    前端用 <audio> 播放即可，不落盘到工作目录。
    body: {text, engine?, voice, rate?, pitch?, volume?, qwen3_tts_options?, language?}

    qwen3_tts_options：仅 engine="qwen3_tts" 时使用，见
    tts_processor._qwen3_tts_synth_to_file() 顶部说明，前端"语音预设管理"
    弹窗按当前选中的 Voice Design / Voice Clone / Custom Voice 模式组装。

    language：可选，调用方有明确语种上下文时（如对话框批量处理里某一框
    自己的\"有效语言\"）传入，用于 engine="qwen3_tts" 时的繁体转简体预处理
    （仅普通话生效）；没有语种概念的场景（如语音预设试听）不传即可，行为
    与之前完全一致。
    """
    try:
        payload = request.get_json(force=True, silent=True) or {}
        engine = payload.get("engine", "").strip() or tts_processor.DEFAULT_ENGINE
        audio_bytes = tts_processor.synthesize_preview(
            engine=engine,
            text=payload.get("text", ""),
            voice=payload.get("voice", ""),
            rate=payload.get("rate", "+0%"),
            volume=payload.get("volume", "+0%"),
            pitch=payload.get("pitch", "+0Hz"),
            qwen3_tts_options=payload.get("qwen3_tts_options") or None,
            language=payload.get("language") or None,
        )
        mimetype = "audio/wav" if engine in ("windows_sapi", "qwen3_tts") else "audio/mpeg"
        return Response(audio_bytes, mimetype=mimetype)
    except (ValueError, RuntimeError) as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logger.error(f"TTS 预览失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


def run_tts_preview_job(
    job_id: str,
    text: str,
    language: str,
    voice: str,
    engine: str,
    rate: str,
    volume: str,
    pitch: str,
    qwen3_tts_options: Optional[Dict],
    sentence_gap_sec: float = tts_processor.DEFAULT_SENTENCE_GAP_SEC,
):
    """
    手动分段预览的后台任务体：与 run_tts_pipeline_job 共用同一套
    JOBS/set_job 轮询基础设施（/api/pipeline/job/<job_id>），只是这里只做
    "逐句 TTS 合成 + 拼接"，不做 Qwen3-FA 对齐。

    合成较慢的引擎（尤其 Qwen3-TTS 本地模型、长文本多句）此前是在请求
    线程里同步跑完才返回响应，连接慢或合成耗时较长时前端会一直卡在
    "正在生成分段预览…" 且没有任何进度或超时反馈；改成后台线程 + 轮询后，
    前端可以持续拿到 done 句数 / 总句数，且不再受单次 HTTP 请求超时限制。

    sentence_gap_sec：句间静音间隔（秒），默认 0.35（与
    tts_processor.DEFAULT_SENTENCE_GAP_SEC 一致）。这个值会直接烧录进
    预览拼接出的 WAV 里（synthesize_segments_only 内部按这个间隔在分句
    音频之间插入静音），因此也一并存入下面的预览缓存条目参与复用校验——
    用户在"开始处理"前又调整了这个滑块时，缓存会被判定为过期，退回
    重新合成，不会出现"听到的预览间隔"和"最终产物间隔"对不上的情况。
    """
    try:
        set_job(job_id, status="running", started_at=datetime.now().isoformat(),
                progress={"done": 0, "total": 0})

        def _progress_cb(done, total):
            set_job(job_id, status="running", progress={"done": done, "total": total})

        preview_dir = WORK_DIR / "_tts_preview"
        preview_dir.mkdir(parents=True, exist_ok=True)
        stem = f"preview_{uuid.uuid4().hex[:10]}"

        result = tts_processor.synthesize_segments_only(
            text=text, language=language, voice=voice, engine=engine,
            work_dir=str(preview_dir), stem=stem,
            rate=rate, volume=volume, pitch=pitch,
            sentence_gap_sec=sentence_gap_sec,
            qwen3_tts_options=qwen3_tts_options,
            progress_cb=_progress_cb,
        )

        if not result.get("success"):
            set_job(
                job_id, status="failed", finished_at=datetime.now().isoformat(),
                error=result.get("error", "预览生成失败"),
            )
            return

        wav_path = Path(result["wav_path"])
        try:
            audio_b64 = base64.b64encode(wav_path.read_bytes()).decode("ascii")
        except Exception:
            shutil.rmtree(result["segments_dir"], ignore_errors=True)
            wav_path.unlink(missing_ok=True)
            raise

        # 预览生成完成即写出 .ttslt（与合并 WAV 同目录、同 stem）。
        # 不依赖设置页「输出序列时间表调试文件」开关——用户点「生成预览」
        # 就是为了试听并核对分句时间轴，此时直接落盘最符合预期；对齐阶段
        # 的 .ttslt 仍受该开关控制（见 tts_processor.align_segments）。
        ttslt_path = result.get("ttslt_path")
        if not ttslt_path and result.get("sentence_timeline"):
            try:
                ttslt_path = str(tts_processor._write_tts_timeline(
                    work_dir=str(wav_path.parent),
                    stem=stem,
                    sentence_timeline=result["sentence_timeline"],
                    total_duration_sec=float(result.get("total_duration_sec") or 0.0),
                ))
            except Exception as _tl_err:
                logger.warning(f"[TTS预览] 写出 .ttslt 失败（不影响试听）: {_tl_err}")
                ttslt_path = None
        if ttslt_path:
            logger.info(f"[TTS预览] 序列时间表已写出: {ttslt_path}")

        preview_id = _tts_preview_store({
            "segments_dir": result["segments_dir"],
            "sentences": result["sentences"],
            "wav_path": str(wav_path),
            "created_at": datetime.now().isoformat(),
            # 复用校验用：/api/tts/process 提交的这几项必须与预览时完全
            # 一致，否则视为预览已过期。qwen3_tts_options 序列化成
            # JSON 字符串参与比对（dict 直接比较也可以，这里保持与其它
            # 标量字段一致的简单写法）。
            "text": text, "engine": engine, "voice": voice,
            "rate": rate, "volume": volume, "pitch": pitch, "language": language,
            "qwen3_tts_options_json": json.dumps(qwen3_tts_options or {}, sort_keys=True),
            "sentence_gap_sec": sentence_gap_sec,
            "ttslt_path": ttslt_path,
        })

        set_job(job_id, status="done", finished_at=datetime.now().isoformat(), result={
            "success": True,
            "preview_id": preview_id,
            "audio_base64": audio_b64,
            "sentence_count": result.get("sentence_count", 0),
            "audio_duration": result.get("audio_duration", 0),
            "warnings": result.get("warnings", []),
            "ttslt_path": ttslt_path,
        })

    except Exception as e:
        logger.exception("TTS 分段预览后台任务异常")
        set_job(job_id, status="failed", finished_at=datetime.now().isoformat(), error=str(e))


@app.route("/api/tts/synthesize_preview", methods=["POST"])
def tts_synthesize_preview():
    """
    手动分段预览：由前端"生成预览"按钮触发（不再随输入自动防抖触发）。
    输入文本切分（优先按换行分段，单行过长时再按长度区间在句号/逗号处二次
    切割，规则见 tts_processor.split_sentences()）→ 每句用所选 TTS 引擎
    合成 → 按偏移拼接成完整音频返回给前端做即时试听。这一步只做 TTS 合成，
    不调用 Qwen3-FA 对齐——对齐推迟到用户点击"开始处理"时才做（见
    /api/tts/process），避免"只是想听听音色/语速"也要跑一次对齐。

    不再有句子数量上限：预览会合成完整输入文本（不再只取前 N 句）。

    异步后台任务版：与 /api/tts/process 共用 /api/pipeline/job/<job_id>
    轮询进度（合成耗时长/引擎较慢时不再卡在一次同步请求里得不到任何
    反馈）。本接口立即返回 job_id，前端轮询到 status="done" 后从
    job.result 里取 audio_base64 / preview_id 等字段。

    合成产物（分句音频 + 拼接后的完整音频）会保留在磁盘上并按 preview_id
    缓存，如果用户紧接着点击"开始处理"且没有改动文本/引擎/音色/语速/
    音调/音量/语种，/api/tts/process 会直接复用这份音频去对齐，不会重新
    合成一遍；如果参数对不上（或用户压根没点过预览），则退回"先合成再
    对齐"的完整流程。

    body(JSON): {text, language?, engine?, voice, rate?, pitch?, volume?, qwen3_tts_options?}
    """
    try:
        payload = request.get_json(force=True, silent=True) or {}
        text = (payload.get("text") or "").strip()
        if not text:
            return jsonify({"success": False, "error": "文本为空"}), 400

        voice = (payload.get("voice") or "").strip()
        engine = payload.get("engine", "").strip() or tts_processor.DEFAULT_ENGINE
        qwen3_tts_options = payload.get("qwen3_tts_options") or None
        qwen3_mode = (qwen3_tts_options or {}).get("mode") or "custom_voice"
        # Voice Design / Voice Clone 两种模式不使用"预设音色"，不要求 voice；
        # 其余情况（Custom Voice / EdgeTTS / 讲述人）仍然必须选择音色。
        voice_required = not (engine == "qwen3_tts" and qwen3_mode in ("voice_design", "voice_clone"))
        if voice_required and not voice:
            return jsonify({"success": False, "error": "未选择音色"}), 400

        language = payload.get("language", "cmn")
        rate = payload.get("rate", "+0%")
        volume = payload.get("volume", "+0%")
        pitch = payload.get("pitch", "+0Hz")
        sentence_gap_sec = _parse_sentence_gap_sec(payload.get("sentence_gap_sec", tts_processor.DEFAULT_SENTENCE_GAP_SEC))

        job_id = uuid.uuid4().hex
        set_job(job_id, status="queued", created_at=datetime.now().isoformat())

        logger.info(f"TTS 分段预览启动 (engine={engine})，投递后台任务: {job_id}")

        Thread(
            target=run_tts_preview_job,
            daemon=True,
            kwargs=dict(
                job_id=job_id, text=text, language=language, voice=voice,
                engine=engine, rate=rate, volume=volume, pitch=pitch,
                qwen3_tts_options=qwen3_tts_options,
                sentence_gap_sec=sentence_gap_sec,
            ),
        ).start()

        return jsonify({"success": True, "job_id": job_id, "status": "queued"}), 202

    except Exception as e:
        logger.error(f"TTS 分段预览启动失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


def run_tts_pipeline_job(
    job_id: str,
    text: str,
    language: str,
    voice: str,
    rate: str,
    volume: str,
    pitch: str,
    processing_mode: str,          # "mfa-only"（仅标注）或 "full"（完整处理）
    engine: str,                   # 使用哪个 TTS 引擎（讲述人 / EdgeTTS / ...）
    output_format: str,
    project_title: str,
    bpm: float,
    base_pitch: int,
    f0_method: str,
    f0_smooth: bool,
    f0_smooth_window: int,
    use_double_precision: bool,
    f0_floor: float,
    f0_ceil: float,
    refine_pitch: bool,
    export_pitch_line: bool,
    vsqx_pitch_smooth_window: int,
    f0_device: str,
    crepe_model: str,
    aligner_device: str,
    english_word_align: bool,
    ja_disable_katakana: bool = False,
    vsqx_singer: str = "MIKU_V4_Chinese",
    vsqx_singer_id: str = "BNGE7CP7EMTRSNC3",
    vsqx_singer_bs: int = 4,
    word_phoneme_map: bool = False,
    dict_source: str = "default",
    align_pitch_shift_semitones: float = 0.0,
    fill_short_rests: bool = False,
    fill_short_rests_max_length: str = "16",
    preview_segments_dir: Optional[str] = None,
    preview_sentences: Optional[list] = None,
    preview_wav_path: Optional[str] = None,
    qwen3_tts_options: Optional[Dict] = None,
    voice_source_tag: str = "",
    sentence_gap_sec: float = tts_processor.DEFAULT_SENTENCE_GAP_SEC,   # ← 句间静音间隔（秒）。
                                                           # 复用预览（preview_segments_dir 分支）时，
                                                           # 这个值必须与生成该预览时使用的值一致——
                                                           # 间隔已经烧录进 preview_wav_path 指向的
                                                           # WAV 里，路由层负责在参数不一致时使
                                                           # preview_id 失效，这里只管照单全收。
    cancel_check: Optional[Callable[[], bool]] = None,   # ← 协作式取消：透传给 TTS 合成/对齐的
                                                           # 逐句循环，以及 F0/工程文件生成阶段
                                                           # 边界；由 app.py 传入
                                                           # is_job_cancel_requested(job_id)。
):
    try:
        set_job(job_id, status="running", started_at=datetime.now().isoformat(),
                progress={"done": 0, "total": 0}, stage="tts", stage_status="start")

        def _progress_cb(done, total):
            set_job(job_id, status="running", progress={"done": done, "total": total})

        # 文件名带上引擎标签，方便用户从文件名直接分辨这份产物是用哪个
        # 引擎合成的（如 tts_narrator_f328117cd8.wav / tts_edgetts_xxxx.wav /
        # tts_qwen3tts_xxxx.wav，narrator 对应 Windows SAPI5 讲述人引擎）。
        # voice_source_tag 由路由层按 engine 三选一推导好传入；旧调用方
        # （未传该参数）按 engine 兜底，不会两者都没有导致标签缺失。
        tag = voice_source_tag or (
            "qwen3tts" if engine == "qwen3_tts" else "narrator" if engine == "windows_sapi" else "edgetts"
        )
        stem = f"tts_{tag}_{uuid.uuid4().hex[:10]}"

        if preview_segments_dir and preview_sentences and preview_wav_path:
            # 用户已经先手动点过"生成预览"，分句音频已经在磁盘上——这里只
            # 需要对齐，不重新调用 TTS 引擎合成一遍（对应"将现有的分割
            # 音频交给 QWEN3-FA 对齐"这条路径）。
            #
            # 注意：preview_segments_dir / preview_wav_path 指向的是预览
            # 缓存里的原始产物，可能会被用户反复点击"开始处理"复用多次
            # （只要没有点"重新生成预览"或改动文本/参数）。因此这里一律
            # 先复制一份到本次任务专属的临时路径，对齐/最终产物都只操作
            # 这份副本，不触碰缓存原件——原件的生命周期完全交给
            # _tts_preview_take 的 LRU 淘汰或被新预览覆盖时处理。
            # 这条路径没有"合成"阶段（分句音频已就绪），直接进入对齐阶段。
            set_job(job_id, status="running", stage="align", stage_status="start",
                    progress={"done": 0, "total": len(preview_sentences)})
            job_segments_dir = str(WORK_DIR / f"{stem}_segs")
            shutil.copytree(preview_segments_dir, job_segments_dir)
            align_result = tts_processor.align_segments(
                segments_dir=job_segments_dir, sentences=preview_sentences,
                language=language, aligner_device=aligner_device,
                english_word_align=english_word_align,
                ja_disable_katakana=ja_disable_katakana,
                sentence_gap_sec=sentence_gap_sec,
                align_pitch_shift_semitones=align_pitch_shift_semitones,
                progress_cb=_progress_cb,
                cancel_check=cancel_check,
                work_dir=str(WORK_DIR), stem=stem,
            )
            shutil.rmtree(job_segments_dir, ignore_errors=True)
            set_job(job_id, stage="align", stage_status="done")

            if align_result.get("stage") == "cancelled":
                set_job(
                    job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                    error=align_result.get("error", "用户已取消"), result=align_result,
                )
                return

            if not align_result.get("success"):
                set_job(
                    job_id, status="failed", finished_at=datetime.now().isoformat(),
                    error=align_result.get("error", "Qwen3-FA 对齐失败"), result=align_result,
                )
                return

            final_wav_path = str(WORK_DIR / f"{stem}.wav")
            shutil.copyfile(preview_wav_path, final_wav_path)
            final_lab_path = str(WORK_DIR / f"{stem}.lab")
            Path(final_lab_path).write_text(align_result["lab_content"], encoding="utf-8")

            tts_result = {
                "success": True,
                "wav_path": final_wav_path,
                "lab_path": final_lab_path,
                "lab_content": align_result["lab_content"],
                "audio_duration": tts_processor.get_wav_duration_100ns(final_wav_path),
                "sentence_count": align_result["sentence_count"],
                "warnings": align_result["warnings"],
            }
        else:
            # 没有先手动预览（或预览已过期）：先合成分句音频，再整体交给
            # Qwen3-FA 对齐，一次做完。synthesize_and_align 内部会在切换
            # 到对齐阶段前调用 _stage_switch_cb("align")，这里据此更新
            # job.stage，让轮询方能区分当前 progress 是"合成中"还是
            # "对齐中"（两阶段都用同一个 _progress_cb 报 done/total）。
            def _stage_switch_cb(stage: str) -> None:
                set_job(job_id, status="running", stage=stage, stage_status="start",
                        progress={"done": 0, "total": 0})

            tts_result = tts_processor.synthesize_and_align(
                text=text, language=language, voice=voice, engine=engine,
                work_dir=str(WORK_DIR), stem=stem,
                rate=rate, volume=volume, pitch=pitch,
                aligner_device=aligner_device, english_word_align=english_word_align,
                ja_disable_katakana=ja_disable_katakana,
                sentence_gap_sec=sentence_gap_sec,
                align_pitch_shift_semitones=align_pitch_shift_semitones,
                progress_cb=_progress_cb,
                qwen3_tts_options=qwen3_tts_options,
                stage_cb=_stage_switch_cb,
                cancel_check=cancel_check,
            )
            set_job(job_id, stage="align", stage_status="done")

        if tts_result.get("stage") == "cancelled":
            set_job(
                job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                error=tts_result.get("error", "用户已取消"), result=tts_result,
            )
            return

        if not tts_result.get("success"):
            set_job(
                job_id, status="failed", finished_at=datetime.now().isoformat(),
                error=tts_result.get("error", "TTS 合成/对齐失败"), result=tts_result,
            )
            return

        if processing_mode == "mfa-only":
            result = {**tts_result, "processing_time": 0, "aligner_backend": "qwen3_aligner"}
            set_job(job_id, status="done", finished_at=datetime.now().isoformat(), result=result)
            return

        if cancel_check and cancel_check():
            cancelled_result = {
                "success": False, "error": "用户已取消",
                "stage": "cancelled", "cancelled_at_stage": "f0_extraction",
            }
            set_job(
                job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                error="用户已取消", result=cancelled_result,
            )
            return

        project_result = pipeline.process_project_only(
            wav_path=tts_result["wav_path"],
            lab_path=tts_result["lab_path"],
            output_format=output_format,
            project_title=project_title,
            bpm=bpm, base_pitch=base_pitch,
            f0_method=f0_method, f0_smooth=f0_smooth,
            f0_smooth_window=f0_smooth_window,
            use_double_precision=use_double_precision,
            f0_floor=f0_floor, f0_ceil=f0_ceil,
            refine_pitch=refine_pitch, export_pitch_line=export_pitch_line,
            vsqx_pitch_smooth_window=vsqx_pitch_smooth_window,
            f0_device=f0_device, crepe_model=crepe_model,
            vsqx_singer=vsqx_singer, vsqx_singer_id=vsqx_singer_id,
            vsqx_singer_bs=vsqx_singer_bs,
            word_phoneme_map=word_phoneme_map,
            language=language, original_text=text, dict_source=dict_source,
            fill_short_rests=fill_short_rests,
            fill_short_rests_max_length=fill_short_rests_max_length,
            stage_cb=lambda stage, status: set_job(job_id, stage=stage, stage_status=status),
            cancel_check=cancel_check,
        )

        merged_result = {
            **project_result,
            "lab_content": tts_result["lab_content"],
            "wav_path": tts_result["wav_path"],
            "sentence_count": tts_result.get("sentence_count"),
            "warnings": tts_result.get("warnings"),
            "aligner_backend": "qwen3_aligner",
        }

        if project_result.get("success"):
            set_job(job_id, status="done", finished_at=datetime.now().isoformat(), result=merged_result)
        elif project_result.get("stage") == "cancelled":
            set_job(
                job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                error=project_result.get("error", "用户已取消"), result=merged_result,
            )
        else:
            set_job(
                job_id, status="failed", finished_at=datetime.now().isoformat(),
                error=project_result.get("error"), result=merged_result,
            )

    except Exception as e:
        logger.exception("TTS 后台任务异常")
        set_job(job_id, status="failed", finished_at=datetime.now().isoformat(), error=str(e))


@app.route("/api/tts/process", methods=["POST"])
def tts_process():
    """
    TTS跟读（讲述人 + EdgeTTS）单文件处理入口（异步后台任务版，与其它
    pipeline 路由共用 /api/pipeline/job/<job_id> 轮询进度）。

    请求为 application/x-www-form-urlencoded 或 multipart/form-data：
      - text              : 全文本（必填，将优先按换行自动分段，单行过长时再按句号/逗号二次切割）
      - voice             : EdgeTTS 音色 ShortName（必填，如 zh-CN-XiaoxiaoNeural）
      - rate / pitch / volume : 语速 / 音调 / 音量，格式分别为 "+N%"/"+NHz"/"+N%"
      - language          : 语种短代码，默认 cmn
      - processing_mode   : "mfa-only"（仅标注，输出 WAV+LAB）或
                            "full"（默认，完整处理：标注 + F0 + 工程文件）
      - 其余参数（format / title / bpm / f0_* / word_phoneme_map / dict_source 等）
        与 /api/pipeline/full 含义一致
      - qwen3_tts_options : engine="qwen3_tts" 时必填，JSON 字符串，
                            字段见 tts_processor._qwen3_tts_synth_to_file()
                            顶部说明（mode/instruct/ref_text/x_vector_only/
                            size/device 等）；voice_clone 模式的参考音频
                            通过下面的 ref_audio 文件字段单独上传，不放进
                            这个 JSON 里（避免 base64 把 form 字段撑得过大）。
      - ref_audio         : 可选文件字段，engine="qwen3_tts" 且
                            qwen3_tts_options.mode="voice_clone" 时必填
                            （若该预设/表单已经指定了 ref_audio_path 则可
                            不传文件，直接在 qwen3_tts_options 里带路径）。
    """
    try:
        payload = request.form

        text = payload.get("text", "").strip()
        if not text:
            return jsonify({"error": "缺少 text"}), 400

        voice = payload.get("voice", "").strip()
        engine = payload.get("engine", "").strip() or tts_processor.DEFAULT_ENGINE

        # Qwen3-TTS 专用参数需要提前解析出来（本来在下面 engine == "qwen3_tts"
        # 分支里解析）：下面处理 Voice Clone 模式的参考音频落盘逻辑要用到
        # 其中的 mode 字段，提前到这里解析一次，避免下面重复 json.loads。
        qwen3_mode = ""
        if engine == "qwen3_tts":
            raw_opts = payload.get("qwen3_tts_options", "").strip()
            try:
                qwen3_tts_options = json.loads(raw_opts) if raw_opts else {}
            except Exception:
                return jsonify({"error": "qwen3_tts_options 不是合法的 JSON"}), 400
            qwen3_mode = (qwen3_tts_options.get("mode") or "custom_voice").strip()

        # 【文件名后缀标签】标记这次合成用的是哪个 TTS 引擎，纯粹按 engine
        # 三选一区分：qwen3_tts → qwen3tts，windows_sapi（前端"选择 TTS"
        # 下拉框显示为 "Narrator (Windows)"，即 Windows 系统自带的 SAPI5
        # 讲述人）→ narrator，其余（目前只有 edge_tts）→ edgetts。
        #
        # 【历史教训】这里最早写成了"看 narrator_id 是否非空"来判断——那是
        # 把"套用了语音预设"误当成了"用的是 Windows 讲述人引擎"，这是两件
        # 完全不相关的事：语音预设（narrator_id 对应的 /api/tts/narrators
        # 档案）可以绑定 windows_sapi/edge_tts/qwen3_tts 里的任意一个引擎，
        # 套不套预设跟引擎本身是正交的两个维度。正确做法自始至终都应该是
        # 纯粹按 engine 三选一映射，不看 narrator_id。
        if engine == "qwen3_tts":
            voice_source_tag = "qwen3tts"
        elif engine == "windows_sapi":
            voice_source_tag = "narrator"
        else:
            voice_source_tag = "edgetts"
        if engine == "qwen3_tts":
            # qwen3_tts_options / qwen3_mode 已经提前解析过了（见上面），
            # 这里不用重复 json.loads，直接接着处理 Voice Clone 的参考
            # 音频落盘逻辑。

            # Voice Clone 模式：参考音频可以随表单上传（ref_audio 文件字段），
            # 落盘到 WORK_DIR 下的临时子目录，路径写回 options 供
            # tts_processor 使用；如果前端已经给了 ref_audio_path（例如
            # 复用"语音预设管理"里保存好的预设，参考音频早已落盘），则跳过。
            if qwen3_mode == "voice_clone" and not qwen3_tts_options.get("ref_audio_path"):
                ref_audio_file = request.files.get("ref_audio")
                if ref_audio_file and ref_audio_file.filename:
                    ref_dir = WORK_DIR / "_tts_ref_audio"
                    ref_dir.mkdir(parents=True, exist_ok=True)
                    ref_ext = Path(ref_audio_file.filename).suffix or ".wav"
                    ref_path = ref_dir / f"ref_{uuid.uuid4().hex[:10]}{ref_ext}"
                    ref_audio_file.save(str(ref_path))
                    qwen3_tts_options["ref_audio_path"] = str(ref_path)
                elif not qwen3_tts_options.get("ref_audio_base64"):
                    return jsonify({"error": "Voice Clone 模式需要提供参考音频"}), 400
        else:
            # 【修复 UnboundLocalError】qwen3_tts_options 原本只在
            # engine == "qwen3_tts" 分支内被赋值；Python 函数作用域分析
            # 一旦发现某变量在函数体内任何地方有赋值语句，就会把它当成
            # 局部变量处理——哪怕运行时走的是没有赋值的分支。engine 不是
            # "qwen3_tts"（如 edge_tts）时这个 if 分支整体不会执行，
            # 变量从未被真正赋值，而下面第 3417 行、以及本函数末尾投递
            # 后台任务时的 qwen3_tts_options=qwen3_tts_options 都会无条件
            # 引用它，导致 UnboundLocalError: local variable
            # 'qwen3_tts_options' referenced before assignment。
            # 这里补上 else 分支显式赋 None，其余引用处本来就已经用
            # (qwen3_tts_options or {}) 之类的写法兼容 None 值，不需要
            # 再改动别处。
            qwen3_tts_options = None

        if not voice and not (engine == "qwen3_tts" and (qwen3_tts_options or {}).get("mode") in ("voice_design", "voice_clone")):
            return jsonify({"error": "缺少 voice（音色）"}), 400

        language = payload.get("language", "cmn")
        rate = payload.get("rate", "+0%")
        volume = payload.get("volume", "+0%")
        pitch = payload.get("pitch", "+0Hz")
        # 句间静音间隔（秒）：默认 0.35（tts_processor.DEFAULT_SENTENCE_GAP_SEC）。
        sentence_gap_sec = _parse_sentence_gap_sec(payload.get("sentence_gap_sec", tts_processor.DEFAULT_SENTENCE_GAP_SEC))

        processing_mode = payload.get("processing_mode", "full")
        if processing_mode not in ("mfa-only", "full"):
            processing_mode = "full"

        output_format = payload.get("format", "sv")
        project_title = payload.get("title", "Project")

        bpm = float(payload.get("bpm", 120))
        base_pitch = int(payload.get("base_pitch", 60))
        f0_method = payload.get("f0_method", "dio")
        f0_smooth = payload.get("f0_smooth", "true").lower() == "true"
        f0_device = payload.get("f0_device", "auto")
        crepe_model = payload.get("crepe_model", "full")
        f0_smooth_window = int(payload.get("f0_smooth_window", 5))
        use_double_precision = payload.get("precision", "single").lower() == "double"
        f0_floor = float(payload.get("f0_floor", 71.0))
        f0_ceil = float(payload.get("f0_ceil", 800.0))
        fill_short_rests, fill_short_rests_max_length = _parse_fill_short_rests(payload)
        refine_pitch = payload.get("auto_note_pitch", "false").lower() == "true"
        export_pitch_line = payload.get("export_pitch_line", "true").lower() == "true"
        vsqx_pitch_smooth_window = int(payload.get("vsqx_pitch_smooth_window", 5))

        # TTS跟读固定使用 Qwen3-ForcedAligner，"对齐工具运行设备"控件在前端
        # 依然有效（仅生效对象从"用户选择的后端"变为固定的 qwen3_aligner）。
        aligner_device = payload.get("aligner_device", "").strip() or "auto"

        english_word_align = payload.get("english_word_align", "false").lower() == "true"
        # "关闭英语转片假名"：仅日语（jpn）有意义。
        ja_disable_katakana = (
            language == "jpn"
            and payload.get("ja_disable_katakana", "false").lower() == "true"
        )
        word_phoneme_map = payload.get("word_phoneme_map", "false").lower() == "true"
        if word_phoneme_map and (language != "jpn" or ja_disable_katakana):
            english_word_align = True

        # 对齐辅助移调（半音）：TTS跟读固定使用 Qwen3-FA，高音色（尤其是
        # 叠加了正向"音调"滑块的女声/童声音色）逐句短音频偶发触发块级
        # 时间戳错序，可通过该参数在对齐前临时降调规避，不影响最终产物。
        align_pitch_shift_semitones = _parse_align_pitch_shift(
            payload.get("align_pitch_shift_semitones", 0)
        )

        dict_source = _normalize_dict_source(payload.get("dict_source", "default"))

        vsqx_singer = payload.get("vsqx_singer", "MIKU_V4_Chinese")
        vsqx_singer_id = payload.get("vsqx_singer_id", "BNGE7CP7EMTRSNC3")
        vsqx_singer_bs = int(payload.get("vsqx_singer_bs", 4))
        if output_format == "vsqx":
            vsqx_singer, vsqx_singer_id, vsqx_singer_bs = _select_vsqx_singer(language, "full")

        # 如果前端带上了 preview_id（用户点过"生成预览"），且这次提交的
        # 合成参数与预览时完全一致，直接复用预览阶段已经生成好的分句
        # 音频，后台任务只需要做对齐；否则（没点过预览 / 点完预览后又
        # 改了文本或参数）退回"先合成再对齐"的完整流程。
        # force_preview_reuse：前端在"文本已变化"弹窗里用户明确选了
        # "仍复用预览"时为 true，此时跳过 text 字段比对（其它合成参数
        # 仍必须一致）。对齐阶段会用本次提交的新 text 去强制对齐旧音频。
        preview_id = payload.get("preview_id", "").strip()
        force_preview_reuse = str(payload.get("force_preview_reuse", "")).lower() in ("1", "true", "yes")
        if preview_id:
            logger.info(
                f"[预览复用] 收到 preview_id={preview_id}，force_preview_reuse={force_preview_reuse}"
            )
        # 换行差异由规范化处理；真实文本变化必须由用户明确确认。
        preview_entry = _tts_preview_take(
            preview_id,
            {
                "text": text, "engine": engine, "voice": voice,
                "rate": rate, "volume": volume, "pitch": pitch, "language": language,
                "qwen3_tts_options_json": json.dumps(qwen3_tts_options or {}, sort_keys=True),
                "sentence_gap_sec": sentence_gap_sec,
            },
            ignore_keys={"text"} if force_preview_reuse else None,
        ) if preview_id else None
        # 带 preview_id 表示请求复用，不是授权再次调用昂贵的 TTS。
        # 缓存丢失/参数不符/文件缺失时停止，让用户决定是否重新生成。
        if preview_id and (
            not preview_entry
            or not preview_entry.get("sentences")
            or not Path(preview_entry.get("segments_dir") or "").is_dir()
            or not Path(preview_entry.get("wav_path") or "").is_file()
        ):
            return jsonify({
                "success": False,
                "code": "TTS_PREVIEW_NOT_REUSABLE",
                "error": "预览已失效、文件缺失或与当前参数不一致，已停止处理，未重新合成。请恢复预览时的参数，或手动点击“重新生成预览”。",
            }), 409

        job_id = uuid.uuid4().hex
        set_job(job_id, status="queued", created_at=datetime.now().isoformat())

        logger.info(
            f"TTS跟读处理启动 (engine={engine}, mode={processing_mode}, voice={voice}, format={output_format}, "
            f"复用预览={'是' if preview_entry else '否'})，投递后台任务: {job_id}"
        )

        Thread(
            target=run_tts_pipeline_job,
            daemon=True,
            kwargs=dict(
                job_id=job_id, text=text, language=language, voice=voice, engine=engine,
                voice_source_tag=voice_source_tag,
                rate=rate, volume=volume, pitch=pitch,
                processing_mode=processing_mode,
                output_format=output_format, project_title=project_title,
                bpm=bpm, base_pitch=base_pitch,
                f0_method=f0_method, f0_smooth=f0_smooth,
                f0_smooth_window=f0_smooth_window,
                use_double_precision=use_double_precision,
                f0_floor=f0_floor, f0_ceil=f0_ceil,
                refine_pitch=refine_pitch, export_pitch_line=export_pitch_line,
                vsqx_pitch_smooth_window=vsqx_pitch_smooth_window,
                f0_device=f0_device, crepe_model=crepe_model,
                aligner_device=aligner_device,
                english_word_align=english_word_align,
                ja_disable_katakana=ja_disable_katakana,
                vsqx_singer=vsqx_singer, vsqx_singer_id=vsqx_singer_id,
                vsqx_singer_bs=vsqx_singer_bs,
                word_phoneme_map=word_phoneme_map, dict_source=dict_source,
                align_pitch_shift_semitones=align_pitch_shift_semitones,
                fill_short_rests=fill_short_rests,
                fill_short_rests_max_length=fill_short_rests_max_length,
                preview_segments_dir=(preview_entry or {}).get("segments_dir"),
                preview_sentences=(preview_entry or {}).get("sentences"),
                preview_wav_path=(preview_entry or {}).get("wav_path"),
                qwen3_tts_options=qwen3_tts_options,
                sentence_gap_sec=sentence_gap_sec,
                cancel_check=lambda: is_job_cancel_requested(job_id),
            ),
        ).start()

        return jsonify({"success": True, "job_id": job_id, "status": "queued"}), 202

    except Exception as e:
        logger.exception("TTS 流程启动失败")
        return jsonify({"error": str(e)}), 500


@app.route("/api/mfa/download-model/<language>", methods=["POST"])
def download_mfa_model(language: str):
    """下载 MFA 模型"""
    try:
        valid_languages = ["cmn", "zh", "eng", "en", "jpn", "ja", "kor", "ko", "yue"]
        if language not in valid_languages:
            return jsonify({"error": f"不支持的语言: {language}"}), 400

        success, message = MFAChecker.download_model(language)

        if success:
            return jsonify({"success": True, "message": message}), 200
        return jsonify({"success": False, "error": message}), 400

    except Exception as e:
        logger.error("下载模型错误: %s", e, exc_info=True)
        return jsonify({"error": f"下载失败: {str(e)}"}), 500


@app.route("/api/f0/download-rmvpe", methods=["POST"])
def download_rmvpe_model():
    """下载 RMVPE 模型权重 (rmvpe.pt) 到 <项目根>/backend/models/rmvpe/rmvpe.pt"""
    try:
        from f0_extractors import rmvpe_model_path, rmvpe_available

        if rmvpe_available():
            return jsonify({"success": True, "message": "RMVPE 模型已存在，无需重复下载"}), 200

        target_path = rmvpe_model_path()
        target_path.parent.mkdir(parents=True, exist_ok=True)

        url = "https://huggingface.co/lj1995/VoiceConversionWebUI/resolve/main/rmvpe.pt"
        tmp_path = target_path.with_suffix(".pt.downloading")

        logger.info(f"开始下载 RMVPE 模型: {url} -> {target_path}")
        try:
            with requests.get(url, stream=True, timeout=30) as resp:
                resp.raise_for_status()
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
            tmp_path.replace(target_path)
        except Exception as e:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            logger.error(f"RMVPE 下载失败: {e}", exc_info=True)
            return jsonify({
                "success": False,
                "error": f"下载失败: {str(e)}，请手动从 {url} 下载 rmvpe.pt 并放置到 {target_path}",
            }), 500

        if not target_path.exists():
            return jsonify({"success": False, "error": "下载完成但未找到目标文件"}), 500

        logger.info(f"RMVPE 模型下载完成: {target_path}")
        return jsonify({
            "success": True,
            "message": "RMVPE 模型下载完成",
            "model_path": str(target_path),
        }), 200

    except Exception as e:
        logger.error("下载 RMVPE 模型错误: %s", e, exc_info=True)
        return jsonify({"success": False, "error": f"下载失败: {str(e)}"}), 500


@app.route("/api/work-dir/files", methods=["GET"])
def list_work_dir_files():
    """列出工作目录中的文件"""
    try:
        files = []
        
        # 列出 WAV 文件
        for wav_file in WORK_DIR.glob("*.wav"):
            files.append({
                "name": wav_file.name,
                "path": str(wav_file),
                "type": "audio",
                "size": wav_file.stat().st_size,
                "modified": wav_file.stat().st_mtime
            })
        
        # 列出 LAB 文件
        for lab_file in WORK_DIR.glob("*.lab"):
            files.append({
                "name": lab_file.name,
                "path": str(lab_file),
                "type": "label",
                "size": lab_file.stat().st_size,
                "modified": lab_file.stat().st_mtime
            })

        # 列出 MIDI 文件
        for mid_file in WORK_DIR.glob("*.mid"):
            files.append({
                "name": mid_file.name,
                "path": str(mid_file),
                "type": "midi",
                "size": mid_file.stat().st_size,
                "modified": mid_file.stat().st_mtime
            })
        
        # 列出工程文件
        for project_file in WORK_DIR.glob("**/*.ustx"):
            files.append({
                "name": project_file.name,
                "path": str(project_file),
                "type": "project",
                "size": project_file.stat().st_size,
                "modified": project_file.stat().st_mtime
            })

        for project_file in WORK_DIR.glob("**/*.svp"):
            files.append({
                "name": project_file.name,
                "path": str(project_file),
                "type": "project",
                "size": project_file.stat().st_size,
                "modified": project_file.stat().st_mtime
            })

        for project_file in WORK_DIR.glob("*.vsqx"):
            files.append({
                "name": project_file.name,
                "path": str(project_file),
                "type": "project",
                "size": project_file.stat().st_size,
                "modified": project_file.stat().st_mtime
            })
        
        # 按修改时间排序
        files.sort(key=lambda x: x['modified'], reverse=True)
        
        return jsonify({
            "success": True,
            "work_dir": str(WORK_DIR),
            "file_count": len(files),
            "files": files
        }), 200
        
    except Exception as e:
        logger.error("列出文件失败: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/work-dir/open", methods=["POST"])
def open_work_dir():
    """在系统文件管理器中打开 WORK_DIR（backend/work）

    跨平台实现：
    - Windows: os.startfile()，双击打开文件夹的标准方式，无需额外拉起子进程。
    - macOS: `open <dir>`。
    - Linux: `xdg-open <dir>`（依赖桌面环境提供的 xdg-utils，多数发行版默认自带）。

    仅负责"打开"这一个动作，不做任何文件读写；WORK_DIR 不存在时先按需创建，
    避免用户在全新安装、还没跑过任何任务时点击直接报错。
    """
    try:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        work_dir_str = str(WORK_DIR)

        system = platform.system()
        if system == "Windows":
            os.startfile(work_dir_str)  # type: ignore[attr-defined]
        elif system == "Darwin":
            subprocess.Popen(["open", work_dir_str])
        else:
            subprocess.Popen(["xdg-open", work_dir_str])

        logger.info("已打开工作目录: %s", work_dir_str)
        return jsonify({"success": True, "work_dir": work_dir_str}), 200

    except Exception as e:
        logger.error("打开工作目录失败: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/work-dir/download/<path:filename>", methods=["GET"])
def download_work_file(filename: str):
    """下载工作目录中的文件"""
    try:
        # 获取文件的相对路径和名称
        filename = filename.replace('\\', '/')  # 规范化路径分隔符
        
        # 提取最后的文件名
        basename = filename.split('/')[-1]
        
        # 构造完整路径
        if 'projects' in filename:
            # 来自 projects 子目录
            file_path = WORK_DIR / 'projects' / basename
        else:
            # 来自工作目录
            file_path = WORK_DIR / basename
        
        logger.info(f"下载请求: {filename} -> {file_path}")
        
        # 安全检查
        try:
            file_path = file_path.resolve()
            work_dir_resolved = (WORK_DIR).resolve()
            
            if not str(file_path).startswith(str(work_dir_resolved)):
                return jsonify({"error": "无权访问该文件"}), 403
        except ValueError:
            return jsonify({"error": "路径错误"}), 400
        
        if not file_path.exists():
            logger.error(f"文件不存在: {file_path}")
            return jsonify({"error": f"文件不存在: {file_path}"}), 404
        
        if not file_path.is_file():
            return jsonify({"error": "不是文件"}), 400
        
        logger.info(f"下载文件成功: {file_path}")
        return send_from_directory(str(file_path.parent), file_path.name, as_attachment=True)
        
    except Exception as e:
        logger.error(f"下载文件失败: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/work-dir/clear", methods=["POST"])
def clear_work_dir():
    """清空工作目录缓存

    覆盖范围：
    - WORK_DIR 顶层的临时音频/标注/工程文件（wav/lab/mid/txt/TextGrid/vsqx，
      以及 projects/ 下和其他子目录中的 ustx/svp）
    - 已知的缓存子目录：_tts_ref_audio/（TTS 参考音频）、_tts_preview/（TTS
      预览缓存）、subtitles/（字幕识别工作目录）
    - 残留的临时会话目录：*_segs/（分段切片，正常流程结束后会自动删除，
      这里兜底清理异常中断遗留的）、_subtitle_import_*/（字幕导入拆分会话）
    - {stem}_orig.*（原始文件备份）

    安全性：若当前有任务处于运行中（JOBS 中存在 status not in
    done/failed/cancelled 的记录），拒绝执行，避免删除正在被使用的文件。
    """
    try:
        import shutil

        with JOB_LOCK:
            running_jobs = [
                jid for jid, job in JOBS.items()
                if job.get("status") not in ("done", "failed", "cancelled", None)
            ]
        if running_jobs:
            return jsonify({
                "success": False,
                "error": "存在正在运行的任务，请等待任务完成或取消后再清空缓存",
            }), 409

        deleted_files = 0
        deleted_dirs = 0

        # 顶层散落文件（含 projects/ 等子目录中的工程文件，用 ** 递归匹配）
        file_patterns = [
            "*.wav", "*.lab", "*.mid", "*.vsqx", "*.txt", "*.TextGrid",
            "*.ttslt", "*.dtslt",
            "*_orig.*",
            "**/*.ustx", "**/*.svp",
        ]
        for pattern in file_patterns:
            for file_path in WORK_DIR.glob(pattern):
                if file_path.is_file():
                    try:
                        file_path.unlink()
                        deleted_files += 1
                    except OSError as e:
                        logger.warning("删除文件失败 %s: %s", file_path, e)

        # 已知的固定缓存子目录：整目录删除后不重建，下次使用时按需自动创建
        known_cache_dirs = ["_tts_ref_audio", "_tts_preview", "subtitles"]
        for name in known_cache_dirs:
            dir_path = WORK_DIR / name
            if dir_path.is_dir():
                try:
                    shutil.rmtree(dir_path, ignore_errors=True)
                    deleted_dirs += 1
                except OSError as e:
                    logger.warning("删除目录失败 %s: %s", dir_path, e)

        # 残留的临时会话目录（正常流程会自行清理，这里兜底处理异常中断遗留的）
        dir_glob_patterns = ["*_segs", "_subtitle_import_*"]
        for pattern in dir_glob_patterns:
            for dir_path in WORK_DIR.glob(pattern):
                if dir_path.is_dir():
                    try:
                        shutil.rmtree(dir_path, ignore_errors=True)
                        deleted_dirs += 1
                    except OSError as e:
                        logger.warning("删除目录失败 %s: %s", dir_path, e)

        # 若 projects/ 子目录清空后已无文件，一并移除空目录本身
        projects_dir = WORK_DIR / "projects"
        if projects_dir.is_dir() and not any(projects_dir.iterdir()):
            try:
                projects_dir.rmdir()
            except OSError:
                pass

        logger.info(
            "清空工作目录: 删除 %d 个文件, %d 个目录", deleted_files, deleted_dirs
        )

        return jsonify({
            "success": True,
            "message": f"已删除 {deleted_files} 个文件、{deleted_dirs} 个缓存目录",
        }), 200

    except Exception as e:
        logger.error("清空工作目录失败: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# =====================================================================
# 字幕识别（视频/音频 → 逐句字幕，独立于 MFA 对齐管线）
# =====================================================================

SUBTITLE_DIR = (WORK_DIR / "subtitles").resolve()
SUBTITLE_DIR.mkdir(parents=True, exist_ok=True)

# 字幕任务不复用 JOBS（避免与对齐任务的 job_id 空间混在一起、互相误清理），
# 单独一份内存字典，生命周期与主进程一致，足够覆盖"上传→识别→下载"这类
# 短会话场景。
_SUBTITLE_JOBS: Dict[str, dict] = {}
_SUBTITLE_JOBS_LOCK = Lock()


def _set_subtitle_job(job_id: str, **kwargs):
    with _SUBTITLE_JOBS_LOCK:
        _SUBTITLE_JOBS[job_id] = {**_SUBTITLE_JOBS.get(job_id, {}), **kwargs}


def _get_subtitle_job(job_id: str):
    with _SUBTITLE_JOBS_LOCK:
        return _SUBTITLE_JOBS.get(job_id)


def _subtitle_job_cancel_requested(job_id: str) -> bool:
    """字幕识别 / 对齐任务是否被用户请求停止（worker 线程在分块边界轮询）。"""
    with _SUBTITLE_JOBS_LOCK:
        job = _SUBTITLE_JOBS.get(job_id)
        return bool(job and job.get("cancel_requested"))


def _finish_subtitle_job_cancelled(job_id: str, stage: str = "") -> None:
    _set_subtitle_job(job_id, status="cancelled", error="",
                      cancelled_at_stage=stage, finished_at=datetime.now().isoformat())


@app.route("/api/subtitle/status", methods=["GET"])
def subtitle_status():
    """
    字幕功能依赖检查：ffmpeg 是否可用 + qwen-asr 包是否已正确安装。
    前端进入字幕页面时先调用一次，据此展示"未就绪"提示，避免用户上传
    大文件后才发现依赖缺失。

    【2026-08 起】Qwen3-ASR 已迁入 .mfa_env 主进程内本地加载，不再是
    需要单独探活的独立微服务，check_available() 现在检查的是 qwen_asr
    包本身是否已安装，返回字段名（"qwen3_asr"）为兼容前端保留不变。
    """
    ffmpeg_ok, ffmpeg_msg = subtitle_processor.check_ffmpeg_available()
    from alt_aligners import Qwen3ASRAligner
    qwen_ok, qwen_msg = Qwen3ASRAligner.check_available()
    return jsonify({
        "success": True,
        "ffmpeg": {"available": ffmpeg_ok, "message": ffmpeg_msg},
        "qwen3_asr": {"available": qwen_ok, "message": qwen_msg},
        "ready": ffmpeg_ok and qwen_ok,
    }), 200


@app.route("/api/subtitle/upload", methods=["POST"])
def subtitle_upload():
    """
    上传视频/音频文件，仅保存到字幕专用工作目录，不在这里做任何识别。
    返回的 media_id 供后续 /api/subtitle/recognize 引用；同时返回一个
    可直接用于 <video>/<audio> 标签播放的相对 URL。
    """
    try:
        f = request.files.get("file")
        if not f or not f.filename:
            return jsonify({"success": False, "error": "未提供文件"}), 400

        ext = Path(f.filename).suffix.lower()
        if ext not in (subtitle_processor.VIDEO_EXTS | subtitle_processor.AUDIO_EXTS):
            return jsonify({
                "success": False,
                "error": f"不支持的文件类型: {ext or '（无扩展名）'}",
            }), 400

        media_id = uuid.uuid4().hex
        media_dir = SUBTITLE_DIR / media_id
        media_dir.mkdir(parents=True, exist_ok=True)

        stem = sanitize_stem(f.filename)
        saved_name = f"{stem}{ext}"
        saved_path = media_dir / saved_name
        f.save(str(saved_path))

        is_video = subtitle_processor.is_video_file(str(saved_path))

        try:
            duration = subtitle_processor.probe_duration_sec(str(saved_path))
        except Exception as e:
            logger.warning(f"读取媒体时长失败（不影响后续识别）: {e}")
            duration = None

        # 额外提取一份用于前端波形可视化的 PCM WAV。原因：<video>/<audio>
        # 标签播放靠浏览器/系统的完整媒体管线，几乎任何容器格式都能放；但
        # SubtitleWaveform.vue 用 Web Audio API 的 decodeAudioData 来解码出
        # 采样数据画波形，这个接口不是完整的容器解复用器，对 mp4/mkv/avi
        # 等视频容器、甚至部分小众音频编码的支持很不可靠，直接拿原始上传
        # 文件去 decodeAudioData 经常报 "Unable to decode audio data"。这里
        # 统一转成 PCM WAV（复用 extract_audio，与 ASR 识别用的是同一套
        # ffmpeg 转码逻辑，已经过验证）用于波形预览，解码稳定性因此与原始
        # 容器格式、编码完全无关。仅用于可视化，不影响实际播放/剪辑/导出，
        # 转码失败（如 ffmpeg 不可用）也不算上传失败，只是波形不显示。
        waveform_url = None
        try:
            ffmpeg_ok, _ = subtitle_processor.check_ffmpeg_available()
            if ffmpeg_ok:
                waveform_wav_path = media_dir / "_waveform_preview.wav"
                subtitle_processor.extract_audio(str(saved_path), str(waveform_wav_path))
                waveform_url = f"/api/subtitle/media/{media_id}/{quote(waveform_wav_path.name)}"
        except Exception as e:
            logger.warning(f"波形预览音频提取失败（不影响播放与字幕编辑）: {e}")
            waveform_url = None

        return jsonify({
            "success": True,
            "media_id": media_id,
            "filename": f.filename,
            "is_video": is_video,
            "duration": duration,
            "play_url": f"/api/subtitle/media/{media_id}/{quote(saved_name)}",
            "waveform_url": waveform_url,
        }), 200

    except Exception as e:
        logger.error(f"字幕媒体上传失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/subtitle/media/<media_id>/<path:filename>", methods=["GET"])
def subtitle_media_serve(media_id: str, filename: str):
    """
    提供已上传媒体文件的播放访问（<video>/<audio> 标签直接用这个 URL 作为
    src）。Flask 开发服务器不支持 HTTP Range 分块，大视频快进体验一般，
    但满足"上传后本地预览校对字幕"这个用途已经足够。
    """
    try:
        media_dir = (SUBTITLE_DIR / media_id).resolve()
        if not str(media_dir).startswith(str(SUBTITLE_DIR)):
            return jsonify({"error": "无权访问"}), 403
        file_path = (media_dir / filename).resolve()
        if not str(file_path).startswith(str(media_dir)) or not file_path.is_file():
            return jsonify({"error": "文件不存在"}), 404
        return send_from_directory(str(file_path.parent), file_path.name)
    except Exception as e:
        logger.error(f"字幕媒体访问失败: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/subtitle/recognize", methods=["POST"])
def subtitle_recognize():
    """
    异步启动字幕识别任务。body（JSON）：
      - media_id           : /api/subtitle/upload 返回的媒体 ID（必填）
      - language           : 语言代码，"auto" 或 zh/en/ja/... 等（默认 "auto"，
                              对应 Qwen3-ASR 自动语言检测）
      - device             : "auto"|"cpu"|"cuda"，Qwen3-ASR 本地推理使用的运行设备（默认 "auto"）
      - max_chars          : 单条字幕最大字符数，超过则按标点二次拆分（默认 34）
      - split_at_sentence_end : 是否允许按句末切分（默认 False）。开启后
                              无条件遇到句末标点（。！？；等）就切成下
                              一条字幕，与长度无关；关闭时只有整段超过
                              max_chars 才会在句末标点处二次拆分
      - allow_comma_split  : 是否把逗号/顿号也当作切分点（默认 False，
                              只在句末标点处切）。仅在
                              split_at_sentence_end=True 时才生效；
                              开启后连逗号也会切成下一条字幕，与长度无关
      - remove_punctuation : 是否在识别结果中移除标点符号（默认 False）
      - close_vad_gaps     : 是否开启"VAD 合并间隔"（默认 False）。开启后
                              相邻两条字幕间只要静音间隙大于
                              vad_gap_threshold_sec，就把这段间隙对半分
                              配到中点（不论间隙多长，都是均分而非收紧
                              到贴合），让两条字幕挨得更近，但不合并
                              文本、不减少条目数
      - vad_gap_threshold_sec : 触发这一处理的间隔下限（秒，默认 0.6）；
                              间隔小于等于该值时保持原样不动
      - batch_size         : Qwen3-ASR 推理批大小（默认 8），透传给
                              本地模型的 max_inference_batch_size；
                              显存不足调小，显存充裕可调大提速

    与 /api/pipeline/job/<job_id> 使用同一套"轮询进度"前端交互模式，但
    走独立的 job 存储（/api/subtitle/job/<job_id>），避免和对齐任务混在
    一起。
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        media_id = (data.get("media_id") or "").strip()
        if not media_id:
            return jsonify({"success": False, "error": "缺少 media_id"}), 400

        media_dir = (SUBTITLE_DIR / media_id).resolve()
        if not str(media_dir).startswith(str(SUBTITLE_DIR)) or not media_dir.is_dir():
            return jsonify({"success": False, "error": "媒体不存在或已过期，请重新上传"}), 404

        media_files = [p for p in media_dir.iterdir() if p.is_file()]
        if not media_files:
            return jsonify({"success": False, "error": "媒体目录为空，请重新上传"}), 404
        src_path = media_files[0]

        language = data.get("language", "auto")
        device = data.get("device", "auto")
        try:
            max_chars = int(data.get("max_chars", subtitle_processor.MAX_SUBTITLE_CHARS))
        except (TypeError, ValueError):
            max_chars = subtitle_processor.MAX_SUBTITLE_CHARS
        max_chars = max(8, min(max_chars, 120))
        split_at_sentence_end = bool(data.get("split_at_sentence_end", False))
        allow_comma_split = bool(data.get("allow_comma_split", False))
        remove_punctuation = bool(data.get("remove_punctuation", False))
        close_vad_gaps = bool(data.get("close_vad_gaps", False))
        try:
            vad_gap_threshold_sec = float(data.get("vad_gap_threshold_sec", 0.6))
        except (TypeError, ValueError):
            vad_gap_threshold_sec = 0.6
        vad_gap_threshold_sec = max(0.05, min(vad_gap_threshold_sec, 5.0))
        try:
            batch_size = int(data.get("batch_size", 8))
        except (TypeError, ValueError):
            batch_size = 8
        batch_size = max(1, min(batch_size, 64))

        ffmpeg_ok, ffmpeg_msg = subtitle_processor.check_ffmpeg_available()
        if not ffmpeg_ok:
            return jsonify({"success": False, "error": ffmpeg_msg}), 400

        job_id = uuid.uuid4().hex
        _set_subtitle_job(
            job_id,
            status="running",
            media_id=media_id,
            progress={"done": 0, "total": 0, "stage": "extract"},
        )

        def _run():
            try:
                work_wav = media_dir / "_extracted_16k.wav"
                if subtitle_processor.is_video_file(str(src_path)) or src_path.suffix.lower() != ".wav":
                    subtitle_processor.extract_audio(str(src_path), str(work_wav))
                else:
                    work_wav = src_path
                if _subtitle_job_cancel_requested(job_id):
                    _finish_subtitle_job_cancelled(job_id, "extract")
                    return

                def _progress(done, total):
                    _set_subtitle_job(
                        job_id,
                        status="running",
                        progress={"done": done, "total": total, "stage": "recognize"},
                    )

                entries = subtitle_processor.transcribe_to_subtitles(
                    str(work_wav),
                    language=language,
                    device=device,
                    max_chars=max_chars,
                    progress_cb=_progress,
                    allow_comma_split=allow_comma_split,
                    split_at_sentence_end=split_at_sentence_end,
                    remove_punctuation=remove_punctuation,
                    close_vad_gaps=close_vad_gaps,
                    vad_gap_threshold_sec=vad_gap_threshold_sec,
                    batch_size=batch_size,
                    cancel_check=lambda: _subtitle_job_cancel_requested(job_id),
                )

                if _subtitle_job_cancel_requested(job_id):
                    _finish_subtitle_job_cancelled(job_id, "recognize")
                    return
                _set_subtitle_job(
                    job_id,
                    status="done",
                    result={
                        "success": True,
                        "entries": [e.to_dict() for e in entries],
                        "count": len(entries),
                    },
                )
            except subtitle_processor.SubtitleCancelled:
                logger.info("字幕识别已被用户停止: %s", job_id)
                _finish_subtitle_job_cancelled(job_id, "recognize")
            except Exception as e:
                logger.error(f"字幕识别任务失败: {e}", exc_info=True)
                _set_subtitle_job(job_id, status="failed", error=str(e))

        Thread(target=_run, daemon=True).start()

        return jsonify({"success": True, "job_id": job_id}), 200

    except Exception as e:
        logger.error(f"字幕识别启动失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/subtitle-align/status", methods=["GET"])
def subtitle_align_status():
    """
    字幕对齐（Qwen3-ForcedAligner）依赖检查：ffmpeg 是否可用 + qwen-asr
    包是否已正确安装。与 /api/subtitle/status 对称，但检查的是
    Qwen3ForcedAligner（而非 Qwen3ASRAligner），因为字幕对齐页走的是
    对齐模型而不是识别模型，两者依赖的具体可用性可能不同步。
    """
    ffmpeg_ok, ffmpeg_msg = subtitle_processor.check_ffmpeg_available()
    from alt_aligners import Qwen3ForcedAligner
    qwen_ok, qwen_msg = Qwen3ForcedAligner.check_available()
    return jsonify({
        "success": True,
        "ffmpeg": {"available": ffmpeg_ok, "message": ffmpeg_msg},
        "qwen3_fa": {"available": qwen_ok, "message": qwen_msg},
        "ready": ffmpeg_ok and qwen_ok,
    }), 200


@app.route("/api/subtitle-align/run", methods=["POST"])
def subtitle_align_run():
    """使用 Qwen3-ForcedAligner 做句子级字幕对齐。

    这里刻意不暴露词级结果：Qwen3-FA 的细粒度输出只作为句子边界
    对齐依据，接口返回的是可编辑的句子级字幕条目。
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        media_id = (data.get("media_id") or "").strip()
        text = (data.get("text") or "").strip()
        language = (data.get("language") or "Chinese").strip()
        device = (data.get("device") or "auto").strip()
        if not media_id or not text:
            return jsonify({"success": False, "error": "请先导入音视频并输入文本"}), 400
        media_dir = (SUBTITLE_DIR / media_id).resolve()
        if not str(media_dir).startswith(str(SUBTITLE_DIR)) or not media_dir.is_dir():
            return jsonify({"success": False, "error": "媒体不存在或已过期，请重新上传"}), 404
        source = next((p for p in media_dir.iterdir()
                       if p.is_file() and not p.name.startswith("_")), None)
        if source is None:
            return jsonify({"success": False, "error": "媒体文件不存在"}), 404
        ok, msg = subtitle_processor.check_ffmpeg_available()
        if not ok:
            return jsonify({"success": False, "error": msg}), 400

        job_id = uuid.uuid4().hex
        _set_subtitle_job(
            job_id,
            status="running",
            media_id=media_id,
            kind="align",
            progress={"done": 0, "total": 0, "stage": "extract"},
        )

        def _run():
            # 取消检查按线程登记：Qwen3-FA 的分块对齐循环会在每个分块边界轮询
            from alt_aligners import AlignCancelled, set_align_cancel_check
            set_align_cancel_check(lambda: _subtitle_job_cancel_requested(job_id))
            try:
                wav = media_dir / "_align_16k.wav"
                _set_subtitle_job(job_id, status="running",
                                  progress={"done": 0, "total": 0, "stage": "extract"})
                subtitle_processor.extract_audio(str(source), str(wav))
                if _subtitle_job_cancel_requested(job_id):
                    _finish_subtitle_job_cancelled(job_id, "extract")
                    return
                _set_subtitle_job(job_id, status="running",
                                  progress={"done": 0, "total": 0, "stage": "align"})
                duration = subtitle_processor.probe_duration_sec(str(source)) or subtitle_processor.probe_duration_sec(str(wav))
                from alt_aligners import get_aligner, maybe_unload_qwen3_forced_aligner_after_task
                aligner = get_aligner("qwen3_aligner", device=device)
                try:
                    result = aligner.align(str(wav), text, language)
                finally:
                    # 【用完即卸】字幕对齐页（本路由）此前直接调用 aligner.align()，
                    # 没有走 pipeline._run_alignment()，也不是 subtitle_import /
                    # tts_processor 的循环任务，因此 unload_qwen3_aligner_after_task
                    # 对它完全不生效。这里是"一次字幕对齐任务"的真正边界：align()
                    # 已返回（其内部局部变量随栈帧销毁），此时卸载才能真正归还显存。
                    # 无论成功/失败都触发，失败任务同样应当放行显存。
                    try:
                        maybe_unload_qwen3_forced_aligner_after_task()
                    except Exception as _unload_err:
                        logger.warning(f"[Qwen3-FA] 「用完即卸」释放模型失败（不影响本次对齐结果）: {_unload_err}")
                if _subtitle_job_cancel_requested(job_id):
                    _finish_subtitle_job_cancelled(job_id, "align")
                    return
                if not result.get("success"):
                    raise RuntimeError(result.get("error", "Qwen3-FA 对齐失败"))

                import re as _re
                split_sentence = bool(data.get("splitSentence", True))
                split_comma = bool(data.get("splitComma", False)) and split_sentence
                max_chars = max(1, min(int(data.get("maxChars", 34) or 34), 500))
                split_re = r"\n+|(?<=[。！？.!?；;])\s*"
                if split_comma:
                    split_re = r"\n+|(?<=[。！？.!?；;,，、])\s*"
                parts = [x.strip() for x in _re.split(split_re, text) if x.strip()] if split_sentence else [text]
                # 长句按最大字数继续切分，优先在空格处断开，保证设置项在
                # 对齐页和字幕识别页具有一致的直观行为。
                expanded = []
                for part in parts:
                    while len(part) > max_chars:
                        cut = part.rfind(" ", 0, max_chars + 1)
                        if cut < max_chars // 2:
                            cut = max_chars
                        expanded.append(part[:cut].strip())
                        part = part[cut:].strip()
                    if part:
                        expanded.append(part)
                parts = expanded
                if data.get("removePunctuation"):
                    parts = [_re.sub(r"[，。！？；：、“”‘’（）()【】\[\],.!?;:'\"()]", "", p).strip() for p in parts]
                    parts = [p for p in parts if p]
                if not parts:
                    parts = [text]
                # 句子级输出：用 Qwen3-FA 的字/词级时间戳给每个句子定位——句子起点 =
                # 该句首个可发音字的起点，终点 = 末个可发音字的终点，句间真实的停顿
                # （即 LAB 里的 SIL）原样保留为相邻字幕之间的空隙。词级 token 本身不会
                # 泄漏到字幕编辑界面，这里只取每句的首尾边界。
                #
                # 【历史 bug】此前这里完全没有读取 FA 的时间戳，只把 result 当作"能对齐"
                # 的成功标志，随后按句子字数占比把整段时长均摊——于是字幕首尾相接、
                # 停顿全部丢失（看起来像被合并了），而且"VAD 合并间隔"开关也因此无处
                # 生效（均摊结果本来就没有间隙）。
                from alt_aligners import sentence_spans_from_word_entries
                spans = sentence_spans_from_word_entries(
                    parts, result.get("word_entries") or [], language,
                )
                if spans is None:
                    logger.warning(
                        "[subtitle-align] 文本可发音单元数与 Qwen3-FA 对齐条目数不一致"
                        f"（句子 {len(parts)} 条，对齐条目 {len(result.get('word_entries') or [])} 个），"
                        "无法逐句定位，退回按字数均摊。请检查输入文本是否与音频内容一致。"
                    )

                # VAD 合并间隔：字幕识别页用 close_vad_gaps / vad_gap_threshold_sec，
                # 对齐页前端历史上发的是 vadGapEnabled / vadGapThresholdSec。两套名字
                # 都接受，避免前端/其它调用方改名后再次悄悄失效。
                _raw_close = data.get("close_vad_gaps", data.get("vadGapEnabled", False))
                close_vad_gaps = _raw_close is True or str(_raw_close).lower() in ("1", "true", "yes")
                try:
                    vad_gap_threshold_sec = float(
                        data.get("vad_gap_threshold_sec", data.get("vadGapThresholdSec", 0.6))
                    )
                except (TypeError, ValueError):
                    vad_gap_threshold_sec = 0.6
                vad_gap_threshold_sec = max(0.05, min(vad_gap_threshold_sec, 5.0))

                entries, align_mode = subtitle_processor.build_aligned_sentence_entries(
                    parts, spans, duration or 0.0,
                    close_vad_gaps=close_vad_gaps,
                    vad_gap_threshold_sec=vad_gap_threshold_sec,
                )
                _set_subtitle_job(
                    job_id,
                    status="done",
                    result={"success": True, "entries": entries, "count": len(entries),
                            "granularity": "sentence", "backend": "qwen3_aligner",
                            "align_mode": align_mode},
                )
            except AlignCancelled:
                logger.info("字幕对齐已被用户停止: %s", job_id)
                _finish_subtitle_job_cancelled(job_id, "align")
            except Exception as e:
                logger.error(f"字幕对齐失败: {e}", exc_info=True)
                _set_subtitle_job(job_id, status="failed", error=str(e))
            finally:
                set_align_cancel_check(None)

        Thread(target=_run, daemon=True).start()
        return jsonify({"success": True, "job_id": job_id}), 200
    except Exception as e:
        logger.error(f"字幕对齐失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/subtitle/job/<job_id>/cancel", methods=["POST"])
def subtitle_job_cancel(job_id: str):
    """
    请求停止字幕识别 / 字幕对齐任务（协作式）：只置 cancel_requested，
    worker 在下一个语音块 / 对齐分块边界发现后收尾，并把 status 置为 "cancelled"。
    正在进行的单次模型推理无法中途打断，所以可能要等当前这一块跑完。
    """
    with _SUBTITLE_JOBS_LOCK:
        job = _SUBTITLE_JOBS.get(job_id)
        if job is None:
            return jsonify({"success": False, "error": "任务不存在或已过期"}), 404
        if job.get("status") in ("done", "failed", "cancelled"):
            return jsonify({"success": False, "error": "任务已结束，无需停止",
                            "status": job.get("status")}), 409
        job["cancel_requested"] = True
    return jsonify({"success": True, "status": "cancel_requested"}), 200


@app.route("/api/subtitle/job/<job_id>", methods=["GET"])
def subtitle_job_status(job_id: str):
    job = _get_subtitle_job(job_id)
    if job is None:
        return jsonify({"success": False, "error": "任务不存在或已过期"}), 404
    return jsonify({"success": True, "job": job}), 200


@app.route("/api/subtitle/export", methods=["POST"])
def subtitle_export():
    """
    将前端当前编辑好的字幕条目导出为 SRT/LRC/TXT 文本，直接在响应体里
    返回文本内容（字幕数据本就在前端内存中，不需要读写工作目录，前端
    收到文本后用 Blob 方式触发浏览器下载即可）。

    body（JSON）：
      - entries : [{"start": 1.2, "end": 3.4, "text": "..."}, ...]
      - format  : "srt" | "lrc" | "txt"
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        entries = data.get("entries") or []
        fmt = (data.get("format") or "srt").lower()
        if fmt not in subtitle_processor.EXPORTERS:
            return jsonify({"success": False, "error": f"不支持的导出格式: {fmt}"}), 400
        if not isinstance(entries, list) or not entries:
            return jsonify({"success": False, "error": "没有可导出的字幕内容"}), 400

        content = subtitle_processor.export_subtitles(entries, fmt)
        return jsonify({"success": True, "format": fmt, "content": content}), 200

    except Exception as e:
        logger.error(f"字幕导出失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/subtitle/split_entry", methods=["POST"])
def subtitle_split_entry():
    """
    把编辑区里的一条字幕手动拆成两条（"✂️ 拆分"按钮）。这条字幕此时可能
    已经被用户编辑、合并过，早就没有识别阶段的逐字时间戳了，所以是无状态
    的纯计算接口：前端把当前这一行的 start/end/text 传进来，后端按文本
    标点/长度比例算出一个拆分点，返回两条新的 {start, end, text}，不涉及
    磁盘或 job 状态（同 /api/subtitle/export 的"前端持有数据"模式）。

    body（JSON）：
      - start       : 该条字幕当前开始时间（秒，必填）
      - end         : 该条字幕当前结束时间（秒，必填，需大于 start）
      - text        : 该条字幕当前文本（必填，允许为空字符串）
      - split_ratio : 可选，0~1 之间的拆分位置比例（例如波形轴拆分按钮
                      按播放头位置换算得到）；不传则使用后端默认的按
                      文本长度比例估算。仅在文本中找不到合适的标点作为
                      拆分点时才会真正生效（见 split_entry_manually
                      文档字符串），仍然只影响“文本切分点”，不直接
                      决定返回的时间边界——精确的播放头时间由前端在
                      拿到返回结果后自行覆盖 left.end / right.start。
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        text = data.get("text", "")
        try:
            start = float(data.get("start"))
            end = float(data.get("end"))
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "start/end 必须是数字"}), 400

        if end <= start:
            return jsonify({"success": False, "error": "end 必须大于 start"}), 400
        if not isinstance(text, str):
            return jsonify({"success": False, "error": "text 必须是字符串"}), 400

        split_ratio_raw = data.get("split_ratio", None)
        kwargs = {}
        if split_ratio_raw is not None:
            try:
                kwargs["split_ratio"] = max(0.0, min(1.0, float(split_ratio_raw)))
            except (TypeError, ValueError):
                pass

        left, right = subtitle_processor.split_entry_manually(text, start, end, **kwargs)
        return jsonify({"success": True, "left": left, "right": right}), 200

    except Exception as e:
        logger.error(f"字幕手动拆分失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/subtitle/embed", methods=["POST"])
def subtitle_embed():
    """
    把前端当前编辑好的字幕，以"软字幕"（独立字幕轨，播放器里可开关/切换，
    不烧录进画面）方式封装进原始视频/音频，生成一个可下载的新文件。

    与 /api/subtitle/export（只返回 SRT/LRC/TXT 文本）是两回事：这里落盘
    生成的是一个完整的新媒体文件，用 ffmpeg "-c copy" 只拷贝原始视频/
    音频流、新增一条字幕流，速度接近纯文件拷贝，不重新编码、不损失画质
    音质。大文件封装可能耗时数秒到数十秒，所以走异步 job 轮询，复用
    /api/subtitle/recognize 那一套 job 存储。

    body（JSON）：
      - media_id : /api/subtitle/upload 返回的媒体 ID（必填）
      - entries  : [{"start": 1.2, "end": 3.4, "text": "..."}, ...]（必填，
                   与 /api/subtitle/export 同结构，即前端此刻编辑区里的
                   最终字幕内容，不依赖识别阶段是否还留有该任务的 job）

    轮询 /api/subtitle/job/<job_id>，done 后 job.result 里的
    download_url 即可直接用于下载（GET，浏览器可直接触发保存）。
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        media_id = (data.get("media_id") or "").strip()
        entries = data.get("entries") or []
        if not media_id:
            return jsonify({"success": False, "error": "缺少 media_id"}), 400
        if not isinstance(entries, list) or not entries:
            return jsonify({"success": False, "error": "没有可嵌入的字幕内容"}), 400

        media_dir = (SUBTITLE_DIR / media_id).resolve()
        if not str(media_dir).startswith(str(SUBTITLE_DIR)) or not media_dir.is_dir():
            return jsonify({"success": False, "error": "媒体不存在或已过期，请重新上传"}), 404

        # 原始媒体文件：目录下除了识别阶段产生的 _extracted_16k.wav /
        # 本接口自身产物（_embed_ 软字幕 / _embedvideo_ 硬字幕烧录）
        # 之外的那个文件。
        media_files = [
            p for p in media_dir.iterdir()
            if p.is_file() and p.name != "_extracted_16k.wav"
            and not p.name.startswith("_embed_") and not p.name.startswith("_embedvideo_")
        ]
        if not media_files:
            return jsonify({"success": False, "error": "媒体目录为空，请重新上传"}), 404
        src_path = media_files[0]

        ffmpeg_ok, ffmpeg_msg = subtitle_processor.check_ffmpeg_available()
        if not ffmpeg_ok:
            return jsonify({"success": False, "error": ffmpeg_msg}), 400

        try:
            srt_content = subtitle_processor.export_srt(entries)
        except Exception as e:
            return jsonify({"success": False, "error": f"字幕内容有误，无法生成 SRT: {e}"}), 400

        job_id = uuid.uuid4().hex
        _set_subtitle_job(job_id, status="running", media_id=media_id, progress={"stage": "embed"})

        def _run():
            try:
                srt_path = media_dir / f"_embed_{job_id}.srt"
                srt_path.write_text(srt_content, encoding="utf-8")

                is_audio_only = not subtitle_processor.is_video_file(str(src_path))
                # 音频输入强制走 .mka（Matroska Audio）——WAV/MP3/FLAC 等
                # 常见音频容器完全不支持字幕流，mux_soft_subtitles 内部
                # 已经固定用 "-f matroska" 复用，输出文件名后缀必须跟着
                # 改成 .mka，否则文件名后缀和实际容器格式对不上。
                out_ext = ".mka" if is_audio_only else src_path.suffix
                out_name = f"_embed_{job_id}{out_ext}"
                out_path = media_dir / out_name

                subtitle_processor.mux_soft_subtitles(
                    str(src_path), str(srt_path), str(out_path),
                    is_audio_only=is_audio_only,
                )

                _set_subtitle_job(
                    job_id,
                    status="done",
                    result={
                        "success": True,
                        "filename": f"{Path(src_path).stem}_字幕{out_ext}",
                        "download_url": f"/api/subtitle/embed/download/{media_id}/{out_name}",
                    },
                )
            except Exception as e:
                logger.error(f"字幕嵌入任务失败: {e}", exc_info=True)
                _set_subtitle_job(job_id, status="failed", error=str(e))

        Thread(target=_run, daemon=True).start()

        return jsonify({"success": True, "job_id": job_id}), 200

    except Exception as e:
        logger.error(f"字幕嵌入启动失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/subtitle/embed-video", methods=["POST"])
def subtitle_embed_video():
    """
    专供纯音频文件使用：把当前编辑区字幕烧录（硬字幕，不可关闭）进一段
    纯色背景画面，与原始音频合成一个标准 mp4。

    与 /api/subtitle/embed（软字幕）的关系：软字幕封装音频只能落到
    .mka 容器，而不少播放器（包括 VLC 桌面端）在"纯音频文件"上不会
    渲染字幕轨——即便字幕轨已启用，也没有画面可以叠加显示。这个接口
    换一种更"笨"但更可靠的方式：造一帧纯色画面撑出一个标准视频容器，
    把字幕直接画进画面里，任何播放器打开都能看到，代价是字幕不能像
    软字幕那样被关闭/切换语言。

    body（JSON）：
      - media_id : /api/subtitle/upload 返回的媒体 ID（必填，且必须是
                   音频文件；视频文件请使用 /api/subtitle/embed）
      - entries  : [{"start": 1.2, "end": 3.4, "text": "..."}, ...]（必填）

    轮询方式与 /api/subtitle/embed 完全一致，同样用
    /api/subtitle/job/<job_id>。
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        media_id = (data.get("media_id") or "").strip()
        entries = data.get("entries") or []
        if not media_id:
            return jsonify({"success": False, "error": "缺少 media_id"}), 400
        if not isinstance(entries, list) or not entries:
            return jsonify({"success": False, "error": "没有可嵌入的字幕内容"}), 400

        media_dir = (SUBTITLE_DIR / media_id).resolve()
        if not str(media_dir).startswith(str(SUBTITLE_DIR)) or not media_dir.is_dir():
            return jsonify({"success": False, "error": "媒体不存在或已过期，请重新上传"}), 404

        media_files = [
            p for p in media_dir.iterdir()
            if p.is_file() and p.name != "_extracted_16k.wav"
            and not p.name.startswith("_embed_") and not p.name.startswith("_embedvideo_")
        ]
        if not media_files:
            return jsonify({"success": False, "error": "媒体目录为空，请重新上传"}), 404
        src_path = media_files[0]

        if subtitle_processor.is_video_file(str(src_path)):
            return jsonify({"success": False, "error": "该媒体已是视频，请使用软字幕导出"}), 400

        ffmpeg_ok, ffmpeg_msg = subtitle_processor.check_ffmpeg_available()
        if not ffmpeg_ok:
            return jsonify({"success": False, "error": ffmpeg_msg}), 400

        try:
            srt_content = subtitle_processor.export_srt(entries)
        except Exception as e:
            return jsonify({"success": False, "error": f"字幕内容有误，无法生成 SRT: {e}"}), 400

        try:
            duration = subtitle_processor.probe_duration_sec(str(src_path))
        except Exception as e:
            return jsonify({"success": False, "error": f"读取音频时长失败: {e}"}), 400

        job_id = uuid.uuid4().hex
        _set_subtitle_job(job_id, status="running", media_id=media_id, progress={"stage": "embed_video"})

        def _run():
            try:
                srt_path = media_dir / f"_embedvideo_{job_id}.srt"
                srt_path.write_text(srt_content, encoding="utf-8")

                out_name = f"_embedvideo_{job_id}.mp4"
                out_path = media_dir / out_name

                subtitle_processor.burn_subtitles_to_video(
                    str(src_path), str(srt_path), str(out_path), duration_sec=duration,
                )

                _set_subtitle_job(
                    job_id,
                    status="done",
                    result={
                        "success": True,
                        "filename": f"{Path(src_path).stem}_字幕.mp4",
                        "download_url": f"/api/subtitle/embed/download/{media_id}/{out_name}",
                    },
                )
            except Exception as e:
                logger.error(f"字幕烧录任务失败: {e}", exc_info=True)
                _set_subtitle_job(job_id, status="failed", error=str(e))

        Thread(target=_run, daemon=True).start()

        return jsonify({"success": True, "job_id": job_id}), 200

    except Exception as e:
        logger.error(f"字幕烧录启动失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/subtitle/embed/download/<media_id>/<path:filename>", methods=["GET"])
def subtitle_embed_download(media_id: str, filename: str):
    """
    下载 /api/subtitle/embed 或 /api/subtitle/embed-video 生成的内嵌
    字幕文件。文件名固定形如 _embed_<job_id><ext>（软字幕）或
    _embedvideo_<job_id>.mp4（硬字幕烧录），均由后端自己生成，不接受
    任意路径；as_attachment 触发浏览器另存为，下载名用原始文件名 +
    "_字幕" 后缀更利于识别。
    """
    try:
        media_dir = (SUBTITLE_DIR / media_id).resolve()
        if not str(media_dir).startswith(str(SUBTITLE_DIR)):
            return jsonify({"error": "无权访问"}), 403
        if not (filename.startswith("_embed_") or filename.startswith("_embedvideo_")):
            return jsonify({"error": "无权访问"}), 403
        file_path = (media_dir / filename).resolve()
        if not str(file_path).startswith(str(media_dir)) or not file_path.is_file():
            return jsonify({"error": "文件不存在或已过期，请重新生成"}), 404

        # 下载名去掉内部 job_id 前缀，还原成"原文件名_字幕.ext"
        media_files = [
            p for p in media_dir.iterdir()
            if p.is_file() and p.name != "_extracted_16k.wav"
            and not p.name.startswith("_embed_") and not p.name.startswith("_embedvideo_")
        ]
        if media_files:
            stem = Path(media_files[0]).stem
        else:
            stem = "subtitle"
        download_name = f"{stem}_字幕{file_path.suffix}"

        return send_from_directory(
            str(file_path.parent), file_path.name,
            as_attachment=True, download_name=download_name,
        )
    except Exception as e:
        logger.error(f"字幕嵌入文件下载失败: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/subtitle/cleanup", methods=["POST"])
def subtitle_cleanup():
    """
    删除某个 media_id 对应的已上传媒体文件与中间产物，供前端在用户离开
    字幕页面 / 主动清除时调用，避免上传的大体积视频长期占用磁盘。
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        media_id = (data.get("media_id") or "").strip()
        if not media_id:
            return jsonify({"success": False, "error": "缺少 media_id"}), 400
        media_dir = (SUBTITLE_DIR / media_id).resolve()
        if not str(media_dir).startswith(str(SUBTITLE_DIR)):
            return jsonify({"success": False, "error": "无权访问"}), 403
        if media_dir.is_dir():
            shutil.rmtree(media_dir, ignore_errors=True)
        return jsonify({"success": True}), 200
    except Exception as e:
        logger.error(f"字幕媒体清理失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


# =====================================================================
# 字幕编辑（独立页面 SubtitleEditor.vue）：上传媒体 + 导入已有 SRT/LRC/LAB
# 字幕直接进入时间轴编辑器校对，不经过 ASR 识别。媒体上传/播放/清理
# 复用 /api/subtitle/upload、/api/subtitle/media、/api/subtitle/cleanup
# 与 SUBTITLE_DIR（字幕编辑本质上也是"媒体 + 字幕条目"的编辑会话，
# 与字幕识别页共用同一套媒体存储没有问题）；导出同样复用
# /api/subtitle/export（已在上方 EXPORTERS 里新增 "lab" 格式）与
# /api/subtitle/split_entry。这里只新增"导入 SRT/LRC/LAB 文件解析为
# 字幕条目"这一步识别页没有的能力，解析逻辑直接复用 subtitle_import.py
# 里的 parse_subtitle_file（SRT/LRC 已在"字幕跟读"功能验证过，LAB
# 解析 parse_lab 是本次新增，用于导入本项目自己导出的字幕级 LAB）。
# =====================================================================

@app.route("/api/subtitle-editor/import", methods=["POST"])
def subtitle_editor_import():
    """
    解析用户上传的 SRT/LRC/LAB 字幕文件，返回字幕条目列表供前端直接载入
    编辑器（不切音频、不对齐，纯文本解析，是本路由与
    /api/subtitle-import/split 的关键区别——后者是为了做强制对齐才把
    音频按字幕时间轴切片）。

    请求为 multipart/form-data：
      - subtitle_file : .srt / .lrc / .lab 字幕文件（必填；其余扩展名按
                        内容自动判断格式）
      - duration       : 当前媒体总时长（秒，可选）。仅在字幕是 LRC 格式
                         时用于推断最后一条的结束时间；不传时最后一条
                         结束时间使用固定兜底时长（见 parse_lrc）。LAB
                         本身自带精确的起止时间，不受此参数影响。

    响应：
      {
        "success": true,
        "format": "srt" | "lrc" | "lab",
        "entries": [{"start": float, "end": float, "text": str}, ...]
      }
    """
    try:
        subtitle_file = request.files.get("subtitle_file")
        if not subtitle_file or not subtitle_file.filename:
            return jsonify({"success": False, "error": "请上传 SRT / LRC / LAB 字幕文件"}), 400

        duration_raw = request.form.get("duration", "").strip()
        audio_duration: Optional[float] = None
        if duration_raw:
            try:
                audio_duration = float(duration_raw)
            except ValueError:
                audio_duration = None

        subtitle_bytes = subtitle_file.read()
        subtitle_text = _decode_subtitle_text(subtitle_bytes)

        fmt, cues = subtitle_import.parse_subtitle_file(
            subtitle_file.filename, subtitle_text, audio_duration_sec=audio_duration
        )
        if not cues:
            return jsonify({
                "success": False,
                "error": f"未能从字幕文件（识别为 {fmt.upper()}）中解析出任何有效条目",
            }), 400

        entries = [{"start": c.start, "end": c.end, "text": c.text} for c in cues]
        return jsonify({"success": True, "format": fmt, "entries": entries}), 200

    except Exception as e:
        logger.error(f"字幕编辑器导入失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


# =====================================================================
# 字幕导入（SRT/LRC → 按时间轴切分音频 → 固定用 Qwen3-FA 逐句强制对齐）
#   与 /api/subtitle/* （音频→字幕，ASR 方向）互为反向操作，独立成
#   subtitle_import.py 模块，不复用/不影响 subtitle_processor.py 的
#   识别流程。
# =====================================================================

@app.route("/api/subtitle-import/split", methods=["POST"])
def subtitle_import_split():
    """
    「对话文本框批量处理」的"导入字幕"入口：上传一份完整音频 + 一份
    SRT/LRC 字幕文件，后端按字幕时间轴把音频切成若干独立小 WAV（每条
    字幕一个），返回可供前端逐个下载拼装成 DialogueBox 的清单——前端
    随后把每个切片当作用户手动上传的 audio_{i}，文本作为 text_{i}，
    像"文件夹导入"一样批量追加为多个对话框，仍然走现有
    /api/dialogue/process（对齐后端固定选 Qwen3-ForcedAligner）。

    请求为 multipart/form-data：
      - audio_file    : 完整音频文件（必填）
      - subtitle_file : .srt 或 .lrc 字幕文件（必填；.txt 按内容自动
                        判断格式）

    响应：
      {
        "success": true,
        "session_id": str,        # 供 /api/subtitle-import/slice/<id>/<n> 下载切片
        "cues": [{"index": int, "text": str, "start": float, "end": float}, ...],
        "gap_count": int,         # 被跳过的静音间隙数量（不生成对话框）
        "gap_total_sec": float,
      }
    """
    try:
        audio_file = request.files.get("audio_file")
        subtitle_file = request.files.get("subtitle_file")
        if not audio_file or not audio_file.filename:
            return jsonify({"success": False, "error": "请上传完整音频文件"}), 400
        if not subtitle_file or not subtitle_file.filename:
            return jsonify({"success": False, "error": "请上传 SRT / LRC 字幕文件"}), 400

        ok, msg = subtitle_processor.check_ffmpeg_available()
        if not ok:
            return jsonify({"success": False, "error": msg}), 400

        session_id = uuid.uuid4().hex
        session_dir = WORK_DIR / f"_subtitle_import_{session_id}"
        session_dir.mkdir(parents=True, exist_ok=True)

        audio_path = session_dir / sanitize_stem(audio_file.filename or "audio")
        audio_path = audio_path.with_suffix(Path(audio_file.filename).suffix or ".wav")
        audio_file.save(str(audio_path))

        # 非 WAV 输入统一先转成 16k 单声道 WAV，切片 / 时长探测都基于这份
        # 转换后的 WAV，避免原始容器格式（mp3/m4a 等）在 ffmpeg -ss 精确
        # 切片时出现的时间戳误差。
        if audio_path.suffix.lower() != ".wav":
            wav_path = session_dir / "source.wav"
            subtitle_processor.extract_audio(str(audio_path), str(wav_path))
        else:
            wav_path = audio_path

        subtitle_bytes = subtitle_file.read()
        subtitle_text = _decode_subtitle_text(subtitle_bytes)
        audio_duration = subtitle_processor.probe_duration_sec(str(wav_path))

        fmt, cues = subtitle_import.parse_subtitle_file(
            subtitle_file.filename, subtitle_text, audio_duration_sec=audio_duration
        )
        if not cues:
            shutil.rmtree(str(session_dir), ignore_errors=True)
            return jsonify({"success": False, "error": f"未能从字幕文件（识别为 {fmt.upper()}）中解析出任何有效条目"}), 400

        split_result = subtitle_import.build_dialogue_boxes(
            str(wav_path), cues, work_dir=str(session_dir), stem_prefix="cue",
            audio_duration_sec=audio_duration,
        )
        if not split_result.get("success"):
            shutil.rmtree(str(session_dir), ignore_errors=True)
            return jsonify({"success": False, "error": split_result.get("error", "字幕切分失败")}), 400

        boxes = split_result["boxes"]
        gap_segments = split_result["gap_segments"]

        # 把切片路径登记到 job 存储里，供下载路由按 session_id + index 校验、
        # 定位到磁盘文件；不复用 JOBS（那是异步任务状态，这里是纯同步的
        # 一次性会话数据）。
        SUBTITLE_IMPORT_SESSIONS[session_id] = {
            "dir": str(session_dir),
            "slices": [b["wav_path"] for b in boxes],
        }

        cues_payload = [
            {"index": i, "text": b["text"], "start": b["start"], "end": b["end"]}
            for i, b in enumerate(boxes)
        ]
        gap_total = sum(g["end"] - g["start"] for g in gap_segments)

        return jsonify({
            "success": True,
            "session_id": session_id,
            "format": fmt,
            "cues": cues_payload,
            "gap_count": len(gap_segments),
            "gap_total_sec": gap_total,
        }), 200

    except Exception as e:
        logger.error(f"字幕导入切分失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/subtitle-import/slice/<session_id>/<int:index>", methods=["GET"])
def subtitle_import_slice(session_id: str, index: int):
    """下载 /api/subtitle-import/split 切出的第 index 个音频片段（WAV）。"""
    session = SUBTITLE_IMPORT_SESSIONS.get(session_id)
    if not session or index < 0 or index >= len(session["slices"]):
        abort(404)
    slice_path = Path(session["slices"][index])
    if not slice_path.exists():
        abort(404)
    directory = str(slice_path.parent)
    return send_from_directory(directory, slice_path.name, mimetype="audio/wav")


@app.route("/api/subtitle-import/cleanup", methods=["POST"])
def subtitle_import_cleanup():
    """前端完成对话框填充后调用，清理该会话的临时切片目录。"""
    try:
        data = request.get_json(force=True, silent=True) or {}
        session_id = (data.get("session_id") or "").strip()
        session = SUBTITLE_IMPORT_SESSIONS.pop(session_id, None) if session_id else None
        if session:
            shutil.rmtree(session["dir"], ignore_errors=True)
        return jsonify({"success": True}), 200
    except Exception as e:
        logger.error(f"字幕导入会话清理失败: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


def run_subtitle_align_job(job_id: str, wav_path: str, cues, language: str,
                            aligner_device, english_word_align: bool,
                            align_pitch_shift_semitones: float, audio_duration_sec: float,
                            processing_mode: str, original_text: str = "",
                            skip_split_every_n: int = 1,
                            ja_disable_katakana: bool = False,
                            cancel_check: Optional[Callable[[], bool]] = None,   # ← 协作式取消：
                                                                                  # 透传给对齐块循环，
                                                                                  # 以及 F0/工程文件
                                                                                  # 生成阶段边界。
                            **project_kwargs):
    """
    单文件"字幕跟读"后台任务：整段音频按字幕时间轴逐句（或按
    skip_split_every_n 合并成块）Qwen3-FA 对齐，产出完整 LAB；"完整处理"
    模式下继续复用 process_project_only 做 F0 提取 + 工程文件生成（与
    其它单文件对齐流程一致，不再另写一套）。
    """
    try:
        set_job(job_id, status="running", started_at=datetime.now().isoformat(),
                progress={"done": 0, "total": len(cues)}, stage="align", stage_status="start")

        def _progress_cb(done, total):
            set_job(job_id, status="running", progress={"done": done, "total": total})

        align_result = subtitle_import.align_subtitle_audio(
            wav_path, cues, language,
            aligner_device=aligner_device,
            english_word_align=english_word_align,
            ja_disable_katakana=ja_disable_katakana,
            align_pitch_shift_semitones=align_pitch_shift_semitones,
            audio_duration_sec=audio_duration_sec,
            progress_cb=_progress_cb,
            skip_split_every_n=skip_split_every_n,
            cancel_check=cancel_check,
        )
        set_job(job_id, stage="align", stage_status="done")

        if align_result.get("stage") == "cancelled":
            set_job(job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                    error=align_result.get("error", "用户已取消"), result=align_result)
            return

        if not align_result.get("success"):
            set_job(job_id, status="failed", finished_at=datetime.now().isoformat(),
                    error=align_result.get("error", "字幕跟读对齐失败"))
            return

        lab_content = align_result["lab_content"]

        if processing_mode != "full":
            # mfa-only 等价模式：只需要 LAB，不生成工程文件
            lab_path = str(Path(wav_path).with_suffix(".lab"))
            Path(lab_path).write_text(lab_content, encoding="utf-8")
            set_job(
                job_id, status="done", finished_at=datetime.now().isoformat(),
                result={
                    "success": True,
                    "lab_content": lab_content,
                    "lab_path": lab_path,
                    "audio_duration": align_result.get("audio_duration"),
                    "warnings": align_result.get("warnings", []),
                    # 【新增】字幕原文（按时间顺序拼接，逐条一行），供前端
                    # "下载TXT文本"按钮使用——字幕跟读模式下前端本身并不
                    # 持有逐条字幕文本（文件直接整份转发给后端解析），必须
                    # 由后端把已经解析好的 subtitle_original_text 一并带回。
                    "subtitle_text": original_text,
                },
            )
            return

        lab_path = str(Path(wav_path).with_suffix(".lab"))
        Path(lab_path).write_text(lab_content, encoding="utf-8")

        if cancel_check and cancel_check():
            set_job(
                job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                error="用户已取消",
                result={"success": False, "error": "用户已取消", "stage": "cancelled",
                        "cancelled_at_stage": "f0_extraction"},
            )
            return

        # language 已经是本函数的顶层形参（对齐阶段就在用），不再从
        # project_kwargs 里取——project_kwargs 若同时携带同名 language，
        # 会在 Thread(kwargs=dict(language=..., **project_kwargs)) 处
        # 冲突（TypeError: dict() got multiple values for keyword
        # argument 'language'），这里统一只用外层这一份，显式转发。
        project_result = pipeline.process_project_only(
            wav_path=wav_path, lab_path=lab_path, midi_path=None,
            language=language, original_text=original_text,
            stage_cb=lambda stage, status: set_job(job_id, stage=stage, stage_status=status),
            cancel_check=cancel_check,
            **project_kwargs,
        )

        # 【重要】process_project_only 的返回值本身不带 lab_content
        # （它是"生成工程文件"，LAB 只是内部中间产物）——其它输入模式
        # （音频跟读/TTS跟读）的"完整处理"结果因此也没有 LAB 标注内容
        # 可看，这是既有的统一行为，不在这里改动。但字幕跟读是一个全新
        # 功能，用户切分/对齐是否准确通常需要直接核对 LAB 才能确认，
        # 所以这里把已经生成好的 lab_content 一并塞进结果，让"完整处理"
        # 模式下前端也能展示"LAB 标注内容"标签页与下载/复制按钮
        # （见 result.labContent 相关的 v-if），不影响其它模式的行为。
        if project_result.get("success"):
            project_result.setdefault("lab_content", lab_content)
            project_result["warnings"] = align_result.get("warnings", [])
            # 同 mfa-only 分支：把字幕原文一并带回，供"完整处理"模式下
            # 的"下载TXT文本"按钮使用。
            project_result["subtitle_text"] = original_text
            set_job(job_id, status="done", finished_at=datetime.now().isoformat(), result=project_result)
        elif project_result.get("stage") == "cancelled":
            project_result.setdefault("lab_content", lab_content)
            project_result["subtitle_text"] = original_text
            set_job(job_id, status="cancelled", finished_at=datetime.now().isoformat(),
                    error=project_result.get("error", "用户已取消"), result=project_result)
        else:
            set_job(job_id, status="failed", finished_at=datetime.now().isoformat(),
                    error=project_result.get("error", "工程文件生成失败"), result=project_result)

    except Exception as e:
        logger.exception("字幕跟读后台任务异常")
        set_job(job_id, status="failed", finished_at=datetime.now().isoformat(), error=str(e))


@app.route("/api/subtitle-import/align", methods=["POST"])
def subtitle_import_align():
    """
    「单文件处理」的"字幕跟读"入口：上传一份完整音频 + 一份 SRT/LRC
    字幕文件，后端按字幕时间轴逐句固定用 Qwen3-ForcedAligner 强制对齐，
    产出覆盖整段音频的 LAB（异步任务，走与其它单文件流程一致的
    /api/pipeline/job/<job_id> 轮询）。

    请求为 multipart/form-data：
      - audio_file       : 完整音频文件（必填）
      - subtitle_file    : .srt 或 .lrc 字幕文件（必填）
      - language          : 语种代码（cmn/eng/jpn/kor/yue 等，默认 cmn）
      - aligner_device     : Qwen3-FA 运行设备（可选，默认 auto）
      - align_pitch_shift_semitones : 对齐辅助移调（半音，可选，默认 0）
      - english_word_align : 英语单词级对齐开关（可选，默认 false）
      - processing_mode    : "full"（默认，继续生成工程文件）或
                              "mfa-only"（仅产出 LAB，不生成工程文件）
      - 其余参数（title/format/bpm/f0_*/word_phoneme_map/dict_source/
        vsqx_singer 等）与 /api/pipeline/project-only 一致，仅在
        processing_mode="full" 时使用。

    "字幕每多少个时间轴跳过分割音频"（合并相邻字幕一起送 Qwen3-FA 对齐，
    减少切分次数）不作为本请求的表单参数，而是读取设置页面保存的全局
    设置项 subtitle_import_skip_split_every_n（见 app_settings.py），
    与其它 Qwen3-FA 调优参数保持一致的"设置页统一管理"方式。
    """
    try:
        audio_file = request.files.get("audio_file")
        subtitle_file = request.files.get("subtitle_file")
        if not audio_file or not audio_file.filename:
            return jsonify({"error": "请上传完整音频文件"}), 400
        if not subtitle_file or not subtitle_file.filename:
            return jsonify({"error": "请上传 SRT / LRC 字幕文件"}), 400

        ok, msg = subtitle_processor.check_ffmpeg_available()
        if not ok:
            return jsonify({"error": msg}), 400

        language = request.form.get("language", "cmn")
        aligner_device = request.form.get("aligner_device", "").strip() or None
        english_word_align = request.form.get("english_word_align", "false").lower() == "true"
        # "关闭英语转片假名"：仅日语（jpn）有意义。
        ja_disable_katakana = (
            language == "jpn"
            and request.form.get("ja_disable_katakana", "false").lower() == "true"
        )
        # word_phoneme_map（"英语单词→音素映射"，把混在文本中的英语单词
        # 写入 SVP/VSQX 的 phonemes 字段）依赖对齐阶段已经把这些英语单词
        # 作为独立单元切分对齐好——这一步正是 english_word_align 在做的事
        # （关闭时，混合文本里的英语单词会被 Qwen3-FA 当成普通文字/拼音
        # 处理，产出类似 "vocaloty"/"tts" 这种把整个英语单词错误吞成一个
        # "音节" 的 LAB，再被当作拼音音素写进工程文件，导致发音错乱）。
        # 因此这里必须和其它路由（TTS跟读 /api/tts/process、音频跟读
        # /api/pipeline/full、/mfa-only、对话批量 /api/dialogue/process）
        # 保持完全一致的联动：只要用户打开了 word_phoneme_map，且（语言
        # 不是日语，或语言是日语但已关闭"英语转片假名"），就自动一并打开
        # english_word_align，不要求用户重复勾选两个开关。
        word_phoneme_map_probe = request.form.get("word_phoneme_map", "false").lower() == "true"
        if word_phoneme_map_probe and (language != "jpn" or ja_disable_katakana):
            english_word_align = True
        align_pitch_shift_semitones = _parse_align_pitch_shift(
            request.form.get("align_pitch_shift_semitones", 0)
        )
        processing_mode = request.form.get("processing_mode", "full")
        if processing_mode not in ("full", "mfa-only"):
            processing_mode = "full"

        # 【重要】build_job_paths 返回的 wav_path 固定以 .wav 结尾（用于最终
        # 产物命名），但这里的原始上传可能是 mp3/m4a 等——不能直接把非 WAV
        # 字节流存进一个 .wav 后缀的文件（后续 ffmpeg -ss 精确切片 / 后端其它
        # 环节都会按 WAV 容器解析，容器与内容不符会解析失败或产出静音）。
        # 因此原始文件按自身真实扩展名单独落盘，非 WAV 一律先用 ffmpeg 转成
        # 16k 单声道 WAV（转换后的路径才是后续切片/时长探测使用的 wav_path），
        # 与 subtitle_processor.py 里"先统一转码"的约定一致。
        stem, wav_path_obj, _ = build_job_paths(audio_file.filename or "subtitle_audio.wav")
        original_ext = Path(audio_file.filename or "").suffix or ".wav"
        original_path = WORK_DIR / f"{stem}_orig{original_ext}"
        audio_file.save(str(original_path))

        if original_ext.lower() == ".wav":
            wav_path = str(wav_path_obj)
            shutil.copy(str(original_path), wav_path)
        else:
            wav_path = str(wav_path_obj)
            subtitle_processor.extract_audio(str(original_path), wav_path)

        subtitle_bytes = subtitle_file.read()
        subtitle_text = _decode_subtitle_text(subtitle_bytes)
        audio_duration = subtitle_processor.probe_duration_sec(wav_path)

        fmt, cues = subtitle_import.parse_subtitle_file(
            subtitle_file.filename, subtitle_text, audio_duration_sec=audio_duration
        )
        if not cues:
            return jsonify({"error": f"未能从字幕文件（识别为 {fmt.upper()}）中解析出任何有效条目"}), 400

        project_kwargs = {}
        if processing_mode == "full":
            output_format = request.form.get("format", "sv")
            project_kwargs = dict(
                project_title=request.form.get("title", "Subtitle Project"),
                output_format=output_format,
                bpm=float(request.form.get("bpm", 120)),
                base_pitch=int(request.form.get("base_pitch", 60)),
                f0_method=request.form.get("f0_method", "dio"),
                f0_device=request.form.get("f0_device", "auto"),
                crepe_model=request.form.get("crepe_model", "full"),
                f0_smooth=request.form.get("f0_smooth", "true").lower() == "true",
                f0_smooth_window=int(request.form.get("f0_smooth_window", 5)),
                use_double_precision=request.form.get("precision", "single").lower() == "double",
                f0_floor=float(request.form.get("f0_floor", 71.0)),
                f0_ceil=float(request.form.get("f0_ceil", 800.0)),
                refine_pitch=request.form.get("auto_note_pitch", "false").lower() == "true",
                export_pitch_line=request.form.get("export_pitch_line", "true").lower() == "true",
                vsqx_pitch_smooth_window=int(request.form.get("vsqx_pitch_smooth_window", 5)),
                word_phoneme_map=request.form.get("word_phoneme_map", "false").lower() == "true",
                dict_source=_normalize_dict_source(request.form.get("dict_source", "default")),
            )
            fill_short_rests, fill_short_rests_max_length = _parse_fill_short_rests(request.form)
            project_kwargs["fill_short_rests"] = fill_short_rests
            project_kwargs["fill_short_rests_max_length"] = fill_short_rests_max_length
            if output_format == "vsqx":
                vsqx_singer, vsqx_singer_id, vsqx_singer_bs = _select_vsqx_singer(language, "full")
                project_kwargs["vsqx_singer"] = request.form.get("vsqx_singer", vsqx_singer)
                project_kwargs["vsqx_singer_id"] = request.form.get("vsqx_singer_id", vsqx_singer_id)
                project_kwargs["vsqx_singer_bs"] = int(request.form.get("vsqx_singer_bs", vsqx_singer_bs))

        job_id = uuid.uuid4().hex
        set_job(job_id, status="queued", created_at=datetime.now().isoformat())

        logger.info(
            f"字幕跟读启动 (format={fmt}, cues={len(cues)}, mode={processing_mode})，"
            f"投递后台任务: {job_id}"
        )

        # 【重要】拼接全部字幕原文（按时间顺序），供 process_project_only 内部
        # 预提取 native_english_words 使用——与"音频跟读"（process_full 把用户
        # 输入的整段 text 转发为 original_text）、"TTS跟读"（同样传 text）保持
        # 一致的判定依据。若不传，_label_is_english_word 会在非英语语言下回退
        # 到词典查询（is_in_english_dict），一旦某条字幕里的英语单词不在词典中，
        # 就会被当成普通拼音/文字处理，被 Qwen3-FA 整体吞成一个"音节"写进 LAB
        # （如 "vocaloty"/"tts"），而不是先按英语单词切分再做 G2P/音素映射——
        # 这正是此前字幕跟读遗漏的一步。
        subtitle_original_text = "\n".join(cue.text for cue in cues if cue.text)

        # "字幕每多少个时间轴跳过分割音频"：全局设置项，仅影响字幕跟读
        # 这一个功能，实时读取（保存设置后下一次任务立即生效）。
        skip_split_every_n = app_settings.get_subtitle_import_skip_split_every_n()

        Thread(
            target=run_subtitle_align_job,
            daemon=True,
            kwargs=dict(
                job_id=job_id, wav_path=wav_path, cues=cues, language=language,
                aligner_device=aligner_device, english_word_align=english_word_align,
                ja_disable_katakana=ja_disable_katakana,
                align_pitch_shift_semitones=align_pitch_shift_semitones,
                audio_duration_sec=audio_duration, processing_mode=processing_mode,
                original_text=subtitle_original_text,
                skip_split_every_n=skip_split_every_n,
                cancel_check=lambda: is_job_cancel_requested(job_id),
                **project_kwargs,
            ),
        ).start()

        return jsonify({"success": True, "job_id": job_id, "status": "queued", "cue_count": len(cues)}), 202

    except Exception as e:
        logger.error(f"字幕跟读启动失败: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


# ═════════════════════════════════════════════════════════════════════
# 命令行等效接口（服务端直接执行，不经过子进程/命令行字符串）
# ═════════════════════════════════════════════════════════════════════
#
# 背景：commandline.py 的 CmdUI 本来是给"真正的命令行调用"用的
# （`python app.py cmd ...` / 打包后被 launcher.py 转发的 `exe cmd ...`，
# 详见 commandline.py 顶部说明和 __main__ 里的分流逻辑）。这里额外开一个
# HTTP 路由复用同一份 CmdUI，让前端也能以"参数是 JSON、结果是 JSON"的
# 方式触发一次同样的操作，跑在当前 mfa_env 里，和网页版 /api/pipeline/*
# 系列路由背后是同一个 pipeline 实例，行为、默认值完全一致。
#
# 与 /api/pipeline/* 系列路由的区别：那一组是"文件上传 + 异步任务轮询"，
# 适合网页交互场景；这里是"服务端已有文件路径 + 同步执行 + 直接返回结果"，
# 更贴近命令行脚本化调用的语义，两者并存、互不替代。

_CMD_ARG_TYPE_HINTS: Dict[str, str] = {
    # 参数名 -> "flag" 表示 argparse 里是 store_true 布尔开关（JSON 里传
    # true/false，转 argv 时只在 true 时追加 --flag，不追加值）；
    # 参数名 -> "positional" 表示 argparse 里是位置参数（没有 --前缀，
    # 例如 dict-import/dict-export 的 name，dict-edit 的 name + action），
    # 转 argv 时不加 "--key"，只追加裸值，且统一放在参数列表最后（位置
    # 参数相对可选参数的位置在 argparse 里本就不敏感，放最后最简单，不会
    # 被误当成某个 --key 的取值）——多个位置参数之间的相对顺序按它们在
    # JSON args 对象里出现的先后决定（Python dict / JSON 对象保留插入
    # 顺序），例如 dict-edit 需要 "name" 排在 "action" 前面，调用方在
    # args 里按 {"name": ..., "action": ..., ...} 的顺序书写即可。
    # 未在此列出的参数一律按"取值型"处理（--key value）。
    "english_word_align": "flag",
    "ja_disable_katakana": "flag",
    "no_smooth": "flag",
    "double_precision": "flag",
    "auto_note_pitch": "flag",
    "export_pitch_line": "flag",
    "no_pitch_line": "flag",
    "word_phoneme_map": "flag",
    "ja_devoiced_phoneme": "flag",
    "fill_short_rests": "flag",
    "full": "flag",
    "no_overwrite": "flag",
    "split_at_sentence_end": "flag",
    "allow_comma_split": "flag",
    "remove_punctuation": "flag",
    "close_vad_gaps": "flag",
    "name": "positional",
    "action": "positional",
}


def _cmd_json_to_argv(operation: str, params: Dict) -> list:
    """
    把 /api/cmd/exec 收到的 {"operation": "mfa-only", "args": {...}} 里的
    args 字典，转成 CmdUI.run_args() 期望的 argv 列表。只做"键名下划线转
    横线、值转字符串、布尔开关/位置参数按 _CMD_ARG_TYPE_HINTS 处理"这类
    通用转换，非法/未知参数交给 argparse 自己在 run_args() 内部报错。

    settings-set 是唯一的例外：命令行版的 --set 是可重复参数（每个
    "--set key=value" 对应要改的一项设置），不是"每个参数名对应一个
    --参数名 value"这种一对一映射，硬套通用转换规则会产出
    "--hf-hub-offline True" 这种 argparse 根本不认识的选项。因此这里
    单独处理：约定 HTTP 请求体用 {"operation": "settings-set",
    "args": {"updates": {"hf_hub_offline": true, "download_mirror": false}}}
    这种嵌套形式，内层 updates 字典的每个键值对展开成一个 "--set key=value"。
    """
    if operation == "settings-set":
        updates = (params or {}).get("updates") or {}
        argv = [operation]
        for key, value in updates.items():
            argv.append("--set")
            argv.append(f"{key}={value}")
        return argv

    argv = [operation]
    positionals = []
    for key, value in (params or {}).items():
        if value is None:
            continue
        kind = _CMD_ARG_TYPE_HINTS.get(key)
        if kind == "flag":
            if bool(value):
                argv.append("--" + str(key).replace("_", "-"))
            continue
        if kind == "positional":
            positionals.append(str(value))
            continue
        argv.append("--" + str(key).replace("_", "-"))
        argv.append(str(value))
    argv.extend(positionals)
    return argv


@app.route("/api/cmd/exec", methods=["POST"])
def cmd_exec():
    """
    命令行等效操作的同步执行入口。

    请求体 JSON:
        {
          "operation": "mfa-only" | "lab" | "f0-only" | "pitch" |
                       "project-only" | "project" | "full" |
                       "subtitle" | "sub" | "asr-subtitle" | "asr" |
                       "subtitle-recognize" | "dialogue-batch" | "dialogue" |
                       "dict-import" | "dict-load" | "dict-list" |
                       "dict-export" | "dict-edit" |
                       "settings-get" | "settings-set",
          "args": { ... 与 commandline.py 对应子命令的 --参数 一一对应，
                     键名用下划线，值直接传 JSON 原生类型 }
        }

    音频/LAB/字幕/MIDI 等文件必须是服务端本地已存在的路径，本接口不接收
    文件上传。返回: commandline.py 各 _cmd_*() 方法产出的同一份结果 dict。
    """
    payload = request.get_json(silent=True) or {}
    operation = str(payload.get("operation", "")).strip()
    if not operation:
        return jsonify({"success": False, "error": "缺少 operation 字段"}), 400

    argv = _cmd_json_to_argv(operation, payload.get("args") or {})
    cmd_ui = commandline.CmdUI(pipeline, select_vsqx_singer=_select_vsqx_singer)

    try:
        result = cmd_ui.run_args(argv)
    except SystemExit:
        return jsonify({
            "success": False,
            "error": f"参数错误（operation={operation}），请检查 args 是否完整/合法",
        }), 400
    except Exception as e:
        logger.error("命令行等效操作异常 (operation=%s): %s", operation, e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500

    status = 200 if result.get("success") else 422
    return jsonify(result), status


def open_browser(host: str, port: int):
    sleep(2)
    webbrowser.open(f"http://{host}:{port}")


def main(host: str = "127.0.0.1", port: int = 5850):
    # 命令提示符窗口显示/隐藏：读取设置页面保存的配置，决定 app.py 自己
    # 这个终端窗口是否隐藏。【2026-08 起】launcher.py 正常启动时用
    # CREATE_NO_WINDOW，本身就没有控制台窗口，这里调用是无操作（返回
    # False，不算错误）；只有直接用 `python app.py` 在真实终端里调试时
    # 才会真的隐藏/显示那个终端窗口。放在最前面调用，若设置为隐藏则连
    # 下面的启动横幅也不会被看到——这是预期行为（用户主动选择了"启动即
    # 隐藏"）。之后用户在设置页面切换该开关时，update_settings() 里还会
    # 对本进程再调用一次，做到无需重启主服务即可立即生效（在有真实控制台
    # 窗口的场景下）。
    try:
        app_settings.apply_console_visibility()
    except Exception as e:
        logger.warning(f"⚠️  设置控制台窗口显示状态失败（不影响服务本身运行）: {e}")

    print(f"\n{'=' * 60}")
    print("🚀 启动 SVS Lab Tools with MFA + PyWORLD")
    print(f"📍 访问地址: http://{host}:{port}")
    print(f"📂 工作目录: {WORK_DIR}")
    print(f"📂 前端目录: {FRONTEND_DIST}")
    print(f"⏹️  按 Ctrl+C 停止服务")
    print(f"{'=' * 60}\n")
    
    # 由 launcher.py 拉起时会注入 SVS_SKIP_AUTO_BROWSER=1：界面已经交给
    # launcher 里的 pywebview 原生窗口负责显示，这里就不再自己弹一个系统
    # 浏览器标签页了，否则每次启动会同时看到"原生窗口 + 浏览器标签页"。
    # 单独用 `python app.py` 调试（不经过 launcher）时不受影响，仍会自动开浏览器。
    if os.environ.get("SVS_SKIP_AUTO_BROWSER") != "1":
        Thread(target=open_browser, args=(host, port), daemon=True).start()
    else:
        logger.info("检测到由 launcher 启动（SVS_SKIP_AUTO_BROWSER=1），跳过自动打开系统浏览器。")
    app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    # 命令行一次性调用模式：`python app.py cmd <operation> ...`（或打包后被
    # launcher.py 转发过来的 `启动器.exe cmd ...`）。判断规则（argv[1] 精确
    # 等于 "cmd"）必须和 launcher.py 里的判断逻辑保持一致。
    if commandline.is_cmd_mode():
        cmd_ui = commandline.CmdUI(pipeline, select_vsqx_singer=_select_vsqx_singer)
        sys.exit(cmd_ui.run(sys.argv))
    else:
        main()

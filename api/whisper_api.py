# This file is called by Uvicorn (or LAUNCHER.bat / Start-WhisperAPI.ps1) to host the Whisper Unchained server.
# It receives audio uploads at /transcribe, runs transcription using Faster-Whisper on CUDA/CPU,
# handles voice commands ('prompt AI' editing and custom triggers via the edit model), logs transcripts,
# and coordinates audio archiving and background noise reduction.
# Inputs: Audio files via multipart/form-data POST to /transcribe (and related endpoints).
# Outputs: JSON response containing transcribed/edited text, confidence scores, and timing metrics.
#
# Reason for edit: Updated to automatically preload and warm up the Ollama edit model
# (qwen2.5:7b-instruct-q4_K_M) on startup in a background thread via api/ollama_warmup.py

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
from typing import Dict, List

# Must run before faster_whisper/ctranslate2 load: lets them find CUDA DLLs
# the installer put in the venv (see api/cuda_paths.py).
try:
    from api.cuda_paths import add_nvidia_dll_dirs
    from api import device_select
    from api import whispercpp_engine
    from api import parakeet_engine
except ImportError:
    from cuda_paths import add_nvidia_dll_dirs
    import device_select
    import whispercpp_engine
    import parakeet_engine
add_nvidia_dll_dirs()

from faster_whisper import WhisperModel  # noqa: E402
import hmac
import os
import threading
import shutil
import socket
import subprocess
import uuid
from urllib.parse import urlparse
import uvicorn
from dotenv import load_dotenv
import re
import requests
import json
import math
import time
import traceback

try:
    from api.ollama_warmup import start_async_ollama_warmup
    from api.fillers import remove_fillers
    from api import cleanup
    from api import edit_commands
    from api import triggers
    from api import custom_triggers
    from api import shortcuts
    from api import secrets_store
except ImportError:
    from ollama_warmup import start_async_ollama_warmup
    from fillers import remove_fillers
    import cleanup
    import edit_commands
    import triggers
    import custom_triggers
    import shortcuts
    import secrets_store


# Load configuration from .env file
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))
# API keys may be stored encrypted (dpapi:...; api/secrets_store.py). Remember
# whether our own key was there but unreadable BEFORE decrypting, so the server
# fails closed instead of running without a key.
_OWN_KEY_UNREADABLE = secrets_store.unreadable(os.getenv("WHISPER_API_KEY", ""))
secrets_store.reveal_environ()

# Configuration
# Empty = large-v3-turbo with an NVIDIA GPU, small.en without (api/device_select.py).
MODEL_SIZE = os.getenv("WHISPER_MODEL_SIZE", "").strip()
# cuda | cpu | auto. Both cuda and auto fall back to the processor when there's
# no working NVIDIA GPU; DEVICE becomes what's really in use once loaded.
DEVICE = os.getenv("WHISPER_DEVICE", "auto").strip().lower() or "auto"
# This PC's Ollama.
OLLAMA_API_URL = os.getenv("OLLAMA_API_URL", "http://127.0.0.1:11434/api/generate")
# Base 'prompt ai' editing can run on a separate machine (e.g. AI_worker2).
# Falls back to the local Ollama if OLLAMA_EDIT_API_URL is not set.
OLLAMA_EDIT_API_URL = os.getenv("OLLAMA_EDIT_API_URL", OLLAMA_API_URL)
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b-instruct-q4_K_M")

# Optional OpenAI-compatible edit backend (e.g. llama.cpp server on ai-worker3).
# When EDIT_LLM_BASE_URL is set, 'prompt ai' edits go to <base>/chat/completions
# instead of Ollama, and the local Ollama warmup is skipped.
EDIT_LLM_BASE_URL = os.getenv("EDIT_LLM_BASE_URL", "").strip().rstrip("/")
EDIT_LLM_MODEL = os.getenv("EDIT_LLM_MODEL", "").strip()
EDIT_LLM_API_KEY = secrets_store.reveal(os.getenv("EDIT_LLM_API_KEY", ""), "EDIT_LLM_API_KEY").strip()
# Reasoning models think by default (~200 tokens, several seconds per edit).
# true sends chat_template_kwargs.enable_thinking=false so it answers directly.
EDIT_LLM_NO_THINK = os.getenv("EDIT_LLM_NO_THINK", "true").strip().lower() in ("1", "true", "yes", "on")
EDIT_LLM_TIMEOUT = float(os.getenv("EDIT_LLM_TIMEOUT_SECONDS", "60"))
# How long to wait for the AI's machine to pick up at all. A machine that is off
# never answers, and without its own short limit every dictation would sit out
# the full timeout above before the plain text was handed over.
EDIT_CONNECT_TIMEOUT = 2.5
# EDIT_BACKEND (Settings > AI Editing) picks explicitly, so the OpenAI-compatible
# URL can stay filled in while Ollama is in use. Older .env files without it:
# a set EDIT_LLM_BASE_URL means OpenAI-compatible, as before.
_EDIT_BACKEND = os.getenv("EDIT_BACKEND", "").strip().lower()
USE_OPENAI_EDIT = bool(EDIT_LLM_BASE_URL) and _EDIT_BACKEND != "ollama"
if _EDIT_BACKEND == "openai" and not EDIT_LLM_BASE_URL:
    print("[API] EDIT_BACKEND=openai but EDIT_LLM_BASE_URL is empty; using Ollama for edits.")
EDIT_MODEL_NAME = EDIT_LLM_MODEL if USE_OPENAI_EDIT else OLLAMA_MODEL
EDIT_ENDPOINT = f"{EDIT_LLM_BASE_URL}/chat/completions" if USE_OPENAI_EDIT else OLLAMA_EDIT_API_URL


def _parse_keep_alive(raw: str):
    """Ollama's keep_alive accepts a number of seconds or a duration string
    ("30m"). A bare "-1" must be sent as a NUMBER; the string "-1" is not a valid
    Go duration and Ollama would reject it."""
    raw = (raw or "").strip()
    try:
        return int(raw)
    except ValueError:
        return raw


# How long Ollama keeps the edit model resident after a request. -1 means "until
# unloaded manually" (`ollama stop <model>`), so only the first request after a
# load pays for it; every later one goes straight to generating. Measured on this
# box with qwen2.5:7b-instruct-q4_K_M: 5.5s cold vs 0.85s warm, ~7.5 GB resident.
OLLAMA_EDIT_KEEP_ALIVE = _parse_keep_alive(os.getenv("OLLAMA_EDIT_KEEP_ALIVE", "-1"))
# Preload + pin the Ollama edit model on every API start (boot and each
# RESTART_INTERVAL_HOURS restart). false = let it load on first use instead.
OLLAMA_EDIT_PRELOAD = os.getenv("OLLAMA_EDIT_PRELOAD", "true").strip().lower() in ("1", "true", "yes", "on")
# Empty = float16 on the GPU, int8 on the processor. float16 needs a GPU
# (CTranslate2 refuses it on CPU), so a CPU load swaps it for int8. The type
# really used is set once the model loads.
COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "").strip()
# Shared model folder (see client/model_catalog.py). Unset = the HF cache of
# whoever runs the server (for the service, LocalSystem's, which the Settings
# model picker can't see). Relative paths are under the repo.
_models_dir = os.getenv("WHISPER_MODELS_DIR", "").strip()
MODELS_DIR = (_models_dir if os.path.isabs(_models_dir) else os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), _models_dir)) if _models_dir else None
TEMP_DIR = os.path.dirname(__file__)
# Direct launches (python api/whisper_api.py) use this; the service gets its
# port from its own command line, which Settings > Save & Restart API rewrites.
API_PORT = int(os.getenv("WHISPER_API_PORT", "5000") or 5000)

# Optional API key (contract: WhisperRemote contracts/01-transcription-api.md §4).
# Empty = no auth, which keeps today's LAN/Tailscale setup working unchanged.
# When set, every route except GET /health needs "Authorization: Bearer <key>".
WHISPER_API_KEY = secrets_store.reveal(os.getenv("WHISPER_API_KEY", ""), "WHISPER_API_KEY").strip()
if _OWN_KEY_UNREADABLE:
    # The .env holds a key encrypted on another PC. Treating it as "no key"
    # would open the server to the whole network, so lock it with a random key
    # nobody has until a new one is saved (Settings > Devices & Apps, or
    # scripts/install_linux.sh on Linux).
    import secrets as _secrets
    WHISPER_API_KEY = _secrets.token_urlsafe(32)
    print("[API] WHISPER_API_KEY can't be decrypted on this PC; every request will be "
          "refused until you set a new key in Settings > Devices & Apps (on Linux: "
          "re-run scripts/install_linux.sh).")
# The key can stay saved while not required (Settings > Devices & Apps switch), so devices
# that have it keep working and other programs can use the server without one.
API_KEY_REQUIRED = os.getenv("WHISPER_API_KEY_REQUIRED", "true").strip().lower() \
    not in ("0", "false", "no", "off")


def _auth_on() -> bool:
    return bool(WHISPER_API_KEY) and API_KEY_REQUIRED
# OpenAI's own limit is 25 MB; we allow more for long file transcriptions.
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
API_VERSION = 1
# Strip standalone "um"/"uh" sounds from dictation (api/fillers.py). Off by
# default: a filter must never risk deleting real words. Every removal is
# logged as a FILL line in transcripts.log so it can be audited.
REMOVE_FILLERS = os.getenv("REMOVE_FILLERS", "false").strip().lower() in ("1", "true", "yes", "on")
# Dictation cleanup (api/cleanup.py, contract 02-cleanup.md): one LLM pass on
# the edit backend. Off unless CLEANUP_ALWAYS=true or a request asks for
# processing=clean. CLEANUP_* style values are this server's defaults; a request
# can override each one.
CLEANUP_ALWAYS = os.getenv("CLEANUP_ALWAYS", "false").strip().lower() in ("1", "true", "yes", "on")
CLEANUP_STYLE, _cleanup_err = cleanup.normalize_style({
    "punctuation": os.getenv("CLEANUP_PUNCTUATION", ""),
    "rewrite": os.getenv("CLEANUP_REWRITE", ""),
    "shorten": os.getenv("CLEANUP_SHORTEN", ""),
    "tone": os.getenv("CLEANUP_TONE", ""),
    "emoji": "on" if os.getenv("CLEANUP_EMOJI", "false").strip().lower() in ("1", "true", "yes", "on") else "off",
})
if _cleanup_err:
    print(f"[API] .env cleanup setting ignored ({_cleanup_err}); using defaults.")
    CLEANUP_STYLE = dict(cleanup.DEFAULTS)

# Per-segment confidence gates. faster-whisper already returns these scores on
# every Segment; we just drop the ones the model itself distrusts. Values mirror
# OpenAI Whisper's own silence/degenerate-output defaults. Tunable via .env.
# The silence gate deliberately requires BOTH a high no-speech probability AND a
# low decode confidence, so a genuine quiet word (which carries real audio) is
# never cut -- only model-invented filler over true silence.
NO_SPEECH_THRESHOLD = float(os.getenv("NO_SPEECH_THRESHOLD", 0.6))
LOGPROB_THRESHOLD = float(os.getenv("LOGPROB_THRESHOLD", -1.0))
COMPRESSION_RATIO_THRESHOLD = float(os.getenv("COMPRESSION_RATIO_THRESHOLD", 2.4))
# Log every raw+final transcript to transcripts.log to build a real corpus of
# your own speech (trigger-catch coverage, hallucinations, edit results).
# Off unless the user opts in (Settings > Audio Corpus): it keeps every dictation.
LOG_TRANSCRIPTS = os.getenv("LOG_TRANSCRIPTS", "false").lower() in ("1", "true", "yes")

# --- Rolling audio corpus ---------------------------------------------------
# transcripts.log records what the model HEARD but the audio was deleted on every
# request, so a model comparison could never be re-run against real speech -- the
# first 762 clips are gone. Keep the last N source clips (the original upload, not
# the denoised copy: an A/B needs the same input the current model got) so
# distil-large-v3.5 / large-v3-turbo / parakeet can be scored on actual dictation
# instead of synthetic audio. Bounded by count, so it cannot grow forever.
# Filenames carry the timestamp, clip duration and wlogp, which makes the hard
# clips greppable: `ls audio_corpus | grep wlogp-0.2` finds the low-confidence ones.
# Anything moved into audio_corpus/keep/ is NEVER pruned -- that is where the
# outdoor / crowd / restaurant recordings go once you spot a good one.
# Off unless the user opts in, like the transcript log.
KEEP_AUDIO = os.getenv("KEEP_AUDIO", "false").lower() in ("1", "true", "yes")
KEEP_AUDIO_MAX = int(os.getenv("KEEP_AUDIO_MAX", 100))
AUDIO_CORPUS_DIR = os.path.join(TEMP_DIR, "audio_corpus")
AUDIO_KEEP_DIR = os.path.join(AUDIO_CORPUS_DIR, "keep")
AUDIO_HARD_DIR = os.path.join(AUDIO_CORPUS_DIR, "hard")
# Say one of these while dictating and the clip is filed permanently in keep/,
# named with the phrase, so a condition can be labelled by voice in the moment
# ("loud in here" in a restaurant) and grepped for later. The matched phrase is
# the label -- add a category by adding a phrase, no code change. Kept out of the
# 'prompt ai' trigger family on purpose: those rewrite the text, these only file
# the audio and leave the transcript alone.
CORPUS_TAG_TRIGGERS = [
    p.strip() for p in os.getenv(
        "CORPUS_TAG_TRIGGERS",
        "tag this clip,loud in here,restaurant test,outdoor test,crowd test,loud",
    ).split(",") if p.strip()
]
# Auto-pin clips the decoder struggled on into hard/, since the conditions worth
# collecting are exactly the ones where a spoken trigger is most likely to be
# misheard. -0.25 is the 5th percentile of 414 real logged clips (median -0.128,
# p10 -0.199, worst -0.701) -- roughly 1 clip in 20, so hard/ fills slowly.
KEEP_AUDIO_PIN_BELOW = float(os.getenv("KEEP_AUDIO_PIN_BELOW", -0.25))
KEEP_AUDIO_HARD_MAX = int(os.getenv("KEEP_AUDIO_HARD_MAX", 50))
# ...but wlogp is not a difficulty signal on its own: it rises with utterance
# length. Over the 54 clips logged 2026-08-06 corr(duration, wlogp) was +0.55 and
# the bucket means climbed monotonically -- -0.317 under 5s, -0.242 at 5-15s,
# -0.198 at 15-30s, -0.175 over 30s. Pinning the raw value therefore fills hard/
# with clips that are merely SHORT: 19 of the 21 auto-pinned that night were,
# while the genuinely adversarial ones (moving car, music over bluetooth, FM
# radio, mixed mic distance) averaged -0.169 -- BETTER than quiet dictation --
# and were never collected at all. A corpus of short clips is the one thing a
# noise A/B cannot use.
# So restate each clip's score as if it were REF_DUR seconds long before
# comparing it to the threshold. The slope is ~0.05 wlogp per natural-log unit
# of duration, measured off those same buckets. A 3s clip is then graded against
# short-clip expectations and a 45s clip against long-clip ones.
KEEP_AUDIO_PIN_REF_DUR = float(os.getenv("KEEP_AUDIO_PIN_REF_DUR", 15.0))
KEEP_AUDIO_PIN_DUR_SLOPE = float(os.getenv("KEEP_AUDIO_PIN_DUR_SLOPE", 0.05))

# --- Optional background-noise denoise (experimental) -----------------------
# When enabled, each clip is ALSO run through DeepFilterNet -- a standalone,
# self-contained CLI (no torch, no extra Python deps, model baked in) -- and
# transcribed a second time. Whichever pass the decoder is more confident about
# (higher duration-weighted avg_logprob) is the one returned. Keeping the better
# of the two means denoise can only ever help: if it scrubbed a real word, that
# pass scores lower and the raw pass wins. Off by default; costs one extra
# ~0.7s denoise + one extra decode per clip when on. Targets near-field-in-noise
# (a phone call / voice memo held close in a loud room), NOT far-field competing
# speech (a phone flat on a table), which no denoiser can separate.
DENOISE_ENABLED = os.getenv("DENOISE_ENABLED", "false").lower() in ("1", "true", "yes")
# Path to the deep-filter binary: DENOISE_BIN if set, else the release binary
# dropped into api/bin/ (deep-filter.exe on Windows, deep-filter elsewhere),
# else one on PATH. Keeps the server free of Windows-only assumptions (Docker).
def _default_denoise_bin() -> str:
    name = "deep-filter.exe" if os.name == "nt" else "deep-filter"
    bundled = os.path.join(os.path.dirname(__file__), "bin", name)
    if os.path.exists(bundled):
        return bundled
    return shutil.which("deep-filter") or bundled


DENOISE_BIN = os.getenv("DENOISE_BIN", "").strip() or _default_denoise_bin()
# deep-filter -a: attenuation limit in dB. 100 = full noise reduction; lower is
# gentler (mixes some original signal back in). Full strength is safe here since
# we keep the higher-confidence pass, but it is exposed for tuning.
DENOISE_ATTEN_LIMIT_DB = os.getenv("DENOISE_ATTEN_LIMIT_DB", "100")
# Denoise subprocess timeout, as a multiple of the clip's own duration plus a
# fixed floor for model load. deep-filter runs ~10x realtime on an idle box, but
# this machine also serves Ollama, so under CPU contention a long clip could blow
# through the old flat 60s cap. Scaling with duration means a 4-minute clip gets
# 4 minutes of headroom and only a genuinely hung process trips it. (This was a
# suspect for the first trial's 39% silent-failure rate, but the actual cause
# turned out to be non-WAV input -- see _denoise_wav. Kept as cheap insurance.)
DENOISE_TIMEOUT_FLOOR_SEC = float(os.getenv("DENOISE_TIMEOUT_FLOOR_SEC", 60))
DENOISE_TIMEOUT_RATIO = float(os.getenv("DENOISE_TIMEOUT_RATIO", 1.0))


def _port_already_serving(host: str = "127.0.0.1", port: int = API_PORT) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


# Single-instance guard for direct launches (python api/whisper_api.py,
# LAUNCHER.bat). If something already serves the port, this is a duplicate:
# refuse to start so we never squat the port with a second, possibly stale,
# instance -- the exact failure that let an old manual run shadow the service.
# The NSSM service starts via `uvicorn api.whisper_api:app`, so __name__ is not
# "__main__" there and this guard is skipped (uvicorn owns the bind). Runs before
# the model load so a duplicate exits instantly without touching the GPU.
if __name__ == "__main__" and _port_already_serving():
    print(
        f"[API] Port {API_PORT} is already serving; another instance (likely the "
        "Whisper Unchained service) is running. Not starting a duplicate."
    )
    raise SystemExit(1)

app = FastAPI(title="Whisper Unchained")


class OpenAIError(Exception):
    """An error returned in OpenAI's shape: {"error": {message, type, code}}."""

    def __init__(self, status: int, code: str, message: str,
                 err_type: str = "invalid_request_error", headers: dict = None):
        self.status, self.code, self.message = status, code, message
        self.err_type, self.headers = err_type, headers


def _openai_error_response(err: OpenAIError) -> JSONResponse:
    return JSONResponse(
        status_code=err.status,
        content={"error": {"message": err.message, "type": err.err_type, "code": err.code}},
        headers=err.headers,
    )


@app.exception_handler(OpenAIError)
async def _handle_openai_error(request: Request, err: OpenAIError):
    return _openai_error_response(err)


# /health stays open so the phone can tell "PC unreachable" from "wrong key".
_AUTH_EXEMPT_PATHS = {"/health"}


# Browsers add an Origin header to requests a web page makes. None of our
# clients is a web page, so any such request is a site trying to use the server
# behind the user's back (a page can POST to http://127.0.0.1:5000 without
# reading the answer). ALLOWED_ORIGINS (comma-separated) lets a trusted web UI in.
ALLOWED_ORIGINS = {o.strip().rstrip("/") for o in os.getenv("ALLOWED_ORIGINS", "").split(",")
                   if o.strip()}


@app.middleware("http")
async def _require_api_key(request: Request, call_next):
    # Refuse oversized uploads before the body is read: the framework would
    # otherwise take in (and spool to disk) the whole thing first. _save_upload
    # still counts the bytes, for clients that send no Content-Length.
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_UPLOAD_BYTES + 1024 * 1024:   # + room for the form fields
        return _openai_error_response(OpenAIError(
            413, "file_too_large", "Audio file is larger than 100 MB."))
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") not in ALLOWED_ORIGINS:
        return _openai_error_response(OpenAIError(
            403, "origin_not_allowed", "Requests from web pages aren't accepted."))
    if _auth_on() and request.url.path not in _AUTH_EXEMPT_PATHS:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        # compare_digest: constant time, so the key can't be guessed byte by byte.
        if scheme.lower() != "bearer" or not hmac.compare_digest(
                token.strip().encode(), WHISPER_API_KEY.encode()):
            return _openai_error_response(OpenAIError(
                401, "invalid_api_key", "Invalid or missing API key."))
    return await call_next(request)


def _has_valid_key(request: Request) -> bool:
    """True when the request carries this server's key (same check as above)."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return bool(WHISPER_API_KEY) and scheme.lower() == "bearer" and hmac.compare_digest(
        token.strip().encode(), WHISPER_API_KEY.encode())

# Load model globally (Always Hot). On the NVIDIA GPU when one works, else on
# the processor with int8 -- never left with no model just because CUDA is
# missing or broken (AMD/Intel/no-GPU PCs). DEVICE_INFO says what happened and
# why (shown in /health).
#
# WHISPER_ENGINE=whisper.cpp (optional) runs whisper.cpp instead, which also
# works on AMD and Intel graphics through Vulkan (api/whispercpp_engine.py).
# Unset or empty = faster-whisper, exactly as before.
# WHISPER_ENGINE=parakeet (optional) runs NVIDIA's Parakeet on the processor
# (api/parakeet_engine.py): fast with no graphics card at all.
ENGINE = parakeet_engine.engine_name(os.getenv("WHISPER_ENGINE"), log=print)
if ENGINE == parakeet_engine.ENGINE_PARAKEET:
    model, DEVICE_INFO = parakeet_engine.load_from_env(
        os.environ, os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        models_dir=MODELS_DIR,
        threads=device_select.cpu_threads(os.getenv("WHISPER_CPU_THREADS")))
elif ENGINE == whispercpp_engine.ENGINE_WHISPER_CPP:
    model, DEVICE_INFO = whispercpp_engine.load_from_env(
        os.environ, os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        models_dir=MODELS_DIR,
        threads=device_select.cpu_threads(os.getenv("WHISPER_CPU_THREADS")))
else:
    model, DEVICE_INFO = device_select.load_whisper(
        WhisperModel, MODEL_SIZE, DEVICE, COMPUTE_TYPE, download_root=MODELS_DIR,
        threads_env=os.getenv("WHISPER_CPU_THREADS"))
MODEL_SIZE = DEVICE_INFO["model"]
DEVICE = DEVICE_INFO["device"] or DEVICE
COMPUTE_TYPE = DEVICE_INFO["compute_type"] or COMPUTE_TYPE


def load_config():
    config_path = os.path.join(TEMP_DIR, "processing_config.json")
    example_path = os.path.join(TEMP_DIR, "processing_config.example.json")

    config = {
        "vocabulary": [],
        "name_corrections": {"Leslie": "Lesley", "Emma": "Ame"},
        "trigger_patterns": [
            # 'prompt' + up to two non-letters + 'a' + up to two non-letters + 'i',
            # with 'i' optionally spelled out phonetically as 'eye'. Case-insensitive
            # (the caller passes re.IGNORECASE). Absorbs every way Whisper renders the
            # spoken trigger -- "prompt ai", "A.I.", "A-I", "a eye", "A. Eye",
            # "promptai" -- while the trailing word boundary keeps "prompt a idea" /
            # "prompt a image" from firing on the 'i' inside the next word.
            "prompt[^a-zA-Z]{0,2}a[^a-zA-Z]{0,2}(?:eye|i)",
            "prompte[\\s.,\\-]*i\\.?",
            "end\\s*prompt",
        ],
    }

    for path in [config_path, example_path]:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    config.update(loaded)
                    return config
            except Exception as e:
                print(f"[API] Error loading config from {path}: {e}")

    return config


CONFIG = load_config()


def _build_hotwords(config: dict):
    """Words to bias Whisper's decoder toward: the configured vocabulary plus
    every name-like correction target, so Whisper spells them right up front and
    the regex corrections are only a backstop. Shortcut targets (a number, a
    link, a sentence) aren't hints: see shortcuts.py. Whisper caps the prompt at
    ~223 tokens and silently truncates past that, so keep the list short."""
    words = list(config.get("vocabulary", [])) + \
        shortcuts.spelling_hints(config.get("name_corrections", {}))
    unique = list(dict.fromkeys(w.strip() for w in words if w and w.strip()))
    return ", ".join(unique) or None


HOTWORDS = _build_hotwords(CONFIG)
print(f"[API] Whisper hotwords: {HOTWORDS}")

# Word lists change at runtime: the Settings window saves processing_config.json
# and the phone adds words via POST /v1/vocabulary. Reload when the file's
# modified time changes, so neither needs a server restart.
_CONFIG_PATH = os.path.join(TEMP_DIR, "processing_config.json")
_config_lock = threading.Lock()


def _config_mtime():
    try:
        return os.path.getmtime(_CONFIG_PATH)
    except OSError:
        return None


_config_seen_mtime = _config_mtime()


def _reload_config_if_changed() -> None:
    global CONFIG, HOTWORDS, _config_seen_mtime
    mtime = _config_mtime()
    if mtime == _config_seen_mtime:
        return
    with _config_lock:
        CONFIG = load_config()
        HOTWORDS = _build_hotwords(CONFIG)
        _config_seen_mtime = mtime
    print(f"[API] Word lists reloaded. Hotwords: {HOTWORDS}")


def _fastlog(msg: str) -> None:
    # NSSM does not capture stdout, so write fast-path diagnostics to a file we
    # can actually read when a trigger fires but editing misbehaves.
    try:
        with open(os.path.join(TEMP_DIR, "fastpath.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


# Reason for edit: Automatically preload and keep Ollama edit model in VRAM on startup
_warmup_started = False


def trigger_ollama_warmup():
    global _warmup_started
    if _warmup_started:
        return
    _warmup_started = True
    if not OLLAMA_EDIT_PRELOAD:
        _fastlog("[Warmup] OLLAMA_EDIT_PRELOAD=false; skipping Ollama preload.")
        return
    if USE_OPENAI_EDIT:
        # Remote server keeps its own model loaded; don't pin a local Ollama
        # model in VRAM that nothing will use.
        _fastlog(f"[Warmup] Edit backend is {EDIT_ENDPOINT} ({EDIT_MODEL_NAME}); skipping Ollama preload.")
        return
    try:
        start_async_ollama_warmup(
            api_url=OLLAMA_EDIT_API_URL,
            model=OLLAMA_MODEL,
            keep_alive=OLLAMA_EDIT_KEEP_ALIVE,
            logger_fn=_fastlog,
        )
    except Exception as e:
        print(f"[API] Error initiating Ollama warmup: {e}")
        _fastlog(f"[Warmup] Error initiating Ollama warmup: {e}")


@app.on_event("startup")
def on_startup():
    trigger_ollama_warmup()


# Trigger warmup in background as soon as module loads so model weights begin loading immediately
trigger_ollama_warmup()



def strip_think(text: str) -> str:
    # Reasoning models (e.g. qwythos) emit a <think>...</think> block; the real
    # reply is whatever follows the last </think>. Sometimes only the closing tag
    # is present. Keep just the final answer so we never paste the reasoning.
    if "</think>" in text:
        return text.rsplit("</think>", 1)[1].strip()
    if "<think>" in text:
        return text.split("<think>", 1)[0].strip()
    return text


def _segment_is_reliable(seg) -> bool:
    """Return False for segments the model itself flags as junk.

    Two gates, both from scores faster-whisper already returns:
      1. Silence filler: no_speech_prob high AND avg_logprob low -- the model
         thinks this window is silence and isn't confident in the words. This
         is the exact signature of the "Thank you." / "I don't know." filler
         Whisper emits over a long pause. Requiring BOTH conditions keeps a
         real, quietly-spoken word (which has audio behind it, so a low
         no_speech_prob) from being dropped.
      2. Decode loop: compression_ratio above threshold means the text is so
         repetitive it compresses hard ("I'm I'm I'm I'm..."), i.e. the decoder
         got stuck. Normal speech stays well under 2.4.
    """
    if seg.no_speech_prob > NO_SPEECH_THRESHOLD and seg.avg_logprob < LOGPROB_THRESHOLD:
        return False
    if seg.compression_ratio > COMPRESSION_RATIO_THRESHOLD:
        return False
    return True


def _is_hint_echo(seg, hotwords: str, audio_duration: float) -> bool:
    """True when a segment is Whisper reading the hotword list back instead of
    hearing speech. A faint noise after the last word (stop beep, key release)
    decodes as "Ollama, Lesley, Ame, Sara, Lesley, Ame, ..." (the hint list,
    looped); seen in 7 dictations up to 2026-11-10.

    Every word must be a hotword, AND at least one sign it isn't speech:
      - it ends past the end of the audio (35.4-65.3 s on a 36.5 s clip);
      - it's faster than anyone talks (10 words in 0.1 s on another clip);
      - one hotword repeats 3+ times (the list looping).
    So someone who really says "Lesley and Sara" or "Sara, Sara!" keeps it.
    """
    if not hotwords:
        return False
    hint_words = {w.lower() for w in re.findall(r"[\w']+", hotwords)}
    said = [w.lower() for w in re.findall(r"[\w']+", seg.text)]
    if not said or not all(w in hint_words for w in said):
        return False
    past_end = seg.end > audio_duration + 0.5
    too_fast = len(said) / max(seg.end - seg.start, 0.01) > 8
    looping = max(said.count(w) for w in set(said)) >= 3
    return past_end or too_fast or looping


def _confidence_summary(segments: list) -> dict:
    """Collapse a list of segments into one comparable confidence score.

    faster-whisper reports avg_logprob per segment (higher = more confident,
    typically ~-0.15 on clean near-field speech, dipping past ~-0.7 as noise
    degrades the decode). We weight by segment duration so a long clip and a
    short one compare fairly, and also surface the single worst segment and the
    mean no-speech probability. This is the score the adaptive dual-pass will
    compare between the raw and denoised passes; logging it now, before that
    feature exists, is how we discover where the quiet-room vs. noisy cutoff
    actually falls on real speech instead of guessing.
    """
    if not segments:
        return {"wlogp": 0.0, "minlogp": 0.0, "mean_nsp": 0.0, "n": 0}
    total_dur = 0.0
    weighted = 0.0
    for s in segments:
        dur = max(s.end - s.start, 1e-3)
        weighted += s.avg_logprob * dur
        total_dur += dur
    return {
        "wlogp": weighted / total_dur if total_dur else 0.0,
        "minlogp": min(s.avg_logprob for s in segments),
        "mean_nsp": sum(s.no_speech_prob for s in segments) / len(segments),
        "n": len(segments),
    }


def _log_transcript(raw_text: str, final_text: str, info, kept: list, dropped: list,
                    denoise: str = None, audio: str = "", fillers: list = None) -> None:
    """Append one record per transcription to transcripts.log for corpus building.

    Logs the raw Whisper output, the final post-processed text (so trigger/edit
    effects are visible), a per-clip confidence summary (so we can see the real
    distribution of decode confidence on actual speech), an optional denoise
    comparison line (raw vs. denoised confidence and which pass won), and any
    segments the confidence gate removed with their scores (so the thresholds
    can be audited and tuned). Best-effort; never raises.
    """
    if not LOG_TRANSCRIPTS:
        return
    try:
        path = os.path.join(TEMP_DIR, "transcripts.log")
        with open(path, "a", encoding="utf-8") as f:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            f.write(
                f"--- {ts} | lang={info.language} dur={info.duration:.1f}s "
                f"dropped={len(dropped)} ---\n"
            )
            c = _confidence_summary(kept)
            f.write(
                f"CONF : wlogp={c['wlogp']:.3f} minlogp={c['minlogp']:.3f} "
                f"mean_nsp={c['mean_nsp']:.2f} segs={c['n']}\n"
            )
            if denoise:
                f.write(f"DN   : {denoise}\n")
            # The bridge from text back to audio. Without it the log and the
            # corpus are two unrelated piles: you can grep a phrase you remember
            # saying, but never get to the recording of it.
            if audio:
                f.write(f"AUDIO: {audio}\n")
            f.write(f"RAW  : {raw_text!r}\n")
            if final_text != raw_text:
                f.write(f"FINAL: {final_text!r}\n")
            if fillers:
                f.write(f"FILL : removed {', '.join(fillers)}\n")
            for d in dropped:
                f.write(
                    f"DROP : nsp={d.no_speech_prob:.2f} logp={d.avg_logprob:.2f} "
                    f"cr={d.compression_ratio:.2f} {d.text.strip()!r}\n"
                )
    except Exception:
        pass


def _spoken_tag(text: str) -> str:
    """Return a filename-safe slug for the first CORPUS_TAG phrase heard, else "".

    Lets a clip label itself out loud: say "loud in here" while dictating in a
    restaurant and the clip lands in keep/ named with that tag, so months later
    `ls keep | grep loud-in-here` finds every one. The matched phrase IS the
    label, so adding a new category is just adding a phrase to the .env list --
    no code change.

    The phrase is deliberately NOT stripped from the transcript. Removing words
    the model actually heard is the one thing this pipeline refuses to do; a
    stray tag in the text is a far smaller cost than a filter that can eat real
    dictation.
    """
    for phrase in CORPUS_TAG_TRIGGERS:
        if re.search(r"\b" + re.escape(phrase) + r"\b", text, flags=re.IGNORECASE):
            return re.sub(r"[^a-z0-9]+", "-", phrase.lower()).strip("-")
    return ""


def _length_adjusted_wlogp(wlogp: float, duration: float) -> float:
    """Restate wlogp as if the clip had been KEEP_AUDIO_PIN_REF_DUR seconds long.

    Expected confidence rises with length (~KEEP_AUDIO_PIN_DUR_SLOPE per
    natural-log unit of duration), so comparing a 2s clip and a 45s clip against
    one fixed threshold compares them against different implicit standards.
    Subtracting the length term removes that, leaving a number that means the
    same thing at every duration.

    Short clips are graded up and long clips down, which is the intended effect
    in both directions: -0.30 on a 2s fragment is ordinary, while -0.30 across
    45s of continuous speech is genuinely unusual and worth keeping.

    Setting KEEP_AUDIO_PIN_DUR_SLOPE=0 restores the old raw-wlogp behaviour.
    """
    if wlogp == 0.0 or duration <= 0 or KEEP_AUDIO_PIN_DUR_SLOPE == 0:
        return wlogp
    return wlogp - KEEP_AUDIO_PIN_DUR_SLOPE * math.log(
        duration / KEEP_AUDIO_PIN_REF_DUR
    )


def _prune_dir(path: str, cap: int) -> None:
    """Trim a corpus folder to its newest `cap` files. Subfolders are never touched."""
    clips = sorted(f for f in os.listdir(path) if os.path.isfile(os.path.join(path, f)))
    for stale in clips[:max(0, len(clips) - cap)]:
        try:
            os.remove(os.path.join(path, stale))
        except OSError:
            pass


def _archive_audio(src_path: str, orig_name: str, info, conf: dict,
                   raw_text: str = "") -> str:
    """File one source clip into the corpus and return its path relative to it.

    Archives the ORIGINAL upload, never the denoised copy -- a model A/B has to
    replay the same bytes the current model was given. The original extension is
    preserved because the client does not always send WAV (the Android path sends
    a compressed container), and re-testing has to reproduce that exact input.

    Three destinations, by intent:
      keep/  -- a CORPUS_TAG phrase was spoken. Deliberate, so it is permanent
                and never pruned. This is also the folder you drag clips into
                by hand.
      hard/  -- length-adjusted wlogp at or below KEEP_AUDIO_PIN_BELOW (see
                _length_adjusted_wlogp: raw wlogp would pin short clips, not
                difficult ones), i.e. the decoder
                struggled. Auto-detected rather than chosen, so it is capped
                (KEEP_AUDIO_HARD_MAX) and cannot grow forever. Catches the
                noisy clips a spoken trigger would miss -- in the exact
                conditions worth capturing, the trigger word is the thing most
                likely to be misheard, so confidence is the more reliable
                signal.
      root   -- everything else, rolling window of KEEP_AUDIO_MAX.

    The name encodes timestamp, duration, confidence and tag:
        20260805-160331_dur65.2s_wlogp-0.138_tag-loud-in-here_a1b2c3d4.wav
    The timestamp prefix sorts chronologically as plain text, which is what the
    prune relies on -- mtime would be rewritten by a file copy or a sync tool
    and silently reorder the corpus.

    Best-effort: an archiving failure must never fail a transcription.
    """
    if not KEEP_AUDIO:
        return ""
    try:
        for d in (AUDIO_CORPUS_DIR, AUDIO_KEEP_DIR, AUDIO_HARD_DIR):
            os.makedirs(d, exist_ok=True)

        tag = _spoken_tag(raw_text)
        wlogp = conf.get("wlogp", 0.0)
        duration = getattr(info, "duration", 0.0)
        # wlogp == 0.0 is _confidence_summary's empty sentinel (no kept segments),
        # not a perfect decode -- it must not read as "confident" and skip the pin.
        # It is also checked BEFORE the length adjustment: an empty transcript is a
        # real failure at any duration, and the 2.4s silent-failure clip on
        # 2026-08-06 is exactly the case that must never be normalised away.
        is_hard = (
            wlogp == 0.0
            or _length_adjusted_wlogp(wlogp, duration) <= KEEP_AUDIO_PIN_BELOW
        )

        if tag:
            dest, cap, sub = AUDIO_KEEP_DIR, None, "keep"
        elif is_hard:
            dest, cap, sub = AUDIO_HARD_DIR, KEEP_AUDIO_HARD_MAX, "hard"
        else:
            dest, cap, sub = AUDIO_CORPUS_DIR, KEEP_AUDIO_MAX, ""

        name = (
            f"{time.strftime('%Y%m%d-%H%M%S')}"
            f"_dur{duration:.1f}s"
            f"_wlogp{wlogp:.3f}"
            + (f"_tag-{tag}" if tag else "")
            + f"_{uuid.uuid4().hex[:8]}{os.path.splitext(orig_name)[1] or '.wav'}"
        )
        shutil.copy2(src_path, os.path.join(dest, name))
        if cap is not None:
            _prune_dir(dest, cap)
        return f"{sub}/{name}" if sub else name
    except Exception as e:
        print(f"[API] Audio archive failed (transcription unaffected): {e}")
        return ""


def _is_riff_wave(path: str) -> bool:
    """True if the file's own bytes are a RIFF/WAVE container.

    Checked by content, not extension: deep-filter sniffs content too (WAV bytes
    named .m4a denoise fine), so the extension tells us nothing useful.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(12)
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    except Exception:
        return False


def _transcode_to_wav(src_path: str, dst_path: str, rate: int = 48000):
    """Decode any audio container to mono 16-bit WAV at `rate`. (ok, reason).

    Uses PyAV, which faster-whisper already depends on and already has loaded --
    so this adds no dependency and no new binary. 48k is DeepFilterNet's native
    rate, so it does no resampling of its own. Imported locally so a broken or
    missing av can only ever disable denoise, never take down the API at import.
    """
    try:
        import av
        import numpy as np
        import wave as wave_mod

        chunks = []
        with av.open(src_path) as container:
            if not container.streams.audio:
                return False, "no audio stream in file"
            resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
            for frame in container.decode(container.streams.audio[0]):
                for out in resampler.resample(frame):
                    chunks.append(out.to_ndarray())
            # Flush whatever the resampler is still holding.
            try:
                for out in resampler.resample(None):
                    chunks.append(out.to_ndarray())
            except Exception:
                pass

        if not chunks:
            return False, "decoded to zero audio frames"

        data = np.concatenate(chunks, axis=1)[0].astype("<i2")
        with wave_mod.open(dst_path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(data.tobytes())
        return True, None
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _denoise_wav(src_path: str, file_id: str, duration: float = 0.0):
    """Run DeepFilterNet on src_path. Returns (out_path, failure_reason).

    Exactly one of the two is None. Best-effort: any failure (missing binary,
    non-zero exit, panic, timeout, missing output) yields (None, reason) so the
    caller falls back to the raw audio -- an absent binary is a no-op, never a
    broken transcription. deep-filter writes <out_dir>/<basename>, so we give it
    a per-request out dir to avoid collisions between concurrent transcriptions.

    The reason string is surfaced into transcripts.log rather than only printed.
    The first trial logged a flat "denoise pass unavailable" for 39% of clips
    with the real cause going to a service stdout nobody reads, which made the
    failure undiagnosable after the fact -- and deep-filter is perfectly
    informative when asked (it reports e.g. a hound WAV parse error, or panics
    with 'TooWide' on 32-bit PCM). Costs nothing to keep.
    """
    if not os.path.exists(DENOISE_BIN):
        return None, f"binary not found at {DENOISE_BIN}"

    out_dir = os.path.join(TEMP_DIR, f"{file_id}_dn")
    # Scale the cap with clip length; see DENOISE_TIMEOUT_* above.
    timeout = DENOISE_TIMEOUT_FLOOR_SEC + DENOISE_TIMEOUT_RATIO * max(duration, 0.0)
    started = time.time()
    pre_path = None
    try:
        # deep-filter's WAV reader (hound) accepts nothing else, so a compressed
        # upload dies instantly with "Ill-formed WAVE file: no RIFF tag found".
        # Whisper decodes those happily via PyAV, so transcription looked fine
        # while the denoise pass silently never ran -- which is what the Android
        # app hit on every single clip during the first trial. Normalise first.
        feed_path = src_path
        if not _is_riff_wave(src_path):
            pre_path = os.path.join(TEMP_DIR, f"{file_id}_pre.wav")
            ok, err = _transcode_to_wav(src_path, pre_path)
            if not ok:
                shutil.rmtree(out_dir, ignore_errors=True)
                return None, f"input is not WAV and transcode failed: {err}"
            feed_path = pre_path

        os.makedirs(out_dir, exist_ok=True)
        proc = subprocess.run(
            [DENOISE_BIN, "-a", str(DENOISE_ATTEN_LIMIT_DB), "-o", out_dir, feed_path],
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        elapsed = time.time() - started
        out_path = os.path.join(out_dir, os.path.basename(feed_path))
        if proc.returncode == 0 and os.path.exists(out_path):
            return out_path, None

        err = (proc.stderr or b"").decode(errors="ignore").strip().replace("\n", " ")
        if proc.returncode == 0:
            reason = f"exit 0 but no output file after {elapsed:.1f}s"
        else:
            reason = f"exit {proc.returncode} after {elapsed:.1f}s: {err[:180]}"
    except subprocess.TimeoutExpired:
        reason = f"timed out after {timeout:.0f}s (clip {duration:.1f}s)"
    except Exception as e:
        reason = f"{type(e).__name__}: {e}"
    finally:
        # The transcoded copy is scratch either way -- the caller only ever needs
        # deep-filter's output. Removed on the success path too, which is why
        # this is a finally and not part of the failure cleanup below.
        if pre_path and os.path.exists(pre_path):
            try:
                os.remove(pre_path)
            except OSError:
                pass

    # Cleanup on EVERY failure path. out_dir is created before the run, so the
    # old code leaked one empty directory per failure -- 100 of them had piled
    # up in api/ by the end of the first trial.
    shutil.rmtree(out_dir, ignore_errors=True)
    print(f"[API] Denoise failed: {reason}")
    return None, reason


def _merge_hotwords(extra: str = None):
    """Server vocabulary plus a caller's per-request hints (the OpenAI `prompt`
    field), deduplicated, server words first so a long client list can't push
    them past Whisper's ~223-token prompt cap."""
    if not extra or not extra.strip():
        return HOTWORDS
    words = (HOTWORDS or "").split(",") + extra.split(",")
    seen, unique = set(), []
    for w in (w.strip() for w in words):
        # Case-insensitive: the phone's "ollama" shouldn't repeat the server's "Ollama".
        if w and w.lower() not in seen:
            seen.add(w.lower())
            unique.append(w)
    return ", ".join(unique) or None


def _decode(path: str, prompt: str = None, language: str = None) -> dict:
    """Transcribe one wav and bundle everything the caller needs to compare passes.

    Returns the info object, the kept/dropped segment split, the raw and
    confidence-gated text, and the per-clip confidence summary -- so the raw and
    denoised passes can be scored against each other with identical logic.
    `prompt` adds per-request vocabulary hints; `language` skips auto-detect.
    """
    hints = _merge_hotwords(prompt)
    segments_gen, info = model.transcribe(
        path,
        beam_size=5,
        vad_filter=True,
        condition_on_previous_text=False,
        hotwords=hints,
        language=language or None,
    )
    segments = list(segments_gen)
    kept, dropped = [], []
    for s in segments:
        ok = _segment_is_reliable(s) and not _is_hint_echo(s, hints, info.duration)
        (kept if ok else dropped).append(s)
    return {
        "info": info,
        "kept": kept,
        "dropped": dropped,
        "raw_text": "".join(s.text for s in segments).strip(),
        "text": "".join(s.text for s in kept).strip(),
        "conf": _confidence_summary(kept),
    }


def _split_on_trigger(text: str, patterns: list, end_patterns: list = None) -> tuple:
    """Split dictated text at the 'prompt AI' trigger into (content, instruction).

    Everything before the trigger is the material to work on; everything after it
    is the spoken instruction. Doing this in code keeps the trigger phrase and the
    directions from leaking back into the output. Implemented in edit_commands
    (contract 03) so the app splits exactly the same way."""
    return edit_commands.split(text, patterns, end_patterns)


def _ollama_generate(url: str, payload: dict, timeout) -> requests.Response:
    """POST to Ollama's /api/generate with thinking off. Thinking models (Gemma 4,
    Qwen 3.5) otherwise reason first, which only adds seconds to a cleanup.
    Older Ollama builds or models that reject the field get a plain retry."""
    r = requests.post(url, json=dict(payload, think=False), timeout=timeout)
    if r.status_code == 400 and "think" in r.text.lower():
        r = requests.post(url, json=payload, timeout=timeout)
    return r


def _ollama_chat(url: str, payload: dict, timeout) -> requests.Response:
    """POST to Ollama's /api/chat (same host as /api/generate) with thinking
    off. Used when a request carries example turns, which /api/generate
    cannot take."""
    url = re.sub(r"/api/generate/?$", "/api/chat", url)
    r = requests.post(url, json=dict(payload, think=False), timeout=timeout)
    if r.status_code == 400 and "think" in r.text.lower():
        r = requests.post(url, json=payload, timeout=timeout)
    return r


def _call_edit_llm(system_prompt: str, user_prompt: str, fallback: str,
                   temperature: float = 0.2, examples: list = None) -> tuple:
    """Send one request to the configured edit backend (OpenAI-compatible or
    Ollama). Returns (text, ok). On any error returns (fallback, False) and logs
    it, so callers never paste an error or an empty string.

    temperature: 0.2 for editing, 0 for cleanup; a custom trigger may ask for
    more (mean mode) or less.
    examples: user/assistant messages to put between the system prompt and the
    real message (cleanup.example_messages)."""
    examples = list(examples or [])
    try:
        if USE_OPENAI_EDIT:
            payload = {
                "model": EDIT_LLM_MODEL,
                "messages": [{"role": "system", "content": system_prompt}] + examples
                + [{"role": "user", "content": user_prompt}],
                "temperature": temperature,
                "stream": False,
            }
            if EDIT_LLM_NO_THINK:
                payload["chat_template_kwargs"] = {"enable_thinking": False}
            headers = {"Authorization": f"Bearer {EDIT_LLM_API_KEY}"} if EDIT_LLM_API_KEY else {}
            response = requests.post(EDIT_ENDPOINT, json=payload, headers=headers,
                                     timeout=(EDIT_CONNECT_TIMEOUT, EDIT_LLM_TIMEOUT))
            response.raise_for_status()
            msg = response.json()["choices"][0]["message"]
            # strip_think is a safety net in case thinking leaks into content.
            out = strip_think(msg.get("content") or "").strip()
        elif examples:
            response = _ollama_chat(
                OLLAMA_EDIT_API_URL,
                {
                    "model": OLLAMA_MODEL,
                    "messages": [{"role": "system", "content": system_prompt}] + examples
                    + [{"role": "user", "content": user_prompt}],
                    "stream": False,
                    "options": {"temperature": temperature},
                    "keep_alive": OLLAMA_EDIT_KEEP_ALIVE,
                },
                timeout=(EDIT_CONNECT_TIMEOUT, 60),
            )
            response.raise_for_status()
            out = strip_think((response.json().get("message") or {}).get("content") or "").strip()
        else:
            response = _ollama_generate(
                OLLAMA_EDIT_API_URL,
                {
                    "model": OLLAMA_MODEL,
                    "prompt": user_prompt,
                    "system": system_prompt,
                    "stream": False,
                    # Copy-editing is a low-creativity task; Ollama defaults to
                    # 0.8 which invites the model to drift, invent, and add
                    # preambles. 0.2 keeps it close to the dictated text.
                    "options": {"temperature": temperature},
                    # Pin the model in VRAM (see OLLAMA_EDIT_KEEP_ALIVE) so an
                    # edit fired hours after the last one is still warm.
                    "keep_alive": OLLAMA_EDIT_KEEP_ALIVE,
                },
                timeout=(EDIT_CONNECT_TIMEOUT, 60),
            )
            response.raise_for_status()
            out = (response.json().get("response") or "").strip()
        return (out, True) if out else (fallback, False)
    except Exception as e:
        _fastlog(f"EDIT FAIL @ {EDIT_ENDPOINT}: {e!r}\n{traceback.format_exc()}")
        print(f"[API] Edit LLM error: {e}")
        return fallback, False


def _trigger_fired(text: str) -> bool:
    """True if the text contains a "prompt AI" phrase or a custom trigger's
    phrase. Those already go to an LLM with the speaker's instruction, so
    cleanup skips them. "prompt AI" phrases come from trigger_phrases (Settings)
    or the legacy regex list."""
    if _builtin_trigger_start(text, triggers.patterns(CONFIG)) is not None:
        return True
    return custom_triggers.find(text, custom_triggers.load(CONFIG)) is not None


def _builtin_trigger_start(text: str, pats: dict):
    """Where the first "prompt AI" phrase starts in `text`, or None."""
    if not pats["edit"]:
        return None
    m = re.search(r"\b(" + "|".join(pats["edit"]) + r")\b", text, flags=re.IGNORECASE)
    return m.start() if m else None


def _custom_trigger_by_id(trigger_id: str):
    """The enabled custom trigger with this id, or None."""
    for item in custom_triggers.load(CONFIG):
        if item["id"] == trigger_id and item.get("enabled", True):
            return item
    return None


def _run_custom_trigger(item: dict, text: str, extra: str = "", fallback: str = None) -> tuple:
    """Apply a custom trigger's saved instruction to `text`. Returns (text, ok);
    on any LLM failure the fallback (the text itself) comes back, never an
    error message or an empty paste."""
    fallback = text if fallback is None else fallback
    vocabulary = (list(CONFIG.get("vocabulary", []))
                  + shortcuts.spelling_hints(CONFIG.get("name_corrections", {})))
    system_prompt = custom_triggers.system_prompt(item, list(dict.fromkeys(vocabulary)))
    _fastlog(f"CUSTOM trigger '{item['id']}' -> POST {EDIT_ENDPOINT} model={EDIT_MODEL_NAME} | "
             f"{len(text)} chars, extra {len(extra)} chars")
    out, ok = _call_edit_llm(system_prompt, custom_triggers.user_message(text, extra),
                             fallback, temperature=custom_triggers.temperature(item))
    if not ok:
        _fastlog(f"CUSTOM trigger '{item['id']}' failed; returned the text unchanged")
        return fallback, False
    return (cleanup.tidy_output(out, text) or fallback), True


def _clean_dictation(text: str, style: dict) -> tuple:
    """One cleanup pass. Returns (text, ok). On any LLM failure the dictation
    comes back uncleaned (never an error message or an empty paste)."""
    vocabulary = list(CONFIG.get("vocabulary", [])) + \
        shortcuts.spelling_hints(CONFIG.get("name_corrections", {}))
    system_prompt = cleanup.build_system_prompt(style, vocabulary=list(dict.fromkeys(vocabulary)))
    out, ok = _call_edit_llm(system_prompt, cleanup.user_message(text), fallback=text,
                             temperature=cleanup.TEMPERATURE,
                             examples=cleanup.example_messages(style))
    if not ok:
        _fastlog("CLEAN failed; returned the dictation uncleaned")
        return text, False
    out = cleanup.tidy_output(out, text) or text
    _fastlog(f"CLEAN ok style={style} {len(text)} -> {len(out)} chars")
    return out, True


def process_transcribed_text(text: str) -> str:
    # Auto-Correct Names
    for old_name, new_name in CONFIG.get("name_corrections", {}).items():
        # re.escape: a name like "C++" or "St. Louis" must match literally, and
        # (?<!\w)/(?!\w) instead of \b so names ending in a symbol still match.
        # The replacement is a function so a backslash in new_name stays literal.
        text = re.sub(rf"(?<!\w){re.escape(old_name)}(?!\w)", lambda _m, n=new_name: n,
                      text, flags=re.IGNORECASE)

    # Trigger phrases from Settings (trigger_phrases), or the legacy regex lists.
    pats = triggers.patterns(CONFIG)

    # Custom triggers (a phrase that stands for a saved instruction). If a
    # built-in phrase was said earlier in the dictation, that one decides.
    hit = custom_triggers.find(text, custom_triggers.load(CONFIG))
    if hit:
        builtin_at = _builtin_trigger_start(text, pats)
        if builtin_at is None or hit[1] <= builtin_at:
            item, start, end = hit
            rest = custom_triggers.without_phrase(text, start, end)
            if not rest:
                return ""   # only the phrase was said: nothing to work on
            out, _ok = _run_custom_trigger(item, rest)
            return out

    # Scan for Triggers
    trigger_list = pats["edit"]
    if trigger_list:
        trigger_pattern = r"\b(" + "|".join(trigger_list) + r")\b"
        if re.search(trigger_pattern, text, flags=re.IGNORECASE):
            print(
                f"[API] Trigger word found, processing via edit LLM "
                f"({EDIT_MODEL_NAME} @ {EDIT_ENDPOINT})..."
            )

            # Strip the trigger in code and separate the spoken directions from the
            # content, so neither can leak into the output (see _split_on_trigger).
            # Legacy lists: end phrases come from edit_prompt.json, as always.
            end_list = pats["end"] if triggers.uses_phrases(CONFIG) else None
            content, instruction = _split_on_trigger(text, trigger_list, end_list)

            # Message templates + system prompt: api/edit_prompt.json (contract 03).
            user_prompt = edit_commands.user_message(content, instruction)
            if user_prompt is None:
                # The whole utterance was only the trigger; nothing to do.
                return ""

            # The words themselves only when the user keeps a transcript log
            # (LOG_TRANSCRIPTS, off by default); otherwise lengths.
            said = (f"content={content!r} instruction={instruction!r}" if LOG_TRANSCRIPTS else
                    f"content {len(content)} chars, instruction {len(instruction)} chars")
            _fastlog(
                f"EDIT trigger fired -> POST {EDIT_ENDPOINT} model={EDIT_MODEL_NAME} "
                f"no_think={EDIT_LLM_NO_THINK if USE_OPENAI_EDIT else 'n/a'} | " + said
            )
            system_prompt = edit_commands.SYSTEM_PROMPT
            edited, ok = _call_edit_llm(system_prompt, user_prompt, fallback=content or text)
            if ok:
                _fastlog(f"EDIT ok <- {len(edited)} chars")
            # On failure _call_edit_llm returns the trigger-stripped content, so a
            # failure never pastes back "prompt AI ...".
            return edited

    # No trigger found, return text with only the name corrections
    return text


def _process_dictated_text(text: str, processing: str = "full", cleanup_style: dict = None,
                           cleanup: str = None, trigger: str = None) -> tuple:
    """Everything that happens to a dictation once it is text: filler sounds,
    name corrections, spoken trigger phrases, a chosen custom trigger, cleanup.
    The same for text from this PC's own speech engine and for text another
    device transcribed itself (/dictate/v1/process_text). Returns (text, fillers)."""
    # Filler sounds go first, so the fast-path layer (name corrections, spoken
    # edit commands) works on clean text.
    fillers = []
    if processing != "raw" and REMOVE_FILLERS:
        text, fillers = remove_fillers(text)

    # Fast-Path Processing Layer
    triggered = processing != "raw" and _trigger_fired(text)
    if processing != "raw":
        text = process_transcribed_text(text)

    # trigger=<custom trigger id>: that trigger's instruction is applied to the
    # whole dictation, as if its phrase had been spoken. A spoken trigger wins.
    # An id that isn't an enabled custom trigger is ignored, never an error.
    if trigger and processing != "raw" and not triggered and text.strip():
        item = _custom_trigger_by_id(trigger)
        if item:
            text, _ok = _run_custom_trigger(item, text)
            triggered = True
        else:
            _fastlog(f"TRIGGER field '{trigger[:40]}' is not an enabled custom trigger; ignored")

    # Optional cleanup pass: asked for, no trigger already handled it, not empty.
    # cleanup="on"/"off" (the phone's own switch) overrides this PC's default.
    wanted = (processing == "clean" or cleanup == "on"
              or (processing == "full" and CLEANUP_ALWAYS and cleanup != "off"))
    if (not triggered and text.strip() and processing != "raw" and wanted):
        text, _ok = _clean_dictation(text, cleanup_style or CLEANUP_STYLE)
    return text, fillers


def _run_pipeline(temp_path: str, file_id: str, filename: str,
                  prompt: str = None, language: str = None,
                  processing: str = "full", cleanup_style: dict = None,
                  cleanup: str = None, keep: bool = True, trigger: str = None) -> dict:
    """The dictation pipeline shared by /transcribe and /v1/audio/transcriptions:
    decode (+ optional denoise best-of), fast-path processing (name corrections,
    spoken edit commands), archive, log. processing="raw" skips the fast-path
    layer and returns Whisper's confidence-gated text untouched. trigger is the
    id of a custom trigger to apply to the whole dictation (see below).

    Returns the final text plus everything a verbose response needs."""
    _reload_config_if_changed()
    # vad_filter strips silent regions (Silero VAD) before the decoder sees
    # them, so a long thinking pause can't decode into the language prior's
    # favorite end-of-clip filler ("Thank you."). condition_on_previous_text
    # is off so a hallucination in one window can't seed the next.
    raw = _decode(temp_path, prompt=prompt, language=language)

    # Optional best-of denoise pass. Run DeepFilterNet on the same audio,
    # transcribe the cleaned wav, and keep whichever pass the decoder trusts
    # more (higher weighted avg_logprob). Guarded so it can only ever help:
    # if denoise scrubbed a real word the denoised pass scores lower and we
    # fall back to raw. Only switch if the denoised pass actually kept speech.
    chosen, den, dn_note = raw, None, None
    if DENOISE_ENABLED:
        # Pass the clip's real duration so the subprocess cap scales with it.
        den_path, dn_fail = _denoise_wav(
            temp_path, file_id, getattr(raw["info"], "duration", 0.0)
        )
        if den_path:
            try:
                den = _decode(den_path, prompt=prompt, language=language)
                if den["kept"] and den["conf"]["wlogp"] > raw["conf"]["wlogp"]:
                    chosen = den
                winner = "DENOISED" if chosen is den else "RAW"
                # A denoised pass that kept no segments scores 0.000 from
                # _confidence_summary([]) -- which reads as "better" than any
                # negative logprob. Label it so the log can't be misread as a
                # denoise win, and so analysis can exclude it: it is a total
                # denoise failure (all speech scrubbed) that the guard caught,
                # not a real comparison.
                if not den["kept"]:
                    winner += " (denoised pass kept no speech)"
                dn_note = (f"raw_wlogp={raw['conf']['wlogp']:.3f} "
                           f"den_wlogp={den['conf']['wlogp']:.3f} -> kept {winner}")
            finally:
                shutil.rmtree(os.path.dirname(den_path), ignore_errors=True)
        else:
            dn_note = f"unavailable -- {dn_fail}"

    info = chosen["info"]
    raw_text = chosen["raw_text"]
    text = chosen["text"]

    text, fillers = _process_dictated_text(text, processing, cleanup_style, cleanup, trigger)

    # Corpus log: raw Whisper output, final text, per-clip confidence, the
    # denoise comparison (when enabled), and any dropped segments.
    # Archive BEFORE logging so the log can name the file it produced --
    # that AUDIO line is what turns "I remember saying this somewhere loud"
    # into the actual recording. Tag detection runs on the raw text, before
    # process_transcribed_text can rewrite a trigger phrase out of it.
    # keep=False: a file from "Transcribe a file" (a podcast, a video), not a
    # dictation, so it stays out of the corpus and the transcript log.
    if keep:
        archived = _archive_audio(temp_path, filename or "clip.wav", info,
                                  chosen["conf"], raw_text)
        _log_transcript(raw_text, text, info, chosen["kept"], chosen["dropped"],
                        denoise=dn_note, audio=archived, fillers=fillers)

    return {"text": text, "raw_text": raw_text, "info": info, "kept": chosen["kept"]}


# The pipeline runs in a worker thread so /health stays instant while a clip
# (or a ~10 s spoken edit) is processing -- the phone's connectivity check must
# not read a busy server as a dead one. The lock keeps GPU work one clip at a
# time, exactly as it was when this ran on the event loop.
_PIPELINE_LOCK = threading.Lock()


def _run_pipeline_serialized(*args, **kwargs) -> dict:
    with _PIPELINE_LOCK:
        return _run_pipeline(*args, **kwargs)


# --- Soft pause (contract 01 §9) ---------------------------------------------------
# Frees the GPU without stopping the service (which needs an admin prompt): the
# model is dropped completely (no copy is parked in normal RAM, which a game may
# need too) and is read from disk again on resume. While paused,
# dictation is REFUSED rather than silently reloading, so a phone dictation in
# the middle of a game can't grab the VRAM back. reason: "user" (tray menu) or
# "game" (the tray's gaming detection, which also resumes it afterwards).
PAUSE = {"paused": False, "reason": None, "since": None}


def _whisper_cpp() -> bool:
    return ENGINE == whispercpp_engine.ENGINE_WHISPER_CPP


def _model_on_gpu() -> bool:
    try:
        if _whisper_cpp():   # its model lives in the whisper-server child process
            return bool(model is not None and model.is_running())
        if ENGINE == parakeet_engine.ENGINE_PARAKEET:   # always on the processor
            return False
        return bool(model is not None and model.model.model_is_loaded)
    except Exception:
        return model is not None


def pause_model(reason: str = "user") -> None:
    # On the processor there's no video memory to free: the model stays loaded
    # and pausing only refuses dictation (so it can't steal CPU from a game).
    # whisper.cpp on a graphics card: its child process is stopped, which
    # frees the graphics memory; resuming starts it again.
    on_gpu = DEVICE == "cuda" or (_whisper_cpp() and DEVICE == "vulkan")
    with _PIPELINE_LOCK:  # waits for a dictation in progress to finish
        if on_gpu and model is not None and _model_on_gpu():
            try:
                if _whisper_cpp():
                    model.unload()
                else:
                    model.model.unload_model(to_cpu=False)
            except Exception as e:
                print(f"[API] Could not unload the model: {e}")
        PAUSE.update(paused=True, reason=reason, since=time.time())
    print(f"[API] Paused ({reason}): " + ("model unloaded." if on_gpu
          else "model kept in memory (running on the processor, no GPU memory to free)."))


def resume_model() -> None:
    with _PIPELINE_LOCK:
        if model is not None and DEVICE != "cpu" and not _model_on_gpu():
            if _whisper_cpp():
                model.reload()
            else:
                model.model.load_model()
        PAUSE.update(paused=False, reason=None, since=None)
    print("[API] Resumed" + (": model back on the GPU." if DEVICE in ("cuda", "vulkan")
                             else "."))


def _editor_on_this_pc() -> bool:
    """True when the AI that fixes text runs on this PC, so using it would take
    back the graphics memory a pause just freed. An AI on another machine (or a
    cloud service) costs this PC nothing and keeps working while paused."""
    host = (urlparse(EDIT_ENDPOINT).hostname or "").lower()
    if not host or host == "localhost" or host.startswith("127.") or host in ("::1", "0.0.0.0"):
        return True
    try:
        name = socket.gethostname()
        if host.split(".")[0] == name.lower():
            return True
        return host in {info[4][0] for info in socket.getaddrinfo(name, None)}
    except OSError:
        return False


def _paused_message() -> str:
    why = "for gaming" if PAUSE["reason"] == "game" else "from the tray menu"
    return f"Dictation is paused on the PC ({why}). Resume it from the tray icon."


class UploadTooLarge(Exception):
    pass


def _safe_upload_name(filename: str) -> str:
    """Only the last part of a client-supplied name, and only plain characters:
    no folders, no "..", no drive letters, no reserved characters. The server
    runs as a Windows service, so a name like "..\\..\\Windows\\x" must never
    reach the filesystem."""
    name = re.split(r"[\\/]", filename or "")[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".")[:80]
    return name or "clip.wav"


def _save_upload(file: UploadFile) -> tuple:
    """Write an upload to a unique temp path, refusing anything over
    MAX_UPLOAD_BYTES (counted while writing: the client's declared size can lie
    or be missing). Returns (file_id, temp_path)."""
    file_id = str(uuid.uuid4())
    temp_path = os.path.join(TEMP_DIR, f"{file_id}_{_safe_upload_name(file.filename)}")
    written = 0
    try:
        with open(temp_path, "wb") as buffer:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise UploadTooLarge()
                buffer.write(chunk)
    except BaseException:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise
    return file_id, temp_path


@app.post("/transcribe")
async def transcribe(file: UploadFile = File(...)):
    if PAUSE["paused"]:
        raise HTTPException(status_code=503, detail=_paused_message())
    temp_path = None
    try:
        file_id, temp_path = _save_upload(file)
        r = await run_in_threadpool(_run_pipeline_serialized, temp_path, file_id,
                                    file.filename)
        return {"text": r["text"], "language": r["info"].language,
                "duration": r["info"].duration}
    except UploadTooLarge:
        raise HTTPException(status_code=413, detail="Audio file is larger than 100 MB.")
    except Exception as e:
        print(f"[API] Transcription error: {e}")
        raise HTTPException(status_code=500, detail="Transcription failed (%s); see the "
                            "server log." % type(e).__name__)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


_RESPONSE_FORMATS = ("json", "text", "verbose_json")


# OpenAI-compatible route (contract: WhisperRemote contracts/01-transcription-api.md §1).
# `model` and `temperature` are accepted so stock OpenAI clients work, and ignored:
# the server runs whatever model it has loaded. `processing` is our own extra.
#
# Two addresses, one engine:
#   /v1/audio/transcriptions          a TRANSCRIPTION by default: exactly what was
#                                     said, not logged as a dictation. What any
#                                     OpenAI program expects. Dictation features
#                                     only when the request asks (processing=full
#                                     or clean, or a trigger), as the phone app
#                                     always does.
#   /dictate/v1/audio/transcriptions  DICTATION by default (name corrections,
#                                     trigger phrases, cleanup), for OpenAI programs
#                                     that can only change the base URL.
@app.post("/v1/audio/transcriptions")
async def v1_transcriptions(
    file: UploadFile = File(None),
    model_name: str = Form(None, alias="model"),
    prompt: str = Form(None),
    language: str = Form(None),
    response_format: str = Form("json"),
    temperature: float = Form(None),
    processing: str = Form(None),
    cleanup_punctuation: str = Form(None),
    cleanup_rewrite: str = Form(None),
    cleanup_shorten: str = Form(None),
    cleanup_tone: str = Form(None),
    cleanup_emoji: str = Form(None),
    cleanup_mode: str = Form(None, alias="cleanup"),
    source: str = Form(None),
    trigger: str = Form(None),
):
    if not (processing or "").strip() and not (trigger or "").strip():
        # Not asked for anything: a plain transcription, kept out of the
        # dictation log and audio corpus (someone else's recording, a song...).
        processing, source = "raw", "file"
    return await _v1_transcribe(file, prompt, language, response_format, processing,
                                cleanup_punctuation, cleanup_rewrite, cleanup_shorten,
                                cleanup_tone, cleanup_emoji, cleanup_mode, source, trigger)


@app.post("/dictate/v1/audio/transcriptions")
async def v1_dictate(
    file: UploadFile = File(None),
    model_name: str = Form(None, alias="model"),
    prompt: str = Form(None),
    language: str = Form(None),
    response_format: str = Form("json"),
    temperature: float = Form(None),
    processing: str = Form("full"),
    cleanup_punctuation: str = Form(None),
    cleanup_rewrite: str = Form(None),
    cleanup_shorten: str = Form(None),
    cleanup_tone: str = Form(None),
    cleanup_emoji: str = Form(None),
    cleanup_mode: str = Form(None, alias="cleanup"),
    source: str = Form(None),
    trigger: str = Form(None),
):
    return await _v1_transcribe(file, prompt, language, response_format, processing,
                                cleanup_punctuation, cleanup_rewrite, cleanup_shorten,
                                cleanup_tone, cleanup_emoji, cleanup_mode, source, trigger)


async def _v1_transcribe(file, prompt, language, response_format, processing,
                         cleanup_punctuation, cleanup_rewrite, cleanup_shorten,
                         cleanup_tone, cleanup_emoji, cleanup_mode, source, trigger=None):
    if file is None:
        raise OpenAIError(400, "missing_file", "No audio file in the 'file' field.")
    response_format = (response_format or "json").strip().lower()
    if response_format not in _RESPONSE_FORMATS:
        raise OpenAIError(400, "invalid_response_format",
                          f"response_format must be one of {', '.join(_RESPONSE_FORMATS)}.")
    processing = (processing or "full").strip().lower()
    trigger = (trigger or "").strip().lower() or None
    if processing == "mean":
        # Deprecated: older phone builds send this for their Mean tone. Mean
        # mode is now a custom trigger from the library (id "mean-mode"), so
        # this is processing=full with that trigger: it applies when the user
        # has added Mean mode, and is a plain dictation otherwise.
        processing, trigger = "full", trigger or "mean-mode"
    if processing not in ("full", "raw", "clean"):
        raise OpenAIError(400, "invalid_processing",
                          "processing must be 'full', 'raw' or 'clean'.")
    cleanup_mode = (cleanup_mode or "").strip().lower() or None
    if cleanup_mode not in (None, "on", "off"):
        raise OpenAIError(400, "invalid_cleanup_option", "cleanup must be 'on' or 'off'.")
    # Per-request style overrides on top of this server's defaults.
    overrides = {k: v for k, v in (("punctuation", cleanup_punctuation),
                                   ("rewrite", cleanup_rewrite),
                                   ("shorten", cleanup_shorten),
                                   ("tone", cleanup_tone),
                                   ("emoji", cleanup_emoji)) if v}
    style, style_err = cleanup.normalize_style(dict(CLEANUP_STYLE, **overrides))
    if style_err:
        raise OpenAIError(400, "invalid_cleanup_option", style_err + ".")
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise OpenAIError(413, "file_too_large", "Audio file is larger than 100 MB.")
    if model is None:
        raise OpenAIError(503, "model_unavailable", "The Whisper model failed to load.",
                          err_type="server_error", headers={"Retry-After": "30"})
    if PAUSE["paused"]:
        raise OpenAIError(503, "server_paused", _paused_message(),
                          err_type="server_error", headers={"Retry-After": "60"})

    temp_path = None
    try:
        file_id, temp_path = _save_upload(file)
        r = await run_in_threadpool(
            _run_pipeline_serialized, temp_path, file_id, file.filename, prompt=prompt,
            language=language, processing=processing, cleanup_style=style,
            cleanup=cleanup_mode, keep=(source or "").strip().lower() != "file",
            trigger=trigger)
    except UploadTooLarge:
        raise OpenAIError(413, "file_too_large", "Audio file is larger than 100 MB.")
    except Exception as e:
        print(f"[API] /v1 transcription error: {e}")
        raise OpenAIError(500, "server_error", "Transcription failed (%s); see the server "
                          "log." % type(e).__name__, err_type="server_error")
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

    if response_format == "text":
        return PlainTextResponse(r["text"])
    if response_format == "json":
        return {"text": r["text"]}
    info = r["info"]
    return {
        "task": "transcribe",
        "language": info.language,
        "duration": info.duration,
        "text": r["text"],
        "segments": [
            {"id": i, "start": s.start, "end": s.end, "text": s.text,
             "avg_logprob": s.avg_logprob, "no_speech_prob": s.no_speech_prob}
            for i, s in enumerate(r["kept"])
        ],
        "model": MODEL_SIZE,
        "raw_text": r["raw_text"],
    }


# --- Voice-edit highlighted text -------------------------------------------------
# Highlight text anywhere, start dictation, say what to do with it ("make this
# more polite", "translate to Spanish"): the audio is the INSTRUCTION, the
# highlighted text the content, and the edit model's answer replaces the
# highlight. Same editor and prompts as "prompt AI" (api/edit_prompt.json).
# The instruction is never logged or kept in the corpus.

SELECTION_MAX_CHARS = 20000


@app.post("/dictate/v1/edit_selection")
async def v1_edit_selection(
    file: UploadFile = File(None),
    selection: str = Form(None),
    language: str = Form(None),
):
    if file is None:
        raise OpenAIError(400, "missing_file", "No audio file in the 'file' field.")
    selection = selection or ""
    if not selection.strip():
        raise OpenAIError(400, "missing_selection", "No highlighted text in 'selection'.")
    if len(selection) > SELECTION_MAX_CHARS:
        raise OpenAIError(413, "selection_too_long",
                          "The highlighted text is over %d characters." % SELECTION_MAX_CHARS)
    if model is None:
        raise OpenAIError(503, "model_unavailable", "The Whisper model failed to load.",
                          err_type="server_error", headers={"Retry-After": "30"})
    if PAUSE["paused"]:
        raise OpenAIError(503, "server_paused", _paused_message(),
                          err_type="server_error", headers={"Retry-After": "60"})
    temp_path = None
    try:
        file_id, temp_path = _save_upload(file)
        r = await run_in_threadpool(
            _run_pipeline_serialized, temp_path, file_id, file.filename,
            language=language, processing="raw", keep=False)
    except UploadTooLarge:
        raise OpenAIError(413, "file_too_large", "Audio file is larger than 100 MB.")
    except Exception as e:
        print(f"[API] edit_selection transcription error: {e}")
        raise OpenAIError(500, "server_error", "Transcription failed (%s); see the server "
                          "log." % type(e).__name__, err_type="server_error")
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

    instruction = (r["text"] or "").strip()
    if not instruction:
        # Nothing said: give the highlight back untouched.
        return {"text": selection, "instruction": "", "edited": False}
    return await _apply_instruction(instruction, selection)


async def _apply_instruction(instruction: str, selection: str) -> dict:
    """What the AI makes of `instruction` (spoken or typed) and the highlighted
    text. With no highlight the instruction stands alone ("write a polite no to
    a meeting"): the answer is new text, and "text" is "" when the AI fails.
    Lengths are logged, never the words."""
    # A custom trigger phrase: its saved instruction is applied to the highlight;
    # anything else in the instruction is an extra instruction for this one time.
    # With no highlight, the rest of what was typed is the text it works on.
    hit = custom_triggers.match(instruction, custom_triggers.load(CONFIG))
    if hit:
        item, extra = hit
        if selection:
            edited, ok = await run_in_threadpool(_run_custom_trigger, item, selection, extra)
        elif extra:
            edited, ok = await run_in_threadpool(_run_custom_trigger, item, extra, "", "")
        else:
            edited, ok = "", False   # only the phrase, and nothing to work on
        return {"text": edited if ok and edited else selection, "instruction": instruction,
                "edited": bool(ok and edited)}
    user_prompt = edit_commands.user_message(selection, instruction)
    if user_prompt is None:
        return {"text": selection, "instruction": instruction, "edited": False}
    _fastlog(f"EDIT {'selection' if selection else 'instruction only'} -> POST {EDIT_ENDPOINT} "
             f"model={EDIT_MODEL_NAME} | {len(selection)} chars, "
             f"instruction {len(instruction)} chars")
    edited, ok = await run_in_threadpool(_call_edit_llm, edit_commands.SYSTEM_PROMPT,
                                         user_prompt, selection)
    if ok and edited and not selection:
        edited = edit_commands.tidy(edited) or edited
    return {"text": edited if ok and edited else selection, "instruction": instruction,
            "edited": bool(ok and edited)}


# --- A typed instruction (the box on the floating mic button's right-click) ---------
# The same as voice-editing, with the instruction typed instead of spoken: for
# when you'd rather not talk (an airport, an open office). No audio, so Whisper
# isn't involved. "selection" is optional: without it the AI writes new text.

INSTRUCTION_MAX_CHARS = 4000


class TypedInstruction(BaseModel):
    instruction: str = ""
    selection: str = ""


@app.post("/dictate/v1/edit_text")
async def v1_edit_text(body: TypedInstruction):
    instruction = (body.instruction or "").strip()
    selection = body.selection or ""
    if not instruction:
        raise OpenAIError(400, "missing_instruction", "No instruction in 'instruction'.")
    if len(instruction) > INSTRUCTION_MAX_CHARS:
        raise OpenAIError(413, "instruction_too_long",
                          "The instruction is over %d characters." % INSTRUCTION_MAX_CHARS)
    if len(selection) > SELECTION_MAX_CHARS:
        raise OpenAIError(413, "selection_too_long",
                          "The highlighted text is over %d characters." % SELECTION_MAX_CHARS)
    if PAUSE["paused"] and _editor_on_this_pc():
        raise OpenAIError(503, "server_paused", _paused_message(),
                          err_type="server_error", headers={"Retry-After": "60"})
    _reload_config_if_changed()
    return await _apply_instruction(instruction, selection if selection.strip() else "")


# --- Text another device transcribed itself ------------------------------------------
# The phone (or any program) turned the speech into text on its own and wants
# the rest done here: name corrections, spoken trigger phrases and skills, AI
# cleanup. No audio, so the speech engine isn't involved and nothing waits for
# it. Never logged as a dictation and never kept: only lengths reach the log.

class DictatedText(BaseModel):
    text: str = ""
    processing: str = "full"
    cleanup: str = ""
    cleanup_punctuation: str = ""
    cleanup_rewrite: str = ""
    cleanup_shorten: str = ""
    cleanup_tone: str = ""
    cleanup_emoji: str = ""
    trigger: str = ""


@app.post("/dictate/v1/process_text")
async def v1_process_text(body: DictatedText):
    text = body.text or ""
    if not text.strip():
        raise OpenAIError(400, "missing_text", "No text in 'text'.")
    if len(text) > SELECTION_MAX_CHARS:
        raise OpenAIError(413, "text_too_long",
                          "The text is over %d characters." % SELECTION_MAX_CHARS)
    processing = (body.processing or "full").strip().lower()
    if processing not in ("full", "clean"):
        raise OpenAIError(400, "invalid_processing", "processing must be 'full' or 'clean'.")
    cleanup_mode = (body.cleanup or "").strip().lower() or None
    if cleanup_mode not in (None, "on", "off"):
        raise OpenAIError(400, "invalid_cleanup_option", "cleanup must be 'on' or 'off'.")
    overrides = {k: v for k, v in (("punctuation", body.cleanup_punctuation),
                                   ("rewrite", body.cleanup_rewrite),
                                   ("shorten", body.cleanup_shorten),
                                   ("tone", body.cleanup_tone),
                                   ("emoji", body.cleanup_emoji)) if v}
    if PAUSE["paused"] and _editor_on_this_pc():
        raise OpenAIError(503, "server_paused", _paused_message(),
                          err_type="server_error", headers={"Retry-After": "60"})
    _reload_config_if_changed()
    style, style_err = cleanup.normalize_style(dict(CLEANUP_STYLE, **overrides))
    if style_err:
        raise OpenAIError(400, "invalid_cleanup_option", style_err + ".")
    trigger = (body.trigger or "").strip().lower() or None
    _fastlog(f"TEXT from another device: {len(text)} chars, processing={processing}")
    out, _fillers = await run_in_threadpool(_process_dictated_text, text, processing, style,
                                            cleanup_mode, trigger)
    out = out if out.strip() else text      # never hand back nothing for something
    return {"text": out, "changed": out != text}


@app.get("/v1/models")
@app.get("/dictate/v1/models")   # OpenAI programs check this before transcribing
async def v1_models():
    return {"object": "list",
            "data": [{"id": MODEL_SIZE, "object": "model", "owned_by": "local"}]}


# --- Shared vocabulary (contract: WhisperRemote contracts/01-transcription-api.md §8) ---
# The server's list is THE list: the phone shows it and edits it, so a word
# typed on the phone while out also works at the desk later. Since 2026-11-12
# the phone can also remove words and add/change/remove name corrections
# ("Corey" -> "Cory"). Every edit that removes or replaces something first
# copies the word lists to api/word_list_backups/, so a mis-tap is recoverable.

VOCAB_HINT_BUDGET = 540   # ~ the 224 tokens of hints Whisper reads
VOCAB_MAX_TERM = 60
VOCAB_MAX_ADD = 50
WORD_BACKUPS_KEPT = 30


class VocabularyEdit(BaseModel):
    add: List[str] = []
    remove: List[str] = []


class NameCorrectionsEdit(BaseModel):
    set: Dict[str, str] = {}
    remove: List[str] = []


def _vocabulary_state() -> dict:
    return {
        "vocabulary": list(CONFIG.get("vocabulary", [])),
        # Name-correction targets are hinted automatically; listed so the app
        # can show them, but they're edited as corrections, not here.
        "from_name_corrections": shortcuts.spelling_hints(CONFIG.get("name_corrections", {})),
        # Full pairs (heard -> written), so the app can show and edit them.
        "name_corrections": dict(CONFIG.get("name_corrections", {})),
        "chars": len(HOTWORDS or ""),
        "max_chars": VOCAB_HINT_BUDGET,
    }


def _bad_term(w: str) -> bool:
    return len(w) > VOCAB_MAX_TERM or "\n" in w or "\r" in w or "," in w


def _bad_target(w: str) -> bool:
    """The "type this" side of a correction or shortcut: longer, commas allowed
    (an address, a sentence), still one line."""
    return len(w) > shortcuts.TARGET_MAX or "\n" in w or "\r" in w


def _backup_word_lists() -> None:
    """Copy processing_config.json aside before an edit that removes or replaces
    something. Keeps the newest WORD_BACKUPS_KEPT copies."""
    if not os.path.exists(_CONFIG_PATH):
        return
    folder = os.path.join(os.path.dirname(_CONFIG_PATH), "word_list_backups")
    try:
        os.makedirs(folder, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = os.path.join(folder, "processing_config-%s-%s.json" % (stamp, uuid.uuid4().hex[:6]))
        shutil.copy2(_CONFIG_PATH, dest)
        old = sorted(f for f in os.listdir(folder) if f.startswith("processing_config-"))
        for f in old[:-WORD_BACKUPS_KEPT]:
            os.remove(os.path.join(folder, f))
    except OSError as e:
        print(f"[API] Couldn't back up the word lists: {e}")


def _write_word_lists(vocab: list, corrections: dict, backup: bool) -> None:
    """Replace the two lists on disk, keep every other key (triggers, comments).
    Caller holds _config_lock."""
    global CONFIG, HOTWORDS, _config_seen_mtime
    try:
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            on_disk = json.load(f)
    except (OSError, ValueError):
        on_disk = dict(load_config())
    if backup:
        _backup_word_lists()
    on_disk["vocabulary"] = vocab
    on_disk["name_corrections"] = corrections
    tmp = _CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(on_disk, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, _CONFIG_PATH)
    CONFIG = load_config()
    HOTWORDS = _build_hotwords(CONFIG)
    _config_seen_mtime = _config_mtime()


@app.get("/v1/vocabulary")
async def v1_get_vocabulary():
    _reload_config_if_changed()
    return _vocabulary_state()


@app.post("/v1/vocabulary")
async def v1_edit_vocabulary(body: VocabularyEdit):
    """{"add": [...], "remove": [...]}. Removes run first, so changing a word's
    spelling is one call: remove the old, add the new."""
    words = [w.strip() for w in body.add if w and w.strip()]
    gone = [w.strip() for w in body.remove if w and w.strip()]
    if not (words or gone) or len(words) > VOCAB_MAX_ADD or len(gone) > VOCAB_MAX_ADD:
        raise OpenAIError(400, "invalid_vocabulary",
                          "Send 1 to %d words in 'add' and/or 'remove'." % VOCAB_MAX_ADD)
    bad = [w for w in words if _bad_term(w)]
    if bad:
        raise OpenAIError(400, "invalid_vocabulary",
                          "Each word must be under %d characters with no commas or "
                          "line breaks: %s" % (VOCAB_MAX_TERM, bad[0][:80]))
    _reload_config_if_changed()
    with _config_lock:
        data = load_config()
        vocab = list(data.get("vocabulary", []))
        corrections = dict(data.get("name_corrections", {}))
        drop = {w.lower() for w in gone}
        removed = [w for w in vocab if w.lower() in drop]
        vocab = [w for w in vocab if w.lower() not in drop]
        known = {w.lower() for w in vocab} | {v.lower() for v in corrections.values()}
        added = []
        for w in words:
            if w.lower() not in known:
                known.add(w.lower())
                vocab.append(w)
                added.append(w)
        if added or removed:
            _write_word_lists(vocab, corrections, backup=bool(removed))
            print(f"[API] Vocabulary added: {added} removed: {removed}")
    return dict(_vocabulary_state(), added=added, removed=removed)


# --- Custom triggers from the phone (contract 01 §11) -------------------------------
# The same list Settings > Triggers > Custom triggers edits, so a trigger
# written or changed on the phone works at the desk and the other way round.

class CustomTriggersEdit(BaseModel):
    set: List[dict] = []
    remove: List[str] = []


def _custom_triggers_state() -> dict:
    return {
        "custom_triggers": custom_triggers.load(CONFIG),
        "limits": {"triggers": custom_triggers.TRIGGERS_MAX, "name": custom_triggers.NAME_MAX,
                   "phrases": custom_triggers.PHRASES_MAX, "phrase": triggers.PHRASE_MAX,
                   "prompt_min": custom_triggers.PROMPT_MIN,
                   "prompt": custom_triggers.PROMPT_MAX},
    }


def _builtin_phrases() -> list:
    """The "prompt AI" and end phrases a custom trigger can't reuse."""
    return [r["phrase"] for r in triggers.rows(CONFIG)]


@app.get("/v1/custom_triggers")
async def v1_get_custom_triggers():
    _reload_config_if_changed()
    return _custom_triggers_state()


@app.post("/v1/custom_triggers")
async def v1_edit_custom_triggers(body: CustomTriggersEdit):
    """{"set": [trigger, ...], "remove": [id, ...]}. A trigger in "set" with the
    "id" of an existing one replaces it (name, phrases, prompt, enabled); one
    with a new id or none is added. Removes run first. The whole list is
    checked before anything is written; a refused edit changes nothing."""
    gone = [i.strip() for i in body.remove if isinstance(i, str) and i.strip()]
    if not (body.set or gone) or len(body.set) > 20 or len(gone) > 20:
        raise OpenAIError(400, "invalid_custom_triggers",
                          "Send 1 to 20 triggers in 'set' and/or ids in 'remove'.")
    _reload_config_if_changed()
    with _config_lock:
        global CONFIG, _config_seen_mtime
        current = custom_triggers.load(load_config())
        kept = [t for t in current if t["id"] not in gone]
        removed = [t["id"] for t in current if t["id"] in gone]
        replaced = []
        for item in body.set:
            wanted = str(item.get("id") or "").strip()
            at = next((i for i, t in enumerate(kept) if wanted and t["id"] == wanted), None)
            if at is None:
                kept.append(dict(item))
            else:
                # Fields the phone doesn't send (where it came from in the library)
                # stay as they were, unless the instruction itself changed.
                merged = dict(kept[at], **item)
                if str(item.get("prompt", kept[at]["prompt"])).strip() != kept[at]["prompt"]:
                    merged.pop("library_id", None)
                    merged.pop("library_version", None)
                kept[at] = merged
                replaced.append(wanted)
        clean, err = custom_triggers.validate(kept, builtin_phrases=_builtin_phrases())
        if err:
            raise OpenAIError(400, "invalid_custom_triggers", err)
        try:
            with open(_CONFIG_PATH, encoding="utf-8") as f:
                on_disk = json.load(f)
        except (OSError, ValueError):
            on_disk = dict(load_config())
        if removed or replaced:
            _backup_word_lists()
        on_disk["custom_triggers"] = clean
        tmp = _CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(on_disk, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, _CONFIG_PATH)
        CONFIG = load_config()
        _config_seen_mtime = _config_mtime()
        print(f"[API] Custom triggers: {len(clean)} saved, removed {removed}, replaced {replaced}")
    return dict(_custom_triggers_state(), removed=removed, replaced=replaced)


# --- the built-in trigger phrases ("hey Whisper", "prompt AI", "end prompt") -------
# So the phone can show and change them, like Settings > Triggers on the PC.
TRIGGER_PHRASES_MAX = 40


class TriggerPhrasesEdit(BaseModel):
    phrases: List[Dict[str, str]] = []


def _trigger_phrases_state() -> dict:
    return {"trigger_phrases": triggers.rows(CONFIG),
            "actions": [{"id": a, "label": triggers.ACTION_LABELS[a]} for a in triggers.ACTIONS],
            "limits": {"phrases": TRIGGER_PHRASES_MAX, "phrase_min": triggers.PHRASE_MIN,
                       "phrase": triggers.PHRASE_MAX}}


@app.get("/v1/trigger_phrases")
async def v1_get_trigger_phrases():
    _reload_config_if_changed()
    return _trigger_phrases_state()


@app.post("/v1/trigger_phrases")
async def v1_set_trigger_phrases(body: TriggerPhrasesEdit):
    """{"phrases": [{"phrase": "hey Whisper", "action": "edit"}, ...]}: the whole
    list, replacing the old one (it is short, and order doesn't matter). At
    least one "edit" phrase must remain, and none may be a custom trigger's
    phrase. A refused call changes nothing."""
    if not body.phrases or len(body.phrases) > TRIGGER_PHRASES_MAX:
        raise OpenAIError(400, "invalid_trigger_phrases",
                          "Send 1 to %d trigger phrases." % TRIGGER_PHRASES_MAX)
    clean, err = triggers.validate(body.phrases)
    if not err and not any(r["action"] == "edit" for r in clean):
        err = "Keep at least one phrase that starts an AI edit."
    _reload_config_if_changed()
    with _config_lock:
        global CONFIG, _config_seen_mtime
        if not err:
            taken = {p.lower(): t["name"] for t in custom_triggers.load(load_config())
                     for p in t["phrases"]}
            clash = next((r["phrase"] for r in clean if r["phrase"].lower() in taken), None)
            if clash:
                err = '"%s" is already the phrase of your custom trigger "%s".' % (
                    clash, taken[clash.lower()])
        if err:
            raise OpenAIError(400, "invalid_trigger_phrases", err)
        try:
            with open(_CONFIG_PATH, encoding="utf-8") as f:
                on_disk = json.load(f)
        except (OSError, ValueError):
            on_disk = dict(load_config())
        _backup_word_lists()
        on_disk["trigger_phrases"] = clean
        tmp = _CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(on_disk, f, indent=2, ensure_ascii=False)
            f.write(chr(10))
        os.replace(tmp, _CONFIG_PATH)
        CONFIG = load_config()
        _config_seen_mtime = _config_mtime()
        print(f"[API] Trigger phrases: {len(clean)} saved")
    return _trigger_phrases_state()


@app.post("/v1/name_corrections")
async def v1_edit_name_corrections(body: NameCorrectionsEdit):
    """{"set": {"Corey": "Cory"}, "remove": ["Emma"]}. "Heard as" matches
    case-insensitively, like the correction itself: setting "corey" replaces an
    existing "Corey". Removes run first, so renaming the heard side is one call."""
    pairs = [((h or "").strip(), (w or "").strip()) for h, w in body.set.items()]
    gone = [h.strip() for h in body.remove if h and h.strip()]
    if not (pairs or gone) or len(pairs) > VOCAB_MAX_ADD or len(gone) > VOCAB_MAX_ADD:
        raise OpenAIError(400, "invalid_name_corrections",
                          "Send 1 to %d corrections in 'set' and/or 'remove'." % VOCAB_MAX_ADD)
    for heard, write_as in pairs:
        # Two letters minimum: a one-letter "heard as" would rewrite every "a" or "I".
        if len(heard) < 2 or not write_as or _bad_term(heard) or _bad_target(write_as):
            raise OpenAIError(400, "invalid_name_corrections",
                              "'When I say' needs 2 to %d characters without commas; 'type "
                              "this' 1 to %d; no line breaks: %s"
                              % (VOCAB_MAX_TERM, shortcuts.TARGET_MAX, heard[:80] or "(empty)"))
        if heard == write_as:
            raise OpenAIError(400, "invalid_name_corrections",
                              "'%s' would be replaced by itself." % heard[:80])
    if len({h.lower() for h, _ in pairs}) != len(pairs):
        raise OpenAIError(400, "invalid_name_corrections", "The same 'heard as' is listed twice.")
    _reload_config_if_changed()
    with _config_lock:
        data = load_config()
        vocab = list(data.get("vocabulary", []))
        corrections = dict(data.get("name_corrections", {}))
        drop = {h.lower() for h in gone}
        removed = [k for k in corrections if k.lower() in drop]
        for k in removed:
            del corrections[k]
        changed, replaced_any = {}, bool(removed)
        for heard, write_as in pairs:
            old_key = next((k for k in corrections if k.lower() == heard.lower()), None)
            if old_key is not None:
                if old_key == heard and corrections[old_key] == write_as:
                    continue  # already there; re-sending is harmless
                replaced_any = True
                # Keep its place in the list, with the new spelling.
                corrections = {(heard if k == old_key else k): (write_as if k == old_key else v)
                               for k, v in corrections.items()}
            else:
                corrections[heard] = write_as
            changed[heard] = write_as
        if changed or removed:
            _write_word_lists(vocab, corrections, backup=replaced_any)
            print(f"[API] Name corrections set: {changed} removed: {removed}")
    return dict(_vocabulary_state(), changed=changed, removed=removed)


# Added /transcribe_time_stamped endpoint to provide segment-level timestamps without breaking existing /transcribe endpoint
@app.post("/transcribe_time_stamped")
async def transcribe_time_stamped(file: UploadFile = File(...)):
    if PAUSE["paused"]:
        raise HTTPException(status_code=503, detail=_paused_message())
    temp_path = None
    try:
        file_id, temp_path = _save_upload(file)

        # Transcribe (same VAD / no-carryover settings as /transcribe; see there).
        segments_gen, info = model.transcribe(
            temp_path,
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
            hotwords=HOTWORDS,
        )

        # segments is a generator, consume it to get all items
        segments = list(segments_gen)
        segments = [x for x in segments if not _is_hint_echo(x, HOTWORDS, info.duration)]
        
        # Keep original text exactly as Faster Whisper output it
        full_text = "".join([segment.text for segment in segments]).strip()
        
        # Build segment-level data
        formatted_segments = []
        for segment in segments:
            formatted_segments.append({
                "start": segment.start,
                "end": segment.end,
                "text": segment.text.strip(),
            })

        # We intentionally skip process_transcribed_text() here because AI rewriting 
        # (like fixing grammar) would break the alignment with the timestamps.
        return {
            "text": full_text,
            "segments": formatted_segments,
            "language": info.language,
            "duration": info.duration
        }
    except UploadTooLarge:
        raise HTTPException(status_code=413, detail="Audio file is larger than 100 MB.")
    except Exception as e:
        print(f"[API] Time-stamped transcription error: {e}")
        raise HTTPException(status_code=500, detail="Transcription failed (%s)."
                            % type(e).__name__)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


# Reason for edit: Added /transcribe_words for aMemory (per-channel call transcripts).
# Whisper merges speech across pauses into one segment; per-word times let the
# caller split at pauses and interleave both sides of a call. Same model and the
# same decode settings as /transcribe_time_stamped, so text/segments match it.
# Never logs transcript text.
@app.post("/transcribe_words")
async def transcribe_words(file: UploadFile = File(...)):
    if PAUSE["paused"]:
        raise HTTPException(status_code=503, detail=_paused_message())
    temp_path = None
    try:
        file_id, temp_path = _save_upload(file)

        segments_gen, info = model.transcribe(
            temp_path,
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
            hotwords=HOTWORDS,
            word_timestamps=True,
        )
        segments = list(segments_gen)
        segments = [x for x in segments if not _is_hint_echo(x, HOTWORDS, info.duration)]

        full_text = "".join([segment.text for segment in segments]).strip()

        formatted_segments = []
        for segment in segments:
            formatted_segments.append({
                "start": segment.start,
                "end": segment.end,
                "text": segment.text.strip(),
                "words": [
                    {
                        "start": w.start,
                        "end": w.end,
                        "word": w.word,
                        "probability": w.probability,
                    }
                    for w in (segment.words or [])
                ],
            })

        return {
            "text": full_text,
            "segments": formatted_segments,
            "language": info.language,
            "duration": info.duration,
        }
    except UploadTooLarge:
        raise HTTPException(status_code=413, detail="Audio file is larger than 100 MB.")
    except Exception as e:
        print(f"[API] Word-timestamp transcription error: {type(e).__name__}")
        raise HTTPException(status_code=500, detail="Transcription failed (%s)."
                            % type(e).__name__)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


# Reason for edit: Added Ollama edit model metadata to /health and added /warmup endpoint to trigger manual preload
class PauseRequest(BaseModel):
    reason: str = "user"


@app.post("/v1/pause")
async def v1_pause(body: PauseRequest = None):
    reason = (body.reason if body else "user") or "user"
    if reason not in ("user", "game"):
        raise OpenAIError(400, "invalid_reason", "reason must be 'user' or 'game'.")
    await run_in_threadpool(pause_model, reason)
    return {"status": "paused", "paused_reason": reason}


@app.post("/v1/resume")
async def v1_resume():
    if model is None:
        raise OpenAIError(503, "model_unavailable", "The Whisper model failed to load.",
                          err_type="server_error")
    await run_in_threadpool(resume_model)
    return {"status": "ok"}


@app.get("/health")
async def health(request: Request):
    # Contract §2: status / api_version / model / auth_required are the stable
    # fields; the rest are informational. Never needs auth (see middleware).
    # It's the one route anyone can call, so it never names internal addresses,
    # and with a key set it says only what the phone needs before it has one
    # (callers that send the key, like the tray and Settings, get the details).
    body = {
        "status": ("error" if model is None else "paused" if PAUSE["paused"] else "ok"),
        "paused_reason": PAUSE["reason"],
        "api_version": API_VERSION,
        "auth_required": _auth_on(),
        "model": MODEL_SIZE,
        # The phone's cleanup switch starts out matching this (contract 02 §5).
        "cleanup_always": CLEANUP_ALWAYS,
    }
    if not _auth_on() or _has_valid_key(request):
        body.update(device=DEVICE, edit_model=EDIT_MODEL_NAME, ollama_model=OLLAMA_MODEL)
        # Which speech engine is loaded: "faster-whisper" or "whisper.cpp".
        body.update(engine=ENGINE)
        # What Whisper really runs on: "cuda" or "cpu", and why not the GPU
        # when one was asked for (e.g. "no NVIDIA GPU found ...").
        body.update(compute_type=COMPUTE_TYPE,
                    device_requested=DEVICE_INFO.get("requested_device"),
                    device_fallback=DEVICE_INFO.get("fallback"),
                    cpu_threads=DEVICE_INFO.get("cpu_threads"))
    return body


@app.post("/warmup")
async def warmup():
    trigger_ollama_warmup()
    return {"status": "warming_up", "model": EDIT_MODEL_NAME}



if __name__ == "__main__":
    # Same ports as `python -m api.serve` (what the service runs): plain HTTP
    # on WHISPER_API_PORT and/or HTTPS on WHISPER_HTTPS_PORT, sharing this app.
    import serve
    serve.run(app)

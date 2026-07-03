"""
CTranslate2 ASR benchmark (faster-whisper only) — shared by scripts/ and voice_input CLI.

Integrated entry:  python src/voice_input.py --benchmark-ct2-asr [options]
Standalone:         python scripts/benchmark_ct2_asr.py [options]  (adds src/ to path)

Packaged Privox.exe does not bundle faster-whisper/torch; benchmark is for Pixi/dev runs.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
DEFAULT_REPO = "Systran/faster-distil-whisper-large-v3"
DEFAULT_SIZE = "distil-large-v3"


def _default_base_dir() -> str:
    return str(Path(__file__).resolve().parent.parent)


def resolve_model_path(base_dir: str, whisper_size: str, repo_or_id: str) -> str:
    local = Path(base_dir) / "models" / f"whisper-{whisper_size}"
    if (local / "model.bin").is_file():
        return str(local)
    return repo_or_id


def resolve_audio_path(user_path: str, base_dir: str) -> tuple[str | None, list[str]]:
    """Resolve relative paths: cwd first, then install root (BASE_DIR). Returns (path or None, tried list)."""
    tried: list[str] = []
    if os.path.isabs(user_path):
        cand = [os.path.normpath(user_path)]
    else:
        cand = [
            os.path.normpath(os.path.join(os.getcwd(), user_path)),
            os.path.normpath(os.path.join(base_dir, user_path)),
        ]
    for c in cand:
        if c in tried:
            continue
        tried.append(c)
        if os.path.isfile(c):
            return c, tried
    return None, tried


def load_wav_mono_float32(path: str, target_sr: int) -> np.ndarray:
    from scipy.io import wavfile

    sr, data = wavfile.read(path)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if np.issubdtype(data.dtype, np.integer):
        maxv = np.iinfo(data.dtype).max
        x = (data.astype(np.float32) / float(maxv)).clip(-1.0, 1.0)
    else:
        x = data.astype(np.float32)
    if sr != target_sr:
        from scipy import signal

        num = int(round(len(x) * float(target_sr) / sr))
        x = signal.resample(x, num).astype(np.float32)
    return x


def synthetic_noise(seconds: float, sr: int) -> np.ndarray:
    n = int(seconds * sr)
    rng = np.random.default_rng(0)
    return (0.02 * rng.standard_normal(n, dtype=np.float32)).astype(np.float32)


def _ct2_repo_from_hf_entry(whisper_repo: str, whisper_model: str) -> str:
    """Map library HF ids to Systran CT2 repos when needed."""
    r = whisper_repo or ""
    if r.startswith("openai/whisper-"):
        tail = r.replace("openai/whisper-", "").strip() or whisper_model
        mapped = f"Systran/faster-whisper-{tail}"
        print(
            f"Note: remapping {r!r} -> {mapped!r} (CTranslate2 weights; openai/whisper-* is not CT2).",
            file=sys.stderr,
        )
        return mapped
    return whisper_repo


def _whisper_candidates(base_dir: str) -> list[tuple[str, str]]:
    """Ordered (source_label, whisper_model value): prefs, then config.json, then code default."""
    from models_config import DEFAULT_ASR

    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(label: str, raw: str) -> None:
        v = (raw or "").strip()
        if not v or v in seen:
            return
        seen.add(v)
        out.append((label, v))

    prefs_path = os.path.join(base_dir, ".user_prefs.json")
    if os.path.isfile(prefs_path):
        try:
            with open(prefs_path, encoding="utf-8") as f:
                prefs = json.load(f)
            _add("prefs", prefs.get("whisper_model", ""))
        except Exception as e:
            print(f"Warning: could not read .user_prefs.json ({e}).", file=sys.stderr)

    config_path = os.path.join(base_dir, "config.json")
    if os.path.isfile(config_path):
        try:
            with open(config_path, encoding="utf-8") as f:
                cfg = json.load(f)
            _add("config", cfg.get("whisper_model", ""))
        except Exception as e:
            print(f"Warning: could not read config.json ({e}).", file=sys.stderr)

    _add("default", DEFAULT_ASR)
    return out


def resolve_whisper_from_prefs(base_dir: str) -> tuple[str, str]:
    """Return (whisper_size, repo) for faster-whisper, or raise SystemExit."""
    from models_config import ASR_LIBRARY

    qwen_skipped = False
    for source, name in _whisper_candidates(base_dir):
        matched = False
        for asr in ASR_LIBRARY:
            if asr["name"] != name and asr.get("whisper_model") != name:
                continue
            matched = True
            if asr.get("backend") == "qwen_asr":
                qwen_skipped = True
                print(
                    f"Skipping {source} whisper_model={name!r} (Qwen is PyTorch; CT2 benchmark needs Whisper).",
                    file=sys.stderr,
                )
                break
            wsize = asr.get("whisper_model") or DEFAULT_SIZE
            repo = asr.get("whisper_repo") or asr.get("repo") or DEFAULT_REPO
            repo = _ct2_repo_from_hf_entry(repo, wsize)
            print(
                f"Using ASR from {source}: {asr.get('name', name)!r} -> "
                f"whisper_size={wsize!r} repo={repo!r}"
            )
            return wsize, repo
        if not matched and name:
            print(
                f"Warning: {source} whisper_model={name!r} not found in ASR_LIBRARY; skipping.",
                file=sys.stderr,
            )

    if qwen_skipped:
        raise SystemExit(
            "No Whisper (CTranslate2) ASR candidate found after skipping Qwen. "
            "Set whisper_model in config.json to a Whisper id (e.g. distil-large-v3), "
            "or pass --repo / --whisper-size."
        )
    raise SystemExit(
        "No usable whisper_model in .user_prefs.json or config.json; set whisper_model or use --repo."
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Benchmark faster-whisper (CTranslate2) ASR (same defaults as Privox whisper backend)."
    )
    p.add_argument(
        "--audio",
        type=str,
        default="",
        help="WAV path (relative: try cwd, then BASE_DIR / install root).",
    )
    p.add_argument(
        "--synthetic-seconds",
        type=float,
        default=0.0,
        help="If >0 and no --audio, use Gaussian noise (latency smoke test only).",
    )
    p.add_argument("--whisper-size", type=str, default=DEFAULT_SIZE, help="Local folder models/whisper-<size>.")
    p.add_argument("--repo", type=str, default=DEFAULT_REPO, help="HF repo if no local model.bin.")
    p.add_argument(
        "--from-prefs",
        action="store_true",
        help=(
            "Resolve whisper_model via .user_prefs.json, then config.json, then default; "
            "skip Qwen entries and use the first Whisper (CT2) match."
        ),
    )
    p.add_argument("--device", type=str, default="cuda", choices=("cuda", "cpu"))
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--beam-size", type=int, default=5)
    return p


def main(argv: list[str] | None = None, base_dir: str | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    base_dir = base_dir or _default_base_dir()

    p = build_parser()
    args = p.parse_args(argv)

    if args.from_prefs:
        wz, rp = resolve_whisper_from_prefs(base_dir)
        args.whisper_size = wz
        args.repo = rp

    if args.device == "cuda":
        try:
            import ctranslate2

            if ctranslate2.get_cuda_device_count() < 1:
                print("No CUDA for CTranslate2; use --device cpu.", file=sys.stderr)
                return 2
        except Exception as e:
            print(f"CUDA check failed ({e}); try --device cpu.", file=sys.stderr)
            return 2

    if args.audio:
        resolved, tried = resolve_audio_path(args.audio, base_dir)
        if not resolved:
            print(f"Audio file not found: {args.audio!r}", file=sys.stderr)
            print("Tried:", file=sys.stderr)
            for t in tried:
                print(f"  {t}", file=sys.stderr)
            print(
                "Add the WAV under the current directory or project root, pass an absolute path, "
                "or use --synthetic-seconds for a quick latency smoke test.",
                file=sys.stderr,
            )
            return 1
        if resolved != os.path.normpath(os.path.join(os.getcwd(), args.audio)) and not os.path.isabs(args.audio):
            print(f"Using audio file: {resolved}", file=sys.stderr)
        audio = load_wav_mono_float32(resolved, SAMPLE_RATE)
    elif args.synthetic_seconds > 0:
        audio = synthetic_noise(args.synthetic_seconds, SAMPLE_RATE)
    else:
        print("Provide --audio path.wav or --synthetic-seconds N", file=sys.stderr)
        return 1

    duration_s = len(audio) / float(SAMPLE_RATE)
    model_path = resolve_model_path(base_dir, args.whisper_size, args.repo)

    from faster_whisper import WhisperModel

    is_gpu = args.device == "cuda"
    compute_type = "int8_float16" if is_gpu else "int8"

    t_load0 = time.perf_counter()
    try:
        model = WhisperModel(
            model_path,
            device=args.device,
            compute_type=compute_type,
            cpu_threads=4,
        )
    except Exception as e1:
        if is_gpu and compute_type == "int8_float16":
            print(f"int8_float16 failed ({e1}); retrying float16...", file=sys.stderr)
            model = WhisperModel(
                model_path,
                device=args.device,
                compute_type="float16",
                cpu_threads=4,
            )
        else:
            raise
    load_s = time.perf_counter() - t_load0

    transcribe_times: list[float] = []
    text_last = ""
    for _ in range(max(1, args.runs)):
        t0 = time.perf_counter()
        segments, info = model.transcribe(
            audio,
            task="transcribe",
            beam_size=args.beam_size,
            vad_filter=True,
            vad_parameters=dict(min_silence_duration_ms=500),
        )
        parts: list[str] = []
        for seg in segments:
            parts.append(seg.text)
        text_last = " ".join(parts).strip()
        transcribe_times.append(time.perf_counter() - t0)

    wall = transcribe_times[0]
    rtf = wall / duration_s if duration_s > 0 else float("nan")

    print("=== faster-whisper (CTranslate2) ASR benchmark ===")
    print(f"base_dir:        {base_dir}")
    print(f"model_path:      {model_path}")
    print(f"device:          {args.device}  compute_type: {compute_type}")
    print(f"audio_duration:  {duration_s:.3f} s  samples: {len(audio)}")
    print(f"model_load:      {load_s:.3f} s")
    print(f"transcribe(1st): {wall:.3f} s  RTF: {rtf:.3f}x  beam_size={args.beam_size}")
    if args.runs > 1:
        print(f"transcribe runs: {transcribe_times}")
    if info is not None:
        try:
            print(f"language:        {info.language}  (p={info.language_probability:.2f})")
        except Exception:
            pass
    print(f"chars (last):    {len(text_last)}")
    if text_last and len(text_last) < 500:
        print(f"text preview:    {text_last!r}")
    return 0

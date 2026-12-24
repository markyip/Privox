"""Qwen3-ASR through transcribe.cpp (ggml + CUDA) instead of PyTorch.

Measured on an RTX 4070 with Qwen3-ASR-1.7B (Dec 2026), same speech model both sides:
  - 3-6x faster per utterance (13 s clip: 0.26 s vs 1.37 s)
  - ~2.4 GB VRAM loaded vs ~4.7 GB for torch bf16
  - load from disk ~1.8 s; close() returns the VRAM (nothing kept in RAM)
  - transcripts identical or slightly better on Cantonese/English code-mix

Used automatically for the qwen_asr backend when all of these are present:
  - the `transcribe_cpp` Python binding (pure Python, PyPI `transcribe-cpp`)
  - a CUDA build of the native library: <install>/bin/transcribe-cuda/transcribe.dll,
    or PRIVOX_TRANSCRIBE_LIBRARY=<path to transcribe.dll>
    (build it with scripts/setup_transcribe_cpp.py; the published Windows wheel is
    Vulkan-only and hit a GPU device-lost fault on an RTX 4070, so it is not used)
  - a GGUF model: <install>/models/<asr name>-gguf/*.gguf, or PRIVOX_ASR_GGUF=<path>
Set PRIVOX_ASR_ENGINE=torch to force the PyTorch path.
"""

from __future__ import annotations

import glob
import importlib.util
import logging
import os
import sys
import threading

import numpy as np

_DLL_DIR_HANDLES = []  # keep add_dll_directory handles alive for the process lifetime
_lib_lock = threading.Lock()
_lib_ready = False


def engine_preference() -> str:
    """'auto' (default) or 'torch'."""
    v = (os.environ.get("PRIVOX_ASR_ENGINE") or "auto").strip().lower()
    return "torch" if v in ("torch", "pytorch", "transformers") else "auto"


def find_library(base_dir: str) -> str | None:
    env = (os.environ.get("PRIVOX_TRANSCRIBE_LIBRARY") or "").strip()
    if env:
        return env if os.path.isfile(env) else None
    cand = os.path.join(base_dir, "bin", "transcribe-cuda", "transcribe.dll")
    return cand if os.path.isfile(cand) else None


def find_gguf(base_dir: str, asr_name: str) -> str | None:
    env = (os.environ.get("PRIVOX_ASR_GGUF") or "").strip()
    if env:
        return env if os.path.isfile(env) else None
    folder = os.path.join(base_dir, "models", f"{asr_name}-gguf")
    hits = sorted(glob.glob(os.path.join(folder, "*.gguf")))
    if not hits:
        return None
    # Prefer Q8_0 (same accuracy as BF16 at half the size), then whatever is there.
    for h in hits:
        if "q8_0" in os.path.basename(h).lower():
            return h
    return hits[0]


def binding_installed() -> bool:
    return importlib.util.find_spec("transcribe_cpp") is not None


def resolve(base_dir: str, asr_name: str) -> tuple[str, str] | None:
    """(library_path, gguf_path) when the transcribe.cpp engine can be used, else None."""
    if engine_preference() == "torch":
        return None
    lib = find_library(base_dir)
    gguf = find_gguf(base_dir, asr_name)
    if not lib or not gguf or not binding_installed():
        return None
    return lib, gguf


def _prepare_library(lib_path: str) -> None:
    """Point the binding at our CUDA build and make its DLL dependencies findable.

    ggml-cuda.dll needs cudart64_12 / cublas64_12 / cublasLt64_12. PyTorch's wheel already
    ships those in torch/lib, so reuse them instead of bundling a second copy.
    """
    global _lib_ready
    with _lib_lock:
        if _lib_ready:
            return
        os.environ["TRANSCRIBE_LIBRARY"] = lib_path
        if sys.platform == "win32":
            dirs = [os.path.dirname(os.path.abspath(lib_path))]
            spec = importlib.util.find_spec("torch")
            if spec and spec.origin:
                dirs.append(os.path.join(os.path.dirname(spec.origin), "lib"))
            cuda_path = os.environ.get("CUDA_PATH")
            if cuda_path:
                dirs.append(os.path.join(cuda_path, "bin"))
            for d in dirs:
                if os.path.isdir(d):
                    try:
                        _DLL_DIR_HANDLES.append(os.add_dll_directory(d))
                    except OSError:
                        pass
        _lib_ready = True


class TranscribeCppQwenASR:
    """Minimal ASR wrapper: load on construction, transcribe(), close() frees VRAM."""

    engine = "transcribe.cpp"

    def __init__(self, lib_path: str, gguf_path: str, backend: str = "cuda"):
        _prepare_library(lib_path)
        import transcribe_cpp  # noqa: deferred so the DLL search path is set first

        self.gguf_path = gguf_path
        self._tc = transcribe_cpp
        self._model = transcribe_cpp.Model(gguf_path, backend=backend)
        try:
            self._session = self._model.session()
        except Exception:
            self._model.close()
            raise

    def transcribe(self, audio: np.ndarray, context: str | None = None) -> str:
        if self._session is None:
            raise RuntimeError("transcribe.cpp ASR is closed")
        pcm = np.ascontiguousarray(np.asarray(audio, dtype=np.float32).reshape(-1))
        try:
            result = self._session.run(pcm, prompt=context or None)
        except self._tc.OutputTruncated as e:
            # Stopped early (token budget or repeating output): keep the text decoded so far.
            if e.partial_result is None:
                raise
            logging.warning("transcribe.cpp stopped early (%s); using the partial transcript.", type(e).__name__)
            result = e.partial_result
        return (result.text or "").strip()

    def cancel(self) -> None:
        try:
            if self._session is not None:
                self._session.cancel()
        except Exception:
            pass

    def close(self) -> None:
        sess, model = getattr(self, "_session", None), getattr(self, "_model", None)
        self._session = None
        self._model = None
        for obj in (sess, model):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    def __del__(self):
        self.close()

"""Decide whether a finished recording contains any speech before it reaches the ASR model.

Some fine-tuned models write a plausible sentence when they get silence or steady background
noise. ASR_LIBRARY entries marked "requires_speech" are only run when this check hears speech.
Any failure here counts as speech, so a broken check never swallows a dictation.
"""

from __future__ import annotations

import copy

import numpy as np

SAMPLE_RATE = 16000
# Short enough for one-syllable replies such as 「係」.
MIN_SPEECH_MS = 100
# Scan window by window so normal dictation stops at the first window that has speech.
_WINDOW_SAMPLES = 10 * SAMPLE_RATE
_NORMALIZED_PEAK = 0.5


class SpeechGate:
    """contains_speech(audio) backed by its own VAD state, separate from the live microphone VAD."""

    def __init__(self, detect):
        self._detect = detect

    @classmethod
    def from_silero(cls, model, get_speech_timestamps, threshold: float) -> "SpeechGate":
        # Silero keeps recurrent state in the model. A new recording can start while the last
        # one is being transcribed, so the gate must not share the live VAD's instance.
        own_model = copy.deepcopy(model).cpu()

        def detect(window: np.ndarray) -> bool:
            import torch

            with torch.no_grad():
                return bool(
                    get_speech_timestamps(
                        torch.from_numpy(window),
                        own_model,
                        threshold=threshold,
                        sampling_rate=SAMPLE_RATE,
                        min_speech_duration_ms=MIN_SPEECH_MS,
                    )
                )

        return cls(detect)

    def contains_speech(self, audio) -> bool:
        pcm = np.array(audio, dtype=np.float32).reshape(-1)
        peak = float(np.max(np.abs(pcm))) if len(pcm) else 0.0
        if peak <= 0.0:
            return False
        if self._scan(pcm):
            return True
        # Quiet microphones: try once more at a normal level before calling it silence.
        return peak < _NORMALIZED_PEAK and self._scan(pcm * (_NORMALIZED_PEAK / peak))

    def _scan(self, pcm: np.ndarray) -> bool:
        # Overlap by one second so a word on a window edge is still seen whole.
        step = _WINDOW_SAMPLES - SAMPLE_RATE
        for start in range(0, len(pcm), step):
            if self._detect(pcm[start : start + _WINDOW_SAMPLES]):
                return True
            if start + _WINDOW_SAMPLES >= len(pcm):
                break
        return False

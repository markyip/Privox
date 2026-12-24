# Refiner Improvement Plan — Formatting & Grammar Correction Efficiency

_Tracks the investigation into moving the refiner beyond instruction-based prompting: what was planned, what landed, what was measured, and what remains. Started 2026-07-02._

## Measurement baseline

All changes are gated by the regression eval harness (`pixi run eval-refiner`, cases in
`scripts/eval_cases.json`, results in `eval_results/`, before/after diffs via
`python scripts/eval_refiner.py --compare A.json B.json`). 25 cases covering: filler
removal (en/ja/ko/es/fr/de), grammar/tense, run-on re-punctuation, list auto-formatting,
spoken numbers/math/dates, Chinese Traditional/Simplified conversion, colloquial
Cantonese preservation, Cantonese+English code-mix, tone transforms, long-transcript
no-summarize, and hallucination/meta-commentary guards.

| Milestone | Pass rate | Latency (mean / median) | Notes |
|---|---|---|---|
| Shipped v1.4 behavior | 9/25 (36%) | 2.56 s / 2.27 s | Refiner output 100% degenerate; users silently got raw ASR text |
| + n_batch fix | 19/25 (76%) | 0.93 s / 0.69 s | LLM refinement actually working for the first time |
| + prefill restructure | 25/25 → 18/25 across runs | ~0.7–1.0 s / ~0.6 s | Remaining failures are a per-process "echo" mode (see below) |
| + static-prefix + overrides-last | 25/25 → 20/25 across runs | 0.39 s / 0.34 s | Prefix cache: p95 1.9 s → 0.45 s; echo mode still flips per process |
| + ITN/filler offload + echo-retry | 25/25, 25/25, 23/25 across runs | 0.40 s / 0.32 s | Echo damage neutralized for deterministic classes; retry net for the rest |
| + retry on empty/degenerate too | 25/25 × 4 consecutive runs | 0.42 s / ~0.34 s | Bad-process empty-body path now routed through the same retry |

## Implemented

### 0a. Fix: committed SyntaxError broke launch from source ✅
Commit 54f48b5 pasted the Windows anti-throttling psutil block into the middle of
`_sanitize_user_site_paths()` (`src/voice_input.py`), so HEAD could not compile or run.
Restored the function; moved the block after it.

### 0b. Fix: n_batch=256 made the refiner 100% degenerate (critical) ✅
With llama-cpp-python 0.3.20 + Gemma 4 E2B/E4B UD-Q4_K_XL GGUFs, `n_batch=256`
(set unconditionally by the turboquant profile) makes every multi-chunk prompt
degenerate into endless `<unused24>` tokens. The degeneracy guard then silently fell
back to the raw transcript — so the shipped refiner never refined anything.
Empirically verified: 128 / 512 / 1024 are all clean; only 256 is poisoned;
`n_ubatch=256` does not fix it. `GrammarChecker.load_model` now uses 512
(128 cap for ≤8.5 GB cards). **Do not reintroduce 256.**

### 0c. Fix: zhconv corrupted Japanese output ✅
`_apply_chinese_output_script` converted Japanese kanji with zhconv (会議 → 會議).
Now skips any text containing kana.

### 1. Eval harness (quality + latency) ✅
`scripts/eval_refiner.py` + `scripts/eval_cases.json` + `pixi run eval-refiner`.
Drives the real `GrammarChecker.correct()` path (sets `PRIVOX_ENGINE_MODE=1` to bypass
the single-instance mutex). Scores regex must_include/must_exclude, similarity vs
expected, and length-ratio guards; records per-case latency; `--no-llm` self-test mode;
`--compare` for before/after; `--label` to tag runs.

### 2. Prefill + stop-token restructure ✅
All chat templates now end the assistant turn prefilled with `<refined>`, generation
stops at `</refined>`, and prompts are tokenized explicitly with `add_bos=True,
special=True` (fixes the Gemma raw-path BOS hazard the old code worked around with
`chat_format="gemma"` + `create_chat_completion`). The completion IS the refined body —
prompt echo before the tag is structurally impossible. Deleted ~150 lines of recovery
heuristics (`_fallback_extract_refined_body`, `_strip_critical_rules_echo`,
`_looks_like_prompt_echo`, the two-stage Gemma retry, and the tag-regex extraction
chain). `_validate_output` and `_strip_meta_commentary` remain as the safety net.

### 3. Prompt-lookup speculative decoding ❌ (evaluated, rejected)
`LlamaPromptLookupDecoding` as `draft_model` is broken in llama-cpp-python 0.3.20:
it forces `logits_all` but the scores buffer stays `n_batch`-sized → broadcast crash.
Working around it with explicit `logits_all=True` costs **+4.4 GiB RSS** (the scores
buffer is `n_ctx × n_vocab` float32; Gemma's vocab is 262k) and showed **no end-to-end
latency improvement** (full-logits copying eats the drafting gains). Not shippable on
this stack; a comment in `_safe_llama_init` documents the finding. Revisit only if
llama-cpp-python fixes the draft-model path to not require logits_all.

### 4. Static-prefix prompt restructure for KV cache reuse ✅
Prompts are now ordered by stability so llama.cpp's automatic longest-common-prefix KV
reuse (`Llama.generate`) skips re-evaluating unchanged tokens on consecutive dictations:
1. Static header + `CRITICAL_RULES` + generic example (byte-identical every request)
2. Settings block — dictionary, user instructions, persona/tone overrides (stable per Settings)
3. Per-language few-shots (stable across same-language dictations)
4. Per-request directives (language hints, script preference, code-mix/Cantonese
   detection) moved to the **user turn**, followed by the transcript.

Also removed in the process: `CRITICAL_RULES` was previously embedded **twice** per
prompt (~700 duplicated tokens), and the separate >300-char "compact prompt" variant
(which broke prefix stability) is gone — one unified prompt fits n_ctx=8192.

**Hard-won ordering constraint:** persona/tone overrides must stay **last** in the
system prompt. Placing them mid-prompt (first attempt) made tone/persona cases echo the
input (16/25). Final order: static rules → per-language few-shots → settings/overrides.

### 5. Deterministic ITN + filler offload ✅
Work the LLM was begged to do (and intermittently didn't) now runs deterministically,
both pre-LLM (so even a transcript echo is already clean) and post-LLM in
`_finalize_refiner_text`:
- **Multilingual filler strip**: `_remove_spoken_fillers` extended beyond English to
  fr (euh/heu), de (ähm/äh/mhm), es (leading eh), ja (あのー/えーと/えっと …),
  ko (leading 어/음), zh/yue (leading 呃/嗯). Ambiguous words strip utterance-initial only.
- **CJK ITN** (`_convert_cjk_spoken_numbers` / `_convert_ko_spoken_numbers`):
  zh spoken math → symbols (三加五等於八 → 3 + 5 = 8, operators 加減乘除, equality
  等於/係/是/得), digit-led 萬/億 quantities → digits (一千五百萬 → 1,500萬 — idioms
  like 千萬唔好 are protected by requiring a leading digit numeral), ja kanji numerals
  before counters when kana present (三時 → 3時), ko native numerals before 시
  (세 시 → 3시). Chinese numeral parser handles positional forms, 零 place-skipping
  (一百零五 = 105) and colloquial shorthand (一千五 = 1500).

### 5b. Verbatim-echo / empty-body retry (safety net) ✅
The quantized model has a **per-process** failure mode where it copies the transcript
instead of refining (deterministic within a process, flips across launches — GPU kernel
selection shifts logits enough to flip near-tied continuations, even at temp 0.0).
Since a legitimate "nothing to change" pass still adds punctuation/capitalization, an
exact case-insensitive echo is a reliable failure signal → retry once with an anti-echo
nudge at temp ≥ 0.5. With non-default persona/tone (where a transform is mandatory),
echo-plus-terminal-punctuation also counts as echo. If the retry still echoes, the echo
is accepted (input may genuinely need no changes). The degeneracy and empty-response
paths route through the same retry instead of returning the transcript immediately —
in bad processes the model often emits the closing tag instantly (empty body), which
previously bypassed the retry entirely. Additional guard: kana-in/no-kana-out output
(spurious ja→zh rewrite) is rejected by `_validate_output`.

Diagnostic env toggles added along the way: `PRIVOX_REFINER_RESET_CTX=1` (force full
prompt re-eval per call — tested, does NOT fix the bad mode, confirming the KV prefix
cache is innocent) and `PRIVOX_REFINER_SWA_FULL=1` (llama.cpp full-size SWA cache).

### 6. Echo / degeneracy root causes (2026-12) ✅
The "per-process echo mode" was three configuration bugs, found by reproducing it under CPU
load (a busy CPU made it far more frequent: one full run fell to 17/28):
- **Wrong chat template.** Gemma 4 uses `<|turn>role ... <turn|>` special tokens and has a
  system role. The prompt used Gemma 3's `<start_of_turn>`/`<end_of_turn>`, which Gemma 4
  tokenizes as 7 plain-text pieces each, so the model never saw a real chat turn. New
  `prompt_type: "gemma4"`.
- **Block 0 on the CPU.** `n_gpu_layers: 42` offloads the output layer + 41 of 42 blocks
  ("offloaded 42/43 layers"), leaving one block on the CPU. Now 43.
- **Multi-ubatch prompt eval.** Not only n_batch=256: 512 and 1024 also degenerate
  (`<unused*>` / empty tokens until max_tokens) in roughly 1 of 4-6 processes. The ~1.8k-token
  prompt now runs as one ubatch (`n_batch = n_ubatch = 2048`, cards >= 11.5 GB; ~+1.7 GB VRAM,
  override with `PRIVOX_REFINER_N_BATCH`).

Result: 28/28 in 3 idle + 8 CPU-loaded full runs (was failing 3 of 4 loaded runs), median
0.35 s -> 0.28 s. Also added: early abort on runaway generation (32 empty tokens in a row,
whitespace-only, or past the hallucination guard's length) -- the old ~11 s Concise stall.
Tried and rejected: llama-cpp-python 0.3.38 (no fix, new grammar regression), flash attention,
disabling CUDA graphs, n_threads=1, deterministic KV-prefix snapshots, recomputing the prefix on
retry.

### 7. Guardrail and settings wiring (2026-12) ✅
- `_strip_meta_commentary` only cuts a line that talks about the editing itself, and never one the speaker said.
- Preambles are rejected by one narrow pattern; "Here is the plan" and "I can come at 3" are kept.
- The prompt says the transcript is data, and `_answers_the_speaker` rejects an answer to a dictated question.
- The dictionary has its own prompt block and also goes to speech recognition and the translate prompt.
- `is_summary_mission` looks only at the tone and the user's instructions, not at dictionary words.
- 13 new eval cases (41 in total) and `tests/settings_wiring_test.py`, which needs no model.

Result: 41/41 on an RTX 4070, median 0.28 s.

## Planned / remaining

### Prompt slimming after ITN offload
CRITICAL RULES 6/10/11/12 and the per-language numbers few-shots are now largely
redundant with the deterministic pass; trimming them shrinks prefill further. Do this
as its own measured step — rules also steer cases the ITN tables don't cover yet
(en spoken dates/times, uncovered locales).

### ~~Known open issue: en_tone_concise runaway (~10 s)~~ fixed, see section 6
With Concise tone (temp 0.0) one eval case intermittently generates to max_tokens and
gets discarded by the hallucination guard, then rescued by the echo-retry. Root cause
not yet found (pre-dates all changes; visible in the first baseline run). Candidates:
repeat_penalty interaction at temp 0, or the Concise overlay conflicting with the
no-summarize rule.

### Later candidates (from the original investigation, not yet scheduled)
- **LoRA fine-tune** of the refiner on transcript→refined pairs to bake rules into
  weights and collapse the system prompt to one line.
- **Tiered fast path**: non-autoregressive punctuation/GEC model for default
  persona+tone English dictation; LLM reserved for tone/persona transforms.
- **GBNF grammar constraint** as a stricter alternative to prefill if tag discipline
  ever regresses.

## Verification checklist per change
1. `pixi run eval-refiner -- --label <tag>`
2. Compare against the previous best run: `python scripts/eval_refiner.py --compare <prev>.json <new>.json`
3. Watch for: pass-rate regression, latency regression, and new entries in the flaky set.

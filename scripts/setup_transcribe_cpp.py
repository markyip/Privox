"""Build transcribe.cpp (CUDA, shared) and fetch the Qwen3-ASR GGUF for Privox.

Privox then runs Qwen3-ASR through transcribe.cpp instead of PyTorch (see
src/transcribe_cpp_asr.py): ~3-6x faster ASR and ~2 GB less VRAM while loaded.

Usage (from the Privox folder):
    pixi run setup-transcribe-cpp            # build + download 1.7B Q8_0
    pixi run setup-transcribe-cpp --skip-build
    pixi run setup-transcribe-cpp --model qwen3-asr-0.6b
    pixi run setup-transcribe-cpp --skip-build --model qwen3-asr-1.7b-cantonese-hk

Needs: git, Visual Studio 2022 Build Tools (C++), CUDA Toolkit 12.x, cmake + ninja
(from the Pixi env or PATH). Output:
    bin/transcribe-cuda/transcribe.dll   (ggml linked in statically)
    models/<model>-gguf/<file>.gguf
The binding version in pixi.toml (transcribe-cpp) must match TAG below.
"""

from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request

TAG = "v0.6.0"
REPO = "https://github.com/handy-computer/transcribe.cpp.git"
GGUFS = {
    "qwen3-asr-1.7b": "https://huggingface.co/handy-computer/Qwen3-ASR-1.7B-gguf/resolve/main/Qwen3-ASR-1.7B-Q8_0.gguf",
    "qwen3-asr-0.6b": "https://huggingface.co/handy-computer/Qwen3-ASR-0.6B-gguf/resolve/main/Qwen3-ASR-0.6B-Q8_0.gguf",
    "qwen3-asr-1.7b-cantonese-hk": "https://huggingface.co/koelony/Qwen3-ASR-1.7B-Cantonese-HK-GGUF/resolve/main/transcribe-cpp/Qwen3-ASR-1.7B-Cantonese-HK-transcribe-cpp-Q8_0.gguf",
}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_vcvars() -> str | None:
    vswhere = os.path.join(
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        "Microsoft Visual Studio", "Installer", "vswhere.exe",
    )
    if os.path.isfile(vswhere):
        try:
            inst = subprocess.check_output(
                [vswhere, "-latest", "-products", "*", "-requires",
                 "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
                text=True,
            ).strip()
            cand = os.path.join(inst, "VC", "Auxiliary", "Build", "vcvars64.bat")
            if inst and os.path.isfile(cand):
                return cand
        except Exception:
            pass
    for pat in (r"C:\Program Files*\Microsoft Visual Studio\*\*\VC\Auxiliary\Build\vcvars64.bat",):
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return None


def find_cuda() -> str | None:
    """Newest CUDA 12.x toolkit. CUDA_PATH alone is not trusted: VS 2022's STL needs >= 12.4."""
    roots = set()
    for key in ("CUDA_PATH", "CUDA_HOME"):
        if os.environ.get(key):
            roots.add(os.path.normpath(os.environ[key]))
    for nvcc in glob.glob(r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.*\bin\nvcc.exe"):
        roots.add(os.path.normpath(os.path.dirname(os.path.dirname(nvcc))))

    def ver(root: str) -> tuple[int, ...]:
        name = os.path.basename(root).lstrip("v")
        try:
            return tuple(int(x) for x in name.split("."))
        except ValueError:
            return (0,)

    ok = [r for r in roots if os.path.isfile(os.path.join(r, "bin", "nvcc.exe")) and ver(r)[:1] == (12,)]
    return max(ok, key=ver) if ok else None


def _replace_once(path: str, old: str, new: str) -> None:
    with open(path, encoding="utf-8") as f:
        s = f.read().replace("\r\n", "\n")
    if s.count(old) != 1:
        sys.exit(f"Patch target not found exactly once in {path}: {old!r}")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(s.replace(old, new))


def patch_single_dll(src: str) -> None:
    """Link ggml statically into one transcribe.dll.

    Upstream's shared build ships ggml.dll / ggml-base.dll / ggml-cuda.dll next to
    transcribe.dll. llama-cpp-python (the refiner) loads its own DLLs with those same
    names first, and Windows reuses an already-loaded module by name, so transcribe.dll
    would bind to llama's ggml and fail with WinError 127. A single DLL avoids that.
    """
    _replace_once(
        os.path.join(src, "CMakeLists.txt"),
        'set(BUILD_SHARED_LIBS ${TRANSCRIBE_BUILD_SHARED} CACHE BOOL "" FORCE)',
        'set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)  # privox: static ggml inside transcribe.dll',
    )
    _replace_once(os.path.join(src, "src", "CMakeLists.txt"), "add_library(transcribe\n", "add_library(transcribe SHARED\n")



def build(out_dir: str, cuda_arch: str) -> None:
    vcvars, cuda = find_vcvars(), find_cuda()
    if not vcvars:
        sys.exit("Visual Studio 2022 C++ Build Tools not found (vcvars64.bat).")
    if not cuda:
        sys.exit("CUDA Toolkit 12.x not found (nvcc.exe).")
    work = tempfile.mkdtemp(prefix="privox-tc-")
    src, bld = os.path.join(work, "src"), os.path.join(work, "build")
    try:
        print(f"Cloning transcribe.cpp {TAG} ...")
        subprocess.check_call(["git", "clone", "--depth", "1", "--branch", TAG, REPO, src])
        patch_single_dll(src)
        env_bin = os.path.join(sys.prefix, "Library", "bin")  # pixi env: cmake/ninja
        cmd = os.path.join(work, "build.cmd")
        with open(cmd, "w", encoding="ascii") as f:
            f.write("@echo off\r\n")
            f.write(f'call "{vcvars}" >nul || exit /b 1\r\n')
            f.write(f'set "CUDA_PATH={cuda}"\r\n')
            f.write(f'set "PATH={env_bin};{cuda}\\bin;%PATH%"\r\n')
            f.write(
                f'cmake -B "{bld}" -S "{src}" -G Ninja -DCMAKE_BUILD_TYPE=Release '
                "-DTRANSCRIBE_CUDA=ON -DTRANSCRIBE_BUILD_SHARED=ON "
                "-DTRANSCRIBE_BUILD_TESTS=OFF -DTRANSCRIBE_BUILD_EXAMPLES=OFF "
                f'-DCMAKE_CUDA_ARCHITECTURES="{cuda_arch}" -DCMAKE_CUDA_COMPILER="{cuda}\\bin\\nvcc.exe" '
                '-DCMAKE_CUDA_FLAGS="-allow-unsupported-compiler" || exit /b 1\r\n'
            )
            f.write(f'cmake --build "{bld}" -j {os.cpu_count() or 8} || exit /b 1\r\n')
        print("Building (CUDA kernels take a few minutes) ...")
        subprocess.check_call(["cmd", "/c", cmd])
        shutil.rmtree(out_dir, ignore_errors=True)
        os.makedirs(out_dir, exist_ok=True)
        dlls = glob.glob(os.path.join(bld, "bin", "*.dll"))
        if not any(os.path.basename(d) == "transcribe.dll" for d in dlls):
            sys.exit("Build finished but transcribe.dll was not produced.")
        for d in dlls:
            shutil.copy2(d, out_dir)
        print(f"Installed {len(dlls)} DLLs into {out_dir}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def download(model: str) -> None:
    url = GGUFS[model]
    out_dir = os.path.join(ROOT, "models", f"{model}-gguf")
    out = os.path.join(out_dir, url.rsplit("/", 1)[1])
    if os.path.isfile(out) and os.path.getsize(out) > 100 * 1024 * 1024:
        print(f"GGUF already present: {out}")
        return
    os.makedirs(out_dir, exist_ok=True)
    tmp = out + ".part"
    print(f"Downloading {url} ...")
    with urllib.request.urlopen(url) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, length=8 * 1024 * 1024)
        expected = int(r.headers.get("Content-Length") or 0)
    if expected and os.path.getsize(tmp) != expected:
        got = os.path.getsize(tmp)
        os.remove(tmp)
        sys.exit(f"Download incomplete ({got} of {expected} bytes). Run the command again.")
    with open(tmp, "rb") as f:
        if f.read(4) != b"GGUF":
            os.remove(tmp)
            sys.exit("Downloaded file is not a GGUF.")
    os.replace(tmp, out)
    print(f"Saved {out}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--model", choices=sorted(GGUFS), default="qwen3-asr-1.7b")
    ap.add_argument("--skip-build", action="store_true")
    ap.add_argument("--skip-download", action="store_true")
    ap.add_argument("--cuda-arch", default="75;86;89", help='e.g. "89" for RTX 40xx only')
    a = ap.parse_args()
    if not a.skip_build:
        build(os.path.join(ROOT, "bin", "transcribe-cuda"), a.cuda_arch)
    if not a.skip_download:
        download(a.model)


if __name__ == "__main__":
    main()

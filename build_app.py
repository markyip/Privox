import glob
import os
import site
import shutil
import sys
import time


def _drop_user_site_from_sys_path() -> None:
    """Use Pixi/env site-packages only for the build. A user-site PyInstaller under
    %APPDATA%\\Python\\... can win on some setups and then fail (e.g. altgraph → pkg_resources).
    """
    try:
        usp = site.getusersitepackages()
    except Exception:
        return
    if not usp or not isinstance(usp, str):
        return
    usp_key = os.path.normcase(os.path.abspath(usp))
    sys.path[:] = [
        p
        for p in sys.path
        if os.path.normcase(os.path.abspath(p)) != usp_key
    ]


_drop_user_site_from_sys_path()

import PyInstaller.__main__


def _collect_zhconv_pyinstaller_args():
    """Only pass --hidden-import=zhconv if the build interpreter can import it (PyInstaller validates the name)."""
    try:
        import zhconv  # noqa: F401
    except ImportError:
        print(
            "WARNING: zhconv not installed in this Python — skipping --hidden-import=zhconv. "
            "Chinese script post-processing will rely on the Pixi env after install, or run: "
            "pixi run python build_app.py",
            file=sys.stderr,
        )
        return []
    return ["--hidden-import=zhconv"]


def _require_dist_not_running():
    """Stop with a message if dist/Privox.exe is running. Other Privox copies are left alone."""
    exe = os.path.join("dist", "Privox.exe")
    if os.path.exists(exe):
        try:
            os.remove(exe)
        except PermissionError:
            sys.exit(f"{os.path.abspath(exe)} is in use. Close it, then build again.")


_require_dist_not_running()

# Clean previous builds
if os.path.exists('build'):
    shutil.rmtree('build', ignore_errors=True)
if os.path.exists('dist'):
    # Retry once in case AV/file indexer briefly holds a handle.
    shutil.rmtree('dist', ignore_errors=True)
    if os.path.exists('dist'):
        time.sleep(1.0)
        shutil.rmtree('dist', ignore_errors=True)

# The installer runs a pinned Pixi (PIXI_RELEASE_TAG in src/bootstrap.py). A newer Pixi can rewrite
# pixi.lock with a renamed platform; the pinned one then installs an EMPTY environment and reports success.
with open('pixi.lock', encoding='utf-8') as _lock:
    if '\n- name: win-64\n' not in _lock.read(4096):
        sys.exit("pixi.lock was rewritten by a newer Pixi. Restore it from git before building.")

print("Starting PyInstaller Build...")

_pyinstaller_argv = [
    'src/bootstrap.py',
    '--name=Privox',
    '--onefile',
    '--clean',
    '--noconsole',
    '--noupx', # Disabling UPX often reduces false positives from AV
    '--icon=assets/privox.ico',
    '--add-data=assets;assets',
    '--add-data=src;src',
    '--add-data=pixi.toml;.',
    '--add-data=pixi.lock;.',
    '--add-data=uninstall.bat;.',
    '--add-data=config.json;.',
    # Embed Windows metadata to reduce AV false positives
    '--version-file=version_info.txt',
    '--manifest=assets/privox.manifest',
    
    # Core Application (NOT bundled as binary, but as data for system-python launch)
    # '--hidden-import=voice_input',
    
    # Dependencies to Bundle (Lite but functional)
    # '--hidden-import=pystray',
    # '--hidden-import=pystray._win32',
    # '--hidden-import=sounddevice',
    # '--hidden-import=PIL',
    
    # Explicit Exclusions (Heavy Libs handled by Bootstrap)
    '--exclude-module=torch',
    '--exclude-module=torchaudio',
    '--exclude-module=torchvision',
    '--exclude-module=nvidia',
    '--exclude-module=caffe2',
    '--exclude-module=triton',
    '--exclude-module=matplotlib',
    '--exclude-module=pandas',
    '--exclude-module=scipy',
    '--exclude-module=transformers', 
    '--exclude-module=faster_whisper',
    '--exclude-module=ctranslate2',
    '--exclude-module=tokenizers',
    '--exclude-module=onnxruntime',
    # llama_cpp runtime is installed into Pixi env from bundled wheels/ at first-run model setup.
    # Keep bootstrap lean: do not embed llama_cpp package or lib/*.dll into Privox.exe.
    '--exclude-module=PIL',
    '--exclude-module=pystray',
    '--exclude-module=sounddevice',
    '--exclude-module=pynput',
    '--exclude-module=pyperclip',
    '--exclude-module=huggingface_hub',
    '--clean',
]

# scripts/ contains dev-only diagnostics, but install_llama_cuda.py is required for fallback compilation.
if os.path.isdir("scripts"):
    _pyinstaller_argv.append("--add-data=scripts;scripts")

# The installer tries every bundled wheel, newest first, so embed only the tested version.
_LLAMA_WHEELS = glob.glob("wheels/llama_cpp_python-0.3.20-*.whl")
_TRANSCRIBE_DLL = "bin/transcribe-cuda/transcribe.dll"
if not _LLAMA_WHEELS:
    print("WARNING: no llama_cpp_python 0.3.20 wheel in wheels/; new installs will look for one online.", file=sys.stderr)
for _whl in _LLAMA_WHEELS:
    _pyinstaller_argv.append(f"--add-data={_whl};wheels")
if os.path.isfile(_TRANSCRIBE_DLL):
    _pyinstaller_argv.append("--add-data=bin/transcribe-cuda;bin/transcribe-cuda")
else:
    print(
        "WARNING: bin/transcribe-cuda/transcribe.dll is missing; new installs will use the slower PyTorch "
        "speech engine. Build it with: pixi run --frozen setup-transcribe-cpp --skip-download",
        file=sys.stderr,
    )

_pyinstaller_argv.extend(_collect_zhconv_pyinstaller_args())

PyInstaller.__main__.run(_pyinstaller_argv)

print("Build Complete. Executable is in 'dist/Privox.exe'")

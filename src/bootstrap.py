import os
import shutil
import sys
import subprocess
import time
import ctypes
import zipfile
import urllib.request
import json
import winreg

import models_config

# --- 0. Hard Environment Isolation (MUST BE FIRST) ---
os.environ["PYTHONNOUSERSITE"] = "1"
import site
site.ENABLE_USER_SITE = False

if sys.platform == 'win32':
    # Ensure taskbar shows correct icon by setting AppUserModelID
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("markyip.privox.installer.v1")
    except Exception:
        pass

    # Inject pixi environment DLL paths if already present
    env_path = os.path.join(os.getcwd(), ".pixi", "envs", "default")
    dll_path = os.path.join(env_path, "Library", "bin")
    if os.path.exists(dll_path):
        os.add_dll_directory(dll_path)

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QProgressBar, QPlainTextEdit,
    QStackedWidget, QFileDialog, QFrame, QDialog,
)
from PySide6.QtGui import QIcon, QFont, QColor, QPalette
from PySide6.QtCore import Qt, Signal, QObject, QThread

# --- Versioning ---
APP_VERSION = "1.6.1"  # Faster ASR, Cantonese (HK) model, translate hotkey (see RELEASE_NOTES.md)

# Disable Symlinks for Windows
os.environ["HF_HUB_DISABLE_SYMLINKS"] = "1"
os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

# Paths
if getattr(sys, 'frozen', False):
    EXE_DIR = os.path.dirname(sys.executable)
    BUNDLE_DIR = sys._MEIPASS
else:
    EXE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    BUNDLE_DIR = EXE_DIR


def _resolve_privox_runtime_root():
    """Folder that contains a Pixi env + src/voice_input.py (full tree).

    PyInstaller puts the exe in dist/Privox.exe while .pixi usually lives in the repo root.
    Without this, --run only looks next to the exe and fails even though `pixi run` works in dev.
    """
    start = os.path.normpath(EXE_DIR)
    cur = start
    for _ in range(10):
        pyw = os.path.join(cur, ".pixi", "envs", "default", "pythonw.exe")
        vinp = os.path.join(cur, "src", "voice_input.py")
        if os.path.isfile(pyw) and os.path.isfile(vinp):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return start


os.chdir(EXE_DIR)

class InstallWorker(QObject):
    finished = Signal(bool)
    log_signal = Signal(str)
    progress_signal = Signal(int)

    def __init__(self, target_dir):
        super().__init__()
        self.target_dir = os.path.normpath(target_dir)
        self.cancelled = False

    def stop(self):
        self.cancelled = True

    def run(self):
        try:
            if self.cancelled: return
            target_dir = self.target_dir
            target_exe = os.path.join(target_dir, "Privox.exe")
            
            self.log_signal.emit(f"Installing to {target_dir}...")
            self.progress_signal.emit(10)

            # 1. Install Files
            if not install_app_files(target_dir, self.log_signal.emit):
                if not self.cancelled:
                    self.finished.emit(False)
                return
            
            if self.cancelled: return
            self.progress_signal.emit(30)
            
            # 2. Pixi Setup
            pixi_exe = ensure_pixi(target_dir, self.log_signal.emit)
            if not pixi_exe or self.cancelled:
                if not self.cancelled:
                    self.finished.emit(False)
                return
                
            self.progress_signal.emit(40)
            self.log_signal.emit("Setting up environment (Pixi)...")
            
            success = run_pixi_install(self, pixi_exe, target_dir)
            if not success or self.cancelled:
                if not self.cancelled:
                    self.finished.emit(False)
                return

            # Silero VAD (torch.hub) imports `packaging`; Pixi conda/pypi merges can omit it from site-packages.
            self.log_signal.emit("Ensuring packaging (Silero VAD)...")
            pkg_ok = run_pixi_command(
                self,
                [
                    pixi_exe, "run", "python", "-m", "pip", "install",
                    "--no-input", "--no-cache-dir", "packaging>=23.0",
                ],
                cwd=target_dir,
            )
            if not pkg_ok or self.cancelled:
                if not self.cancelled:
                    self.log_signal.emit("Failed to install required package 'packaging' (Silero VAD).")
                    self.finished.emit(False)
                return
                
            if self.cancelled: return
            self.progress_signal.emit(80)

            # 3. Models
            self.log_signal.emit("Checking AI Models...")
            model_ok = run_pixi_command(self, [pixi_exe, "run", "python", "src/download_models.py"], cwd=target_dir)
            if not model_ok or self.cancelled:
                if not self.cancelled:
                    self.log_signal.emit("Model setup failed. Installation aborted.")
                    self.finished.emit(False)
                return

            verify_ok, verify_msg = verify_required_models(target_dir)
            if not verify_ok:
                self.log_signal.emit(f"Model verification failed: {verify_msg}")
                self.finished.emit(False)
                return
            self.log_signal.emit("Model verification passed.")
            
            if self.cancelled: return
            self.progress_signal.emit(95)
            register_uninstaller(target_dir, target_exe)
            
            self.progress_signal.emit(100)
            self.finished.emit(not self.cancelled)
            
        except Exception as e:
            self.log_signal.emit(f"Fatal Error: {e}")
            self.finished.emit(False)

def run_pixi_command(worker, cmd, cwd):
    try:
        process = subprocess.Popen(
            cmd, cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace',
            creationflags=subprocess.CREATE_NO_WINDOW
        )
        for line in process.stdout:
            if worker.cancelled:
                process.terminate()
                worker.log_signal.emit("Installation cancelled by user.")
                return False
            msg = line.strip()
            if msg:
                worker.log_signal.emit(msg)
        process.wait()
        return process.returncode == 0 and not worker.cancelled
    except Exception as e:
        worker.log_signal.emit(f"Command Error: {e}")
        return False


def _gguf_magic_ok(path: str) -> bool:
    """True if file looks like a GGUF container (not HTML error page / truncated stub)."""
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"GGUF"
    except OSError:
        return False


def verify_required_models(target_dir):
    """Ensure required ASR and refiner model files exist after setup."""
    try:
        cfg_path = os.path.join(target_dir, "config.json")
        if not os.path.exists(cfg_path):
            return False, "Missing config.json"

        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        grammar_file = cfg.get("grammar_file")
        # Default folder id — keep in sync with models_config.DEFAULT_ASR_WHISPER_MODEL
        whisper_model = cfg.get("whisper_model", models_config.DEFAULT_ASR_WHISPER_MODEL)
        asr_backend = cfg.get("asr_backend", "qwen_asr")
        if not grammar_file:
            return False, "Missing grammar_file in config.json"

        models_dir = os.path.join(target_dir, "models")
        grammar_path = os.path.join(models_dir, grammar_file)
        if not os.path.exists(grammar_path):
            return False, f"Missing refiner model file: {grammar_file}"
        if str(grammar_file).lower().endswith(".gguf"):
            if not _gguf_magic_ok(grammar_path):
                return (
                    False,
                    f"Refiner file is not a valid GGUF (bad header). Delete {grammar_file} and re-run "
                    "model setup or reinstall so it can re-download.",
                )
            min_b = models_config.refiner_gguf_min_complete_bytes(grammar_file)
            sz = os.path.getsize(grammar_path)
            if sz < min_b:
                exp_gib = min_b / (1024**3)
                return (
                    False,
                    f"Refiner model appears incomplete (~{sz / (1024 * 1024):.0f} MiB on disk; "
                    f"this preset needs about {exp_gib:.1f} GiB). Delete models/{grammar_file} "
                    "and run model setup again, or reinstall.",
                )
        elif os.path.getsize(grammar_path) < 256 * 1024 * 1024:
            return False, f"Refiner model too small/corrupt: {grammar_file}"

        whisper_dir = os.path.join(models_dir, f"whisper-{whisper_model}")
        if not os.path.isdir(whisper_dir):
            return False, f"Missing ASR directory: {os.path.basename(whisper_dir)}"

        # Faster-Whisper / CTranslate2 layout
        if os.path.exists(os.path.join(whisper_dir, "model.bin")):
            required = ["model.bin", "config.json", "tokenizer.json", "preprocessor_config.json"]
            missing = [p for p in required if not os.path.exists(os.path.join(whisper_dir, p))]
            if missing:
                return False, f"Missing ASR files in {os.path.basename(whisper_dir)}: {', '.join(missing)}"
            return True, "ok"

        # Hugging Face / Qwen-ASR / Transformers snapshot (download_models uses same whisper-* folder name)
        if os.path.exists(os.path.join(whisper_dir, "config.json")):
            return True, "ok"

        if asr_backend == "qwen_asr" and os.path.isdir(models_dir):
            for name in os.listdir(models_dir):
                if not name.startswith("whisper-"):
                    continue
                sub = os.path.join(models_dir, name)
                if os.path.isfile(os.path.join(sub, "config.json")):
                    return True, "ok"

        return False, f"ASR folder incomplete (need model.bin or Hugging Face config.json): {os.path.basename(whisper_dir)}"
    except Exception as e:
        return False, str(e)

class ModernDialog(QDialog):
    """Simplified ModernDialog for Bootstrap bootstrap to maintain standalone nature."""
    def __init__(self, parent=None, title="PRIVOX", message="", subtext="", buttons=["OK"]):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        
        self.container = QFrame()
        self.container.setStyleSheet("""
            QFrame {
                background-color: rgba(18, 18, 18, 0.98);
                border: 1px solid rgba(255, 255, 255, 0.1);
                border-radius: 16px;
            }
        """)
        container_layout = QVBoxLayout(self.container)
        container_layout.setContentsMargins(32, 28, 32, 28)
        container_layout.setSpacing(18)
        
        # Title Bar
        title_bar = QHBoxLayout()
        title_lbl = QLabel(title.upper())
        title_lbl.setStyleSheet("font-weight: 900; color: rgba(255, 255, 255, 0.4); font-size: 10px; letter-spacing: 2px; border: none;")
        title_bar.addWidget(title_lbl)
        title_bar.addStretch()
        
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(24, 24)
        close_btn.setStyleSheet("QPushButton { border: none; color: #666666; font-size: 14px; font-family: 'Segoe UI Symbol', 'Arial', sans-serif; background: transparent; } QPushButton:hover { color: #ffffff; }")
        close_btn.clicked.connect(self.reject)
        title_bar.addWidget(close_btn)
        container_layout.addLayout(title_bar)
        
        # Content
        msg_lbl = QLabel(message)
        msg_lbl.setStyleSheet("color: #ffffff; font-size: 16px; font-weight: 500; border: none;")
        msg_lbl.setWordWrap(True)
        container_layout.addWidget(msg_lbl)
        
        if subtext:
            sub_lbl = QLabel(subtext)
            sub_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.5); font-size: 13px; border: none;")
            sub_lbl.setWordWrap(True)
            container_layout.addWidget(sub_lbl)
        
        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(10)
        btn_layout.addStretch()
        
        for btn_text in buttons:
            btn = QPushButton(btn_text)
            btn.setMinimumHeight(42)
            btn.setMinimumWidth(100)
            btn.setCursor(Qt.PointingHandCursor)
            
            is_primary = btn_text in ["Save", "OK", "INSTALL", "Launch", "Yes"] or (btn_text == buttons[-1] and len(buttons) > 1)
            
            if is_primary:
                btn.setStyleSheet("""
                    QPushButton { background-color: #ffffff; color: #000000; border-radius: 8px; font-weight: 800; padding: 0 24px; font-size: 13px; }
                    QPushButton:hover { background-color: rgba(255, 255, 255, 0.85); }
                """)
            else:
                btn.setStyleSheet("""
                    QPushButton { background-color: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.1); color: #ffffff; border-radius: 8px; font-weight: 600; padding: 0 20px; font-size: 13px; }
                    QPushButton:hover { background-color: rgba(255, 255, 255, 0.1); border: 1px solid rgba(255, 255, 255, 0.2); }
                """)
            
            if btn_text in ["Yes", "OK", "INSTALL", "Launch"]:
                btn.clicked.connect(lambda ch=None, b=btn_text: self.done(1))
            else:
                btn.clicked.connect(self.reject)
            
            btn_layout.addWidget(btn)
        
        container_layout.addLayout(btn_layout)
        layout.addWidget(self.container)
        
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton and hasattr(self, 'drag_pos'):
            self.move(event.globalPosition().toPoint() - self.drag_pos)
            event.accept()


class InstallerGUI(QMainWindow):
    def __init__(self, mode="install"):
        super().__init__()
        self.mode = mode
        self.setWindowTitle("Privox " + ("Uninstall" if mode == "uninstall" else "Setup"))
        self.setFixedSize(700, 600) # Slightly larger for Swiss spacing
        
        # Favicon (prefer current app icon names; keep fallback order explicit)
        icon_candidates = (
            os.path.join(BUNDLE_DIR, "assets", "privox.ico"),
            os.path.join(BUNDLE_DIR, "assets", "app_icon.ico"),
            os.path.join(BUNDLE_DIR, "assets", "icon.ico"),  # legacy path
        )
        for icon_path in icon_candidates:
            if os.path.exists(icon_path):
                self.setWindowIcon(QIcon(icon_path))
                break
            
        # Absolute Frameless Window for Swiss Style
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint if mode == "uninstall" else Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        
        self.init_ui()
        self.load_styles()
        # Removed apply_mica_or_acrylic to prevent "Square Blur" artifacts on rounded corners.
        # We now rely solely on setAttribute(Qt.WA_TranslucentBackground) for transparency.

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self.drag_pos)
            event.accept()

    def showEvent(self, event):
        super().showEvent(event)
        # Removed apply_mica_or_acrylic

    def init_ui(self):
        self.main_container = QWidget()
        self.main_container.setObjectName("main_container")
        self.setCentralWidget(self.main_container)
        layout = QVBoxLayout(self.main_container)
        layout.setContentsMargins(0, 0, 0, 0)
        
        # Custom Title Bar
        title_bar = QWidget()
        title_bar.setFixedHeight(40)
        title_bar.setStyleSheet("background: transparent;")
        title_layout = QHBoxLayout(title_bar)
        title_layout.setContentsMargins(20, 0, 10, 0)
        
        win_title = QLabel("PRIVOX SETUP" if self.mode == "install" else "PRIVOX UNINSTALL")
        win_title.setStyleSheet("font-size: 10px; font-weight: 900; letter-spacing: 2px; color: rgba(255, 255, 255, 0.4);")
        title_layout.addWidget(win_title)
        title_layout.addStretch()
        
        btn_close = QPushButton("✕")
        btn_close.setFixedSize(30, 30)
        btn_close.setStyleSheet("QPushButton { background: transparent; color: rgba(255, 255, 255, 0.4); border: none; font-size: 14px; font-family: 'Segoe UI Symbol', 'Arial', sans-serif; } QPushButton:hover { color: #ff5555; }")
        btn_close.clicked.connect(self.close)
        title_layout.addWidget(btn_close)
        
        layout.addWidget(title_bar)
        
        self.stack = QStackedWidget()
        
        # Welcome Page
        self.page_welcome = QWidget()
        self.init_welcome_page()
        self.stack.addWidget(self.page_welcome)
        
        # Progress Page
        self.page_progress = QWidget()
        self.init_progress_page()
        self.stack.addWidget(self.page_progress)
        
        # Success Page
        self.page_success = QWidget()
        self.init_success_page()
        self.stack.addWidget(self.page_success)
        
        layout.addWidget(self.stack)
        
        # Bottom Bar
        self.bottom_bar = QFrame()
        self.bottom_bar.setObjectName("bottom_bar")
        self.bottom_bar.setFixedHeight(80)
        self.bottom_bar.setStyleSheet("QFrame#bottom_bar { background-color: rgba(20, 20, 20, 0.4); border-top: 1px solid rgba(255, 255, 255, 0.05); border-bottom-left-radius: 12px; border-bottom-right-radius: 12px; }")
        bottom_layout = QHBoxLayout(self.bottom_bar)
        bottom_layout.setContentsMargins(40, 0, 40, 0)
        bottom_layout.setSpacing(16)
        
        self.btn_cancel = QPushButton("CANCEL")
        self.btn_cancel.setObjectName("btn_cancel")
        self.btn_cancel.setFixedSize(120, 44)
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.setStyleSheet("QPushButton#btn_cancel { background-color: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.1); color: #ffffff; border-radius: 6px; font-weight: 800; font-size: 12px; } QPushButton#btn_cancel:hover { background-color: rgba(255, 255, 255, 0.1); }")
        
        self.btn_next = QPushButton("INSTALL")
        self.btn_next.setObjectName("btn_next")
        self.btn_next.setFixedSize(140, 44)
        self.btn_next.setCursor(Qt.PointingHandCursor)
        self.btn_next.setStyleSheet("QPushButton#btn_next { background-color: #ffffff; color: #000000; border-radius: 6px; font-weight: 800; font-size: 12px; } QPushButton#btn_next:hover { background-color: rgba(255, 255, 255, 0.9); }")
        self.btn_next.clicked.connect(self.start_install)
        
        self.btn_cancel.clicked.disconnect()
        self.btn_cancel.clicked.connect(self.on_cancel_clicked)
        
        bottom_layout.addStretch()
        bottom_layout.addWidget(self.btn_cancel)
        bottom_layout.addWidget(self.btn_next)
        
        layout.addWidget(self.bottom_bar)

    def load_styles(self):
        self.setStyleSheet("""
            QMainWindow {
                background: transparent;
            }
            QWidget#main_container { 
                background-color: rgba(18, 18, 18, 0.92); 
                border-radius: 12px;
                border: 1px solid rgba(255, 255, 255, 0.1);
            }
            QWidget { 
                color: #ffffff; 
                font-family: 'Inter', 'Segoe UI Variable Text', 'Segoe UI', Arial; 
            }
            QLabel#title { 
                font-size: 36px; 
                font-weight: 800; 
                letter-spacing: -1px; 
                color: #ffffff;
            }
            QLabel#desc { 
                color: rgba(255, 255, 255, 0.6); 
                font-size: 14px;
                line-height: 160%; 
            }
            QLineEdit { 
                background-color: rgba(255, 255, 255, 0.05); 
                border: 1px solid rgba(255, 255, 255, 0.1); 
                padding: 12px; 
                border-radius: 6px; 
                font-size: 13px;
            }
            QPushButton { 
                background-color: rgba(255, 255, 255, 0.05); 
                border: 1px solid rgba(255, 255, 255, 0.1); 
                border-radius: 6px; 
                padding: 10px; 
                font-weight: 800;
                font-size: 12px; 
                color: #ffffff; 
            }
            QPushButton:hover { 
                background-color: rgba(255, 255, 255, 0.1); 
                border: 1px solid rgba(255, 255, 255, 0.2);
            }
            QPushButton#btn_next { 
                background-color: #ffffff !important; 
                color: #000000 !important; 
                border: 1px solid #ffffff; 
                border-radius: 6px;
                font-weight: 900;
            }
            QPushButton#btn_next:hover { 
                background-color: rgba(255, 255, 255, 0.8) !important; 
            }
            QPushButton#btn_next:pressed {
                background-color: rgba(255, 255, 255, 0.6);
            }
            QPushButton#btn_next:disabled { 
                background-color: transparent !important; 
                border: 1px solid rgba(255, 255, 255, 0.1) !important; 
                color: rgba(255, 255, 255, 0.2) !important; 
            }
            QScrollBar:vertical {
                border: none;
                background: transparent;
                width: 10px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 0.1);
                min-height: 20px;
                border-radius: 5px;
                margin: 2px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(255, 255, 255, 0.2);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: transparent;
            }
            QPushButton#btn_cancel { 
                background-color: transparent; 
                border: 1px solid rgba(255, 255, 255, 0.3); 
                color: #ffffff; 
                font-weight: 800;
            }
            QPushButton#btn_cancel:hover {
                background-color: rgba(255, 255, 255, 0.05);
                border: 1px solid rgba(255, 255, 255, 0.5);
            }
            QProgressBar { 
                background-color: rgba(255, 255, 255, 0.05); 
                border: 1px solid rgba(255, 255, 255, 0.1); 
                border-radius: 6px; 
                height: 12px; 
                text-align: center; 
            }
            QProgressBar::chunk { 
                background-color: #ffffff;
                border-radius: 6px;
            }
            QPlainTextEdit { 
                background-color: rgba(0, 0, 0, 0.3); 
                border: 1px solid rgba(255, 255, 255, 0.05); 
                border-radius: 8px;
                font-family: 'Consolas', 'Cascadia Code', monospace; 
                font-size: 11px; 
                color: rgba(255, 255, 255, 0.4); 
                padding: 12px;
            }
        """)

    def init_welcome_page(self):
        layout = QVBoxLayout(self.page_welcome)
        layout.setContentsMargins(40, 40, 40, 40)
        layout.setSpacing(20)
        
        title = QLabel("Ready to Install" if self.mode == "install" else "Ready to Uninstall")
        title.setObjectName("title")
        layout.addWidget(title)
        
        desc_text = "Privox provides robust AI voice input while keeping your data private.\nThis setup will install the required models and dependencies."
        if self.mode == "uninstall":
            desc_text = "Uninstalling Privox will remove all local models, settings, and application files.\nYour custom prompts and dictionary will also be deleted."
            
        desc = QLabel(desc_text)
        desc.setObjectName("desc")
        desc.setWordWrap(True)
        layout.addWidget(desc)
        
        path_box = QFrame()
        path_box.setStyleSheet("background-color: transparent; border: none; border-radius: 12px;")
        path_layout = QVBoxLayout(path_box)
        path_layout.setContentsMargins(24, 24, 24, 24)
        
        path_label = QLabel("INSTALLATION DIRECTORY:" if self.mode == "install" else "DETECTION LOCATION:")
        path_label.setStyleSheet("color: rgba(255, 255, 255, 0.4); font-weight: 800; font-size: 11px; letter-spacing: 1px;")
        path_layout.addWidget(path_label)
        
        row = QHBoxLayout()
        self.path_edit = QLineEdit()
        default_path = os.path.join(os.environ.get('LOCALAPPDATA', 'C:'), "Privox")
        if self.mode == "uninstall":
            # In uninstall mode, try to detect where we are running from
            # If frozen (exe), we are likely in the install dir.
            if getattr(sys, 'frozen', False):
                default_path = os.path.dirname(sys.executable)
            else:
                default_path = EXE_DIR
            
            # Make Read Only for Uninstaller to prevent user error
            self.path_edit.setReadOnly(True)
            self.path_edit.setStyleSheet("color: rgba(255, 255, 255, 0.5); background-color: rgba(0, 0, 0, 0.2); border: 1px solid rgba(255, 255, 255, 0.05);")

        self.path_edit.setText(os.path.normpath(default_path))
        
        btn_browse = QPushButton("Browse...")
        btn_browse.setFixedSize(80, 34)
        btn_browse.clicked.connect(self.browse_path)
        
        # Hide browse button in uninstall mode
        if self.mode == "uninstall":
            btn_browse.setVisible(False)
        
        row.addWidget(self.path_edit)
        row.addWidget(btn_browse)
        path_layout.addLayout(row)
        
        layout.addWidget(path_box)
        layout.addStretch()

    def browse_path(self):
        path = QFileDialog.getExistingDirectory(self, "Select Install Folder", self.path_edit.text())
        if path:
            self.path_edit.setText(os.path.normpath(path))

    def init_progress_page(self):
        layout = QVBoxLayout(self.page_progress)
        layout.setContentsMargins(40, 40, 40, 40)
        
        title = QLabel("Installing..." if self.mode == "install" else "Uninstalling...")
        title.setObjectName("title")
        layout.addWidget(title)
        
        self.percent_label = QLabel("0%")
        self.percent_label.setObjectName("percent")
        self.percent_label.setAlignment(Qt.AlignRight)
        self.percent_label.setStyleSheet("font-size: 18px; font-weight: 800; color: #ffffff;")
        layout.addWidget(self.percent_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        layout.addWidget(self.progress_bar)
        
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFixedHeight(200)
        layout.addWidget(self.log_box)

    def init_success_page(self):
        layout = QVBoxLayout(self.page_success)
        layout.setContentsMargins(40, 40, 40, 40)
        layout.setAlignment(Qt.AlignCenter)
        
        title = QLabel("App Removed" if self.mode == "uninstall" else "Success!")
        title.setObjectName("title")
        title.setStyleSheet("color: #ffffff; font-size: 48px; font-weight: 800; letter-spacing: -2px;")
        layout.addWidget(title)
        
        desc_text = "Privox has been installed successfully."
        if self.mode == "uninstall":
            desc_text = "Privox has been removed from your system."
            
        desc = QLabel(desc_text)
        desc.setStyleSheet("font-size: 16px; color: rgba(255, 255, 255, 0.6);")
        layout.addWidget(desc)

    def start_install(self):
        raw_path = (self.path_edit.text() or "").strip()
        if not raw_path:
            dlg = ModernDialog(
                self,
                "Privox Setup",
                "Please choose an installation folder.",
                "The path cannot be empty. Use Browse… or enter a full folder path (for example under Local App Data).",
                buttons=["OK"],
            )
            dlg.exec()
            return
        norm = os.path.normpath(raw_path)
        self.path_edit.setText(norm)

        self.stack.setCurrentIndex(1)
        self.btn_next.setEnabled(False)
        self.btn_next.setText("INSTALLING...")
        self.btn_next.setCursor(Qt.ArrowCursor)
        # Keep cancel enabled to allow user to stop
        self.btn_cancel.setEnabled(True)
        self.btn_cancel.setText("CANCEL")
        
        self.thread = QThread()
        self.worker = InstallWorker(norm)
        self.worker.moveToThread(self.thread)
        
        self.thread.started.connect(self.worker.run)
        self.worker.finished.connect(self.on_finished)
        self.worker.log_signal.connect(self.append_log)
        self.worker.progress_signal.connect(self.update_progress)
        
        self.thread.start()

    def on_cancel_clicked(self):
        if hasattr(self, 'worker') and self.worker and self.thread.isRunning():
            dlg = ModernDialog(self, "Cancel Setup", "Are you sure you want to stop?", "Progress will be lost.", buttons=["No", "Yes"])
            if dlg.exec() == 1:
                self.worker.stop()
                self.close()
        else:
            self.close()

    def update_progress(self, val):
        self.progress_bar.setValue(val)
        self.percent_label.setText(f"{val}%")

    def append_log(self, text):
        self.log_box.appendPlainText(text)

    def on_finished(self, success):
        self.thread.quit()
        if success:
            self.stack.setCurrentIndex(2)
            self.btn_next.setText("Launch")
            self.btn_next.setEnabled(True)
            self.btn_next.clicked.disconnect()
            self.btn_next.clicked.connect(self.launch_app)
            self.btn_cancel.hide()
        else:
            if hasattr(self, 'worker') and self.worker.cancelled:
                self.close()
                return
            dlg = ModernDialog(
                self,
                "Error",
                "Setup failed.",
                "Please review the messages above in this window and try again.",
                buttons=["Close"],
            )
            dlg.exec()
            self.btn_next.setText("Failed")
            self.btn_next.setEnabled(False)
            self.btn_cancel.setEnabled(True)
            self.btn_cancel.setText("Close")

    def launch_app(self):
        target_exe = os.path.join(self.path_edit.text(), "Privox.exe")
        if os.path.exists(target_exe):
            subprocess.Popen([target_exe, "--run"], creationflags=subprocess.CREATE_NO_WINDOW)
        self.close()

# --- Helper Functions (Migrated from legacy bootstrap.py) ---

# pixi.lock in this repo is version 7 (Pixi >= 0.68). Older bundled pixi (e.g. 0.67)
# ignores the lock, tries to regenerate it, and often fails on conda-pypi mapping download.
PIXI_RELEASE_TAG = "v0.69.0"
PIXI_MIN_VERSION = (0, 68, 0)
PIXI_DOWNLOAD_URL = (
    f"https://github.com/prefix-dev/pixi/releases/download/{PIXI_RELEASE_TAG}/"
    "pixi-x86_64-pc-windows-msvc.zip"
)
_SUBPROC_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _parse_pixi_semver(pixi_exe: str) -> tuple[int, int, int] | None:
    try:
        proc = subprocess.run(
            [pixi_exe, "--version"],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=_SUBPROC_FLAGS,
        )
        line = (proc.stdout or proc.stderr or "").strip()
        for token in line.split():
            if token and token[0].isdigit():
                parts = token.split(".")
                nums = [int(p) for p in parts[:3] if p.isdigit()]
                while len(nums) < 3:
                    nums.append(0)
                return tuple(nums[:3])
    except Exception:
        pass
    return None


def _pixi_version_ok(ver: tuple[int, int, int] | None) -> bool:
    return ver is not None and ver >= PIXI_MIN_VERSION


def _download_pixi(pixi_dir: str, pixi_exe: str, log_cb) -> bool:
    log_cb(f"Downloading Pixi {PIXI_RELEASE_TAG}...")
    if not os.path.exists(pixi_dir):
        os.makedirs(pixi_dir)
    zip_path = os.path.join(pixi_dir, "pixi.zip")
    try:
        urllib.request.urlretrieve(PIXI_DOWNLOAD_URL, zip_path)
        log_cb("Extracting Pixi...")
        with zipfile.ZipFile(zip_path, "r") as zip_ref:
            zip_ref.extractall(pixi_dir)
        os.remove(zip_path)
        return os.path.exists(pixi_exe)
    except Exception as e:
        log_cb(f"Pixi download error: {e}")
        return False


def _upgrade_pixi(pixi_exe: str, log_cb) -> bool:
    cur = _parse_pixi_semver(pixi_exe)
    if _pixi_version_ok(cur):
        return True
    shown = ".".join(str(x) for x in cur) if cur else "unknown"
    need = ".".join(str(x) for x in PIXI_MIN_VERSION)
    log_cb(
        f"Upgrading Pixi ({shown} → {PIXI_RELEASE_TAG}; "
        f"pixi.lock v7 requires Pixi >={need})..."
    )
    try:
        proc = subprocess.run(
            [pixi_exe, "self-update"],
            capture_output=True,
            text=True,
            timeout=300,
            creationflags=_SUBPROC_FLAGS,
        )
        for line in (proc.stdout or "").splitlines():
            if line.strip():
                log_cb(line.strip())
        for line in (proc.stderr or "").splitlines():
            if line.strip():
                log_cb(line.strip())
    except Exception as e:
        log_cb(f"Pixi self-update failed: {e}")
    after = _parse_pixi_semver(pixi_exe)
    if _pixi_version_ok(after):
        log_cb(f"Pixi upgraded to {'.'.join(str(x) for x in after)}.")
        return True
    return False


def ensure_pixi(base_dir, log_cb):
    """Ensure a Pixi build that can read pixi.lock v7 (download or upgrade in-place)."""
    internal_dir = os.path.join(base_dir, "_internal")
    pixi_dir = os.path.join(internal_dir, "pixi")
    pixi_exe = os.path.join(pixi_dir, "pixi.exe")

    if os.path.exists(pixi_exe):
        if not _pixi_version_ok(_parse_pixi_semver(pixi_exe)):
            if not _upgrade_pixi(pixi_exe, log_cb):
                try:
                    os.remove(pixi_exe)
                except OSError:
                    pass
        if os.path.exists(pixi_exe) and _pixi_version_ok(_parse_pixi_semver(pixi_exe)):
            log_cb("Pixi detected.")
            return pixi_exe

    if not _download_pixi(pixi_dir, pixi_exe, log_cb):
        return None
    if not _pixi_version_ok(_parse_pixi_semver(pixi_exe)):
        _upgrade_pixi(pixi_exe, log_cb)
    if not os.path.exists(pixi_exe) or not _pixi_version_ok(_parse_pixi_semver(pixi_exe)):
        log_cb(
            f"Pixi {PIXI_RELEASE_TAG} or newer is required. "
            "Install manually: https://pixi.sh then run "
            f'pixi self-update && cd "{base_dir}" && pixi install --frozen'
        )
        return None
    log_cb("Pixi ready.")
    return pixi_exe


def run_pixi_install(worker, pixi_exe: str, target_dir: str) -> bool:
    """Install from the committed lock file without regenerating it (avoids conda-pypi mapping fetch)."""
    if run_pixi_command(worker, [pixi_exe, "install", "--frozen", "-v"], cwd=target_dir):
        return True
    worker.log_signal.emit("Retrying environment setup (Pixi self-update)...")
    run_pixi_command(worker, [pixi_exe, "self-update"], cwd=target_dir)
    if run_pixi_command(worker, [pixi_exe, "install", "--frozen", "-v"], cwd=target_dir):
        return True
    worker.log_signal.emit(
        "Pixi install failed. If you saw conda-pypi mapping / unexpected end of file: "
        f"open PowerShell, run: cd \"{target_dir}\"; "
        f".\\_internal\\pixi\\pixi.exe self-update; "
        f".\\_internal\\pixi\\pixi.exe install --frozen"
    )
    return False

def install_app_files(target_dir, log_cb):
    """ Copies the EXE and resources to the target directory. """
    try:
        exe_name = "Privox.exe"
        target_exe = os.path.join(target_dir, exe_name)
        if not os.path.exists(target_dir): os.makedirs(target_dir)
        
        current_exe = sys.executable
        log_cb("Preparing installation directory...")
        
        # Kill running instances
        try:
            my_pid = os.getpid()
            # Precisely target Privox background processes instead of all python.exe
            kill_cmd = (
                r"Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?\.exe$' "
                r"-and $_.CommandLine -match '(voice_input|privox_worker|gui_settings)\.py' } "
                r"| ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
            )
            subprocess.run(["powershell", "-Command", kill_cmd], creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=15)
            
            subprocess.run(["taskkill", "/F", "/IM", "Privox.exe", "/FI", f"PID ne {my_pid}"], creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=5)
            time.sleep(2.0)
        except: pass
        
        # Copy Core Files
        if os.path.normpath(current_exe) != os.path.normpath(target_exe):
            shutil.copy2(current_exe, target_exe)
        
        # Copy Configs
        for f in ["config.json", "pixi.toml", "pixi.lock", "uninstall.bat"]:
            src = os.path.join(BUNDLE_DIR, f)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(target_dir, f))

        # Copy Assets & Models
        for folder in ["models", "assets", "src", "scripts", "wheels", "bin"]:
            src = os.path.join(BUNDLE_DIR, folder)
            dst = os.path.join(target_dir, folder)
            if os.path.exists(src):
                log_cb(f"Syncing {folder}...")
                # use dirs_exist_ok=True to merge/overwrite files but keep existing user files
                try:
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                except Exception as e:
                    log_cb(f"Warning syncing {folder}: {e}")

        create_shortcut(target_exe, target_dir)
        
        # Register in Windows Settings (Add/Remove Programs)
        log_cb("Registering uninstaller...")
        register_uninstaller(target_dir, target_exe)
        
        return True
    except Exception as e:
        log_cb(f"Install error: {e}")
        return False


def create_shortcut(target_exe, target_dir):
    try:
        app_name = "Privox"
        # Since Privox.exe already has the icon bundled in, refer directly to it for the shortcut icon.
        icon_path = target_exe
        
        # 1. Start Menu Shortcut
        start_menu = os.path.join(os.environ['APPDATA'], 'Microsoft', 'Windows', 'Start Menu', 'Programs')
        if not os.path.exists(start_menu): os.makedirs(start_menu)
        create_lnk(target_exe, target_dir, icon_path, os.path.join(start_menu, f"{app_name}.lnk"))
        
        # 2. Startup Folder Shortcut (Auto-Launch)
        startup_folder = os.path.join(os.environ['APPDATA'], 'Microsoft', 'Windows', 'Start Menu', 'Programs', 'Startup')
        if not os.path.exists(startup_folder): os.makedirs(startup_folder)
        create_lnk(target_exe, target_dir, icon_path, os.path.join(startup_folder, f"{app_name}.lnk"))

    except Exception as e:
        print(f"Shortcut creation failed: {e}")


def create_lnk(target_exe, target_dir, icon_path, lnk_path):
    try:
        # Added --run flag to shortcut Arguments (NOT TargetPath)
        # oLink.WindowStyle = 7 ensures it runs minimized (hides initial flashes)
        vbs_script = f'Set oWS = WScript.CreateObject("WScript.Shell")\nsLinkFile = "{lnk_path}"\nSet oLink = oWS.CreateShortcut(sLinkFile)\noLink.TargetPath = "{target_exe}"\noLink.Arguments = "--run"\noLink.WorkingDirectory = "{target_dir}"\noLink.IconLocation = "{icon_path},0"\noLink.WindowStyle = 7\noLink.Save'
        vbs_file = os.path.join(os.environ['TEMP'], f"mkshortcut_{os.getpid()}_{hash(lnk_path)}.vbs")
        with open(vbs_file, "w") as f: f.write(vbs_script)
        subprocess.call(["cscript", "//nologo", vbs_file], creationflags=subprocess.CREATE_NO_WINDOW)
        if os.path.exists(vbs_file): os.remove(vbs_file)
    except: pass

def register_uninstaller(install_dir, exe_path):
    if sys.platform != 'win32': return
    try:
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Privox"
        icon_path = exe_path
        install_date = time.strftime("%Y%m%d")
        
        uninst_path = os.path.join(install_dir, "uninstall.bat")
        vbs_path = os.path.join(install_dir, "uninstall.vbs")
        if os.path.exists(vbs_path):
             try: os.remove(vbs_path)
             except: pass
        
        silent_cmd = f'powershell.exe -WindowStyle Hidden -Command "& \'{uninst_path}\' __CLEANUP__ \'{install_dir}\'"'
        
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "Privox")
            winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, icon_path)
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
            winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, silent_cmd)
            winreg.SetValueEx(key, "QuietUninstallString", 0, winreg.REG_SZ, silent_cmd)
            winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, install_dir)
            winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "Privox Team")
            winreg.SetValueEx(key, "InstallDate", 0, winreg.REG_SZ, install_date)
            winreg.SetValueEx(key, "URLInfoAbout", 0, winreg.REG_SZ, "https://github.com/markyip/Privox")
            winreg.SetValueEx(key, "HelpLink", 0, winreg.REG_SZ, "https://github.com/markyip/Privox")
            winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "Language", 0, winreg.REG_DWORD, 1033) # US English
            winreg.SetValueEx(key, "WindowsInstaller", 0, winreg.REG_DWORD, 0)
            winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, 250000) # KB
            
        # Broadcast environment change to refresh Shell/Settings
        # HWND_BROADCAST = 0xFFFF, WM_SETTINGCHANGE = 0x001A
        # SMTO_ABORTIFHUNG = 0x0002
        # Use SendMessageTimeoutW to avoid hanging on non-responsive applications
        result = ctypes.wintypes.DWORD()
        ctypes.windll.user32.SendMessageTimeoutW(
            0xFFFF, 0x001A, 0, "Environment", 
            0x0002, 1000, ctypes.byref(result)
        )
    except Exception as e:
        print(f"Failed to register uninstaller: {e}")

def run_app():
    """ Launches the main application using Pixi environment directly to avoid terminal flash. """
    root = _resolve_privox_runtime_root()
    env_pythonw = os.path.join(root, ".pixi", "envs", "default", "pythonw.exe")
    # Logon / Registry Run often inherit a minimal PATH; child pythonw needs Pixi Library\\bin (CUDA/cudnn, etc.).
    env = os.environ.copy()
    if sys.platform == "win32":
        for _p in (
            os.path.join(root, ".pixi", "envs", "default", "Library", "bin"),
            os.path.join(root, ".pixi", "envs", "default", "bin"),
        ):
            if os.path.isdir(_p):
                env["PATH"] = _p + os.pathsep + env.get("PATH", "")

    # Tell voice_input.py this is a packaged launch path (launcher exe -> pythonw script),
    # so it can apply the same no-log-disk behavior as frozen mode.
    env["PRIVOX_PACKAGED_LAUNCH"] = "1"

    # Worker-process VRAM isolation: run ASR + refiner in a separate killable child so idle frees
    # ALL VRAM (incl. the CUDA context). The packaged app runs voice_input.py under the real Pixi
    # pythonw.exe (NOT a frozen binary), so it can spawn `pythonw privox_worker.py` directly — no
    # dedicated frozen entry point is required. Default ON for packaged launches; set
    # PRIVOX_WORKER_ISOLATION=0 in the environment to fall back to the in-process engine.
    env.setdefault("PRIVOX_WORKER_ISOLATION", "1")

    if os.path.exists(env_pythonw):
        # Run pythonw directly to ensure no console flashes from 'pixi run' invoking a shell
        script_path = os.path.join(root, "src", "voice_input.py")
        subprocess.Popen(
            [env_pythonw, script_path],
            cwd=root,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        # Fallback to pixi run if environment isn't standard
        internal_dir = os.path.join(root, "_internal")
        pixi_exe = os.path.join(internal_dir, "pixi", "pixi.exe")

        if os.path.exists(pixi_exe):
            # We use 'pixi run start-windowless' here, but it may flash a terminal briefly
            subprocess.Popen(
                [pixi_exe, "run", "start-windowless"],
                cwd=root,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            print(
                "Error: Pixi environment not found. The exe must sit in (or under) a folder that "
                "contains .pixi and src/ after `pixi install`, or run the installer to copy the full tree."
            )
            sys.exit(1)

if __name__ == "__main__":
    if "--run" in sys.argv:
        run_app()
        sys.exit(0)
        
    mode = "install"
    if "--uninstall" in sys.argv:
        mode = "uninstall"

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    
    # Global palette setup for Fusion Dark - Transparent compatible
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(0, 0, 0, 0)) # Fully transparent for DWM
    palette.setColor(QPalette.WindowText, Qt.white)
    palette.setColor(QPalette.Base, QColor(25, 25, 25, 100))
    palette.setColor(QPalette.AlternateBase, QColor(18, 18, 18))
    palette.setColor(QPalette.Text, Qt.white)
    # Remove QPalette.Button to allow QSS to take full control
    palette.setColor(QPalette.Highlight, QColor(42, 130, 218))
    palette.setColor(QPalette.HighlightedText, Qt.black)
    app.setPalette(palette)
    
    gui = InstallerGUI(mode=mode)
    gui.show()
    sys.exit(app.exec())

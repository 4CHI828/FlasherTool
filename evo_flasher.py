import hashlib
import io
import json
import locale
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import webbrowser
import zipfile
from tkinter import filedialog, messagebox

import customtkinter as ctk

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

APP_TITLE = "刷機小幫手-奇奇828"
APP_VERSION = "1.1.0"  # 發新版時要跟 GitHub 標籤 (v1.1.0) 一致
GITHUB_REPO = "4CHI828/FlasherTool"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
IS_WIN = os.name == "nt"
EXE_SUFFIX = ".exe" if IS_WIN else ""
# Windows 的 cmd.exe 內建指令 (dir、ipconfig…) 輸出為系統編碼 (繁中通常是 cp950)
SHELL_ENCODING = locale.getpreferredencoding(False) if IS_WIN else "utf-8"


def _os_key():
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def _payload_dumper_url():
    arch = platform.machine().lower()
    arch = "arm64" if arch in ("arm64", "aarch64") and not IS_WIN else "amd64"
    return (
        "https://github.com/ssut/payload-dumper-go/releases/download/1.2.2/"
        f"payload-dumper-go_1.2.2_{_os_key()}_{arch}.tar.gz"
    )


PLATFORM_TOOLS_URL = (
    f"https://dl.google.com/android/repository/platform-tools-latest-{_os_key()}.zip"
)
PAYLOAD_DUMPER_URL = _payload_dumper_url()
PAYLOAD_DUMPER_EXE = "payload-dumper-go" + EXE_SUFFIX

# 前置鏡像：(分割區名稱, 標籤)，全部選填，有填才刷
FLASH_IMAGES = [
    ("boot", "boot.img:"),
    ("init_boot", "init_boot.img:"),
    ("vendor_boot", "vendor_boot.img:"),
    ("dtbo", "dtbo.img:"),
    ("recovery", "recovery.img:"),
]

# Root 修補可選的目標分割區 (Android 13 以後出廠的機型多數是 init_boot)
ROOT_PARTITIONS = ["boot", "init_boot"]

QUICK_COMMANDS = [
    "adb devices -l",
    "adb reboot bootloader",
    "adb reboot recovery",
    "adb reboot sideload",
    "adb shell getprop ro.product.device",
    "adb shell getprop ro.build.fingerprint",
    "adb shell",
    "adb logcat",
    "fastboot devices",
    "fastboot getvar all",
    "fastboot getvar current-slot",
    "fastboot getvar unlocked",
    "fastboot set_active other",
    "fastboot reboot",
    "fastboot reboot recovery",
    "fastboot reboot fastboot",
]
QUICK_PLACEHOLDER = "⚡ 常用指令"
DIRECT_TOOLS = ("adb", "fastboot", "payload-dumper-go")
HISTORY_LIMIT = 300


def parse_version(text):
    """'v1.2.3' → (1, 2, 3)"""
    nums = [int(n) for n in re.findall(r"\d+", text or "")][:3]
    return tuple(nums + [0] * (3 - len(nums)))


def resource_path(name):
    """打包後的資源在 _MEIPASS，原始碼執行時在程式旁邊"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def get_exe_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def get_default_tools_dir():
    adb_name = "adb" + EXE_SUFFIX
    exe_dir = get_exe_dir()
    candidates = [exe_dir, os.path.join(exe_dir, "bin"), os.path.join(exe_dir, "platform-tools")]
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "bin"))
    for d in candidates:
        if os.path.isfile(os.path.join(d, adb_name)):
            return d
    return exe_dir


def no_window_flag():
    return subprocess.CREATE_NO_WINDOW if IS_WIN else 0


def looks_like_rom_zip(path):
    """判斷 zip 是否為 ROM：內含 payload.bin 或 recovery 刷機腳本"""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        return "payload.bin" in names or "META-INF/com/google/android/update-binary" in names
    except Exception:
        return False


class FlasherApp(ctk.CTk):

    def __init__(self):
        super().__init__()

        self.title(f"{APP_TITLE}  v{APP_VERSION}")
        self.set_window_icon()
        screen_h = self.winfo_screenheight()
        self.geometry(f"860x{min(920, screen_h - 100)}")
        self.minsize(740, 640)
        self.resizable(True, True)

        self.platform_tools_dir = ctk.StringVar(value=get_default_tools_dir())
        self.img_paths = {part: ctk.StringVar() for part, _ in FLASH_IMAGES}
        self.rom_path = ctk.StringVar()
        self.addon_path = ctk.StringVar()
        self.patched_boot_path = ctk.StringVar()
        self.root_partition = ctk.StringVar(value="boot")

        # 命令列狀態
        self.console_proc = None
        self.console_cwd = get_exe_dir()
        self.running_procs = set()
        self.history_file = os.path.join(get_exe_dir(), ".flasher_history")
        self.history = self._load_history()
        self.hist_idx = len(self.history)

        self.setup_ui()
        self.auto_detect_files()

        self.protocol("WM_DELETE_WINDOW", self.on_closing)
        self.after(500, self.check_tools_on_startup)
        self.after(3000, lambda: self.check_for_update(silent=True))
        self.cleanup_old_exe()

    def set_window_icon(self):
        icon = resource_path("icon.ico")
        if not os.path.isfile(icon):
            return
        try:
            if IS_WIN:
                self.iconbitmap(icon)
                # customtkinter 啟動後會把圖示改回預設，延遲再設一次
                self.after(250, lambda: self.iconbitmap(icon))
            else:
                from PIL import Image, ImageTk
                self._icon_img = ImageTk.PhotoImage(Image.open(icon))
                self.iconphoto(True, self._icon_img)
        except Exception:
            pass

    # ------------------------------------------------------------------ 共用小工具
    def ui(self, func, *args):
        """從背景執行緒安全地呼叫 UI"""
        self.after(0, func, *args)

    def tlog(self, message):
        self.after(0, self.log, message)

    def tprogress(self, pct, prefix="目前進度"):
        self.after(0, self.update_progress_ui, pct, prefix)

    def run_capture(self, cmd, timeout=None):
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=no_window_flag(),
        )

    @staticmethod
    def proc_output(proc):
        return ((proc.stdout or "") + (proc.stderr or "")).strip()

    def tool_env(self):
        """讓命令列裡直接打 adb / fastboot 也能找到工具"""
        env = os.environ.copy()
        dirs = [self.platform_tools_dir.get().strip(), os.path.join(get_exe_dir(), "bin")]
        dirs = [d for d in dirs if d and os.path.isdir(d)]
        env["PATH"] = os.pathsep.join(dirs + [env.get("PATH", "")])
        return env

    def popen_kwargs(self):
        if IS_WIN:
            return {"creationflags": no_window_flag() | subprocess.CREATE_NEW_PROCESS_GROUP}
        return {"start_new_session": True}

    def kill_proc(self, proc):
        if proc is None or proc.poll() is not None:
            return
        try:
            if IS_WIN:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    creationflags=no_window_flag(),
                )
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    # ------------------------------------------------------------------ 介面
    def setup_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=0)
        self.grid_rowconfigure(2, weight=0, minsize=190)
        self.grid_rowconfigure(3, weight=0)

        top = ctk.CTkScrollableFrame(self, fg_color="transparent")
        top.grid(row=0, column=0, sticky="nsew")
        top.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            top, text="Android 刷機與 Root 工具箱", font=ctk.CTkFont(size=22, weight="bold")
        ).grid(row=0, column=0, pady=(10, 2), sticky="ew")

        ctk.CTkLabel(
            top,
            text="通用 A/B 機型 · ADB 自動更新 · Sideload 進度條 · payload.bin 提取 · Magisk / KSU / APatch 修補刷入 · 內建命令列",
            text_color="#2A9D8F",
        ).grid(row=1, column=0, padx=20, pady=(0, 6), sticky="ew")

        # 版本號與檢查更新按鈕放在標題右上角
        ver_box = ctk.CTkFrame(top, fg_color="transparent")
        ver_box.place(relx=1.0, x=-22, y=12, anchor="ne")
        ctk.CTkLabel(ver_box, text=f"v{APP_VERSION}", text_color="#9CA3AF").pack(side="left", padx=(0, 6))
        self.btn_update = ctk.CTkButton(
            ver_box, text="🔄 檢查更新", width=96, height=26,
            fg_color="#374151", hover_color="#4B5563",
            command=lambda: self.check_for_update(silent=False),
        )
        self.btn_update.pack(side="left")

        # 1. 檔案與環境設定
        file_frame = ctk.CTkFrame(top)
        file_frame.grid(row=2, column=0, padx=20, pady=4, sticky="ew")
        file_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(file_frame, text="ADB/Fastboot 路徑:", width=165, anchor="w").grid(
            row=0, column=0, padx=(15, 5), pady=4, sticky="w"
        )
        ctk.CTkEntry(file_frame, textvariable=self.platform_tools_dir).grid(
            row=0, column=1, padx=5, pady=4, sticky="ew"
        )
        ctk.CTkButton(file_frame, text="瀏覽...", width=65, command=self.browse_pt_dir).grid(
            row=0, column=2, padx=4, pady=4
        )
        self.btn_update_pt = ctk.CTkButton(
            file_frame,
            text="⬇️ 下載/更新最新 ADB",
            width=150,
            fg_color="#8E44AD",
            hover_color="#732D91",
            command=self.download_latest_platform_tools,
        )
        self.btn_update_pt.grid(row=0, column=3, padx=(4, 15), pady=4)

        row = 1
        for part, label in FLASH_IMAGES:
            self.create_file_row(
                file_frame, f"{label} (選填)", self.img_paths[part], [("Image", "*.img")], row
            )
            row += 1
        self.create_file_row(
            file_frame,
            "ROM 刷機包 (.zip):",
            self.rom_path,
            [("ROM", "*.zip"), ("payload.bin", "*.bin"), ("All", "*.*")],
            row,
        )
        row += 1
        self.create_file_row(
            file_frame,
            "Magisk / KSU (.zip/.apk):",
            self.addon_path,
            [("Root / Addon", "*.zip *.apk")],
            row,
        )
        row += 1
        self.create_file_row(
            file_frame, "修補後鏡像 (*_patched.img):", self.patched_boot_path, [("Patched Image", "*.img")], row
        )
        row += 1

        ctk.CTkLabel(file_frame, text="Root 目標分割區:", width=165, anchor="w").grid(
            row=row, column=0, padx=(15, 5), pady=(4, 8), sticky="w"
        )
        part_box = ctk.CTkFrame(file_frame, fg_color="transparent")
        part_box.grid(row=row, column=1, columnspan=3, padx=5, pady=(4, 8), sticky="ew")
        ctk.CTkSegmentedButton(
            part_box, values=ROOT_PARTITIONS, variable=self.root_partition
        ).pack(side="left")
        ctk.CTkLabel(
            part_box,
            text="  ← 6a/6b/6c 使用。Android 13 以後出廠的機型 (如 Pixel 7 之後) 多為 init_boot",
            text_color="#9CA3AF",
        ).pack(side="left")

        # 2. 操作按鈕
        action_frame = ctk.CTkFrame(top)
        action_frame.grid(row=3, column=0, padx=20, pady=6, sticky="ew")
        action_frame.grid_columnconfigure((0, 1, 2), weight=1, uniform="col")

        self.create_responsive_label(action_frame, "【步驟 0：確認裝置連線與 ADB 版本】", row=0)
        self._btn(action_frame, "🔍 檢查 Fastboot 連線", self.check_fastboot, "#3B8ED0", None, 1, 0)
        self._btn(action_frame, "🔍 檢查 ADB 連線與版本", self.check_adb, "#3B8ED0", None, 1, 1)
        self._btn(action_frame, "🧹 清空下方日誌", self.clear_log, "#555555", "#444444", 1, 2)

        self.create_responsive_label(
            action_frame, "【步驟 1：Fastboot 模式 (多數機型為 電源鍵 + 音量減)】", row=2
        )
        self.btn_flash_img = self._btn(
            action_frame, "⚡ 1. 刷入前置鏡像 (有選的都刷)", self.flash_images, "#E07A5F", "#C86448", 3, 0
        )
        self.btn_reboot_rec = self._btn(
            action_frame, "🔄 2. Fastboot 重啟進 Recovery", self.reboot_recovery, "#E07A5F", "#C86448", 3, 1
        )
        self._btn(
            action_frame, "🔄 Fastboot 重啟進系統", self.fastboot_reboot_system, "#6C757D", "#5A6268", 3, 2
        )

        self.create_responsive_label(
            action_frame,
            "【步驟 2：Recovery 刷入主系統 (視 ROM 說明先 Format Data，再選 Apply Update → Apply from ADB)】",
            row=4,
        )
        self.btn_sideload = ctk.CTkButton(
            action_frame,
            text="🚀 3. 開始 ADB Sideload 刷入 ROM",
            command=self.sideload_rom,
            fg_color="#2A9D8F",
            hover_color="#21867A",
            height=34,
        )
        self.btn_sideload.grid(row=5, column=0, columnspan=3, padx=10, pady=3, sticky="ew")

        self.create_responsive_label(
            action_frame, "【步驟 3：Recovery Sideload 選刷 Magisk / KernelSU 與重啟控制】", row=6
        )
        self._btn(
            action_frame, "🔄 4a. 重啟至 Recovery (切換槽位)", self.adb_reboot_recovery, "#6C757D", "#5A6268", 7, 0
        )
        self.btn_sideload_addon = self._btn(
            action_frame, "🧩 4b. Sideload 刷入 Magisk / KSU", self.sideload_addon, "#D97706", "#B45309", 7, 1
        )
        self._btn(
            action_frame, "🎉 5. 重啟進入系統 (Reboot System)", self.adb_reboot_system, "#10B981", "#059669", 7, 2
        )

        self.create_responsive_label(
            action_frame, "【步驟 4：進階 Root - 從 ROM 提取鏡像 → 手機 App 修補 → 刷入修補檔】", row=8
        )
        self.btn_extract_boot = self._btn(
            action_frame, "📦 6a. 從 ROM 提取鏡像", self.extract_boot_from_rom, "#0284C7", "#0369A1", 9, 0
        )
        self._btn(
            action_frame, "📲 6b. 推送鏡像至手機修補", self.push_boot_to_phone, "#0284C7", "#0369A1", 9, 1
        )
        self.btn_flash_patched = self._btn(
            action_frame, "🔥 6c. 拉回/刷入修補檔", self.pull_and_flash_patched_boot, "#DC2626", "#B91C1C", 9, 2
        )

        progress_frame = ctk.CTkFrame(action_frame, fg_color="transparent")
        progress_frame.grid(row=10, column=0, columnspan=3, padx=12, pady=(5, 8), sticky="ew")
        progress_frame.grid_columnconfigure(0, weight=1)
        self.progress_label = ctk.CTkLabel(
            progress_frame,
            text="目前狀態：待機中 (0%)",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#A8DADC",
            anchor="w",
        )
        self.progress_label.grid(row=0, column=0, sticky="w", pady=(0, 3))
        self.progress_bar = ctk.CTkProgressBar(progress_frame, height=14, progress_color="#2A9D8F")
        self.progress_bar.grid(row=1, column=0, sticky="ew")
        self.progress_bar.set(0)

        # 3. 日誌
        ctk.CTkLabel(self, text="執行日誌 (Console Output):", anchor="w").grid(
            row=1, column=0, padx=22, pady=(2, 0), sticky="ew"
        )
        self.log_box = ctk.CTkTextbox(self, height=190, font=ctk.CTkFont(family="Consolas", size=13))
        self.log_box.grid(row=2, column=0, padx=20, pady=(4, 4), sticky="nsew")

        # 4. 命令列
        self.setup_command_bar()

        self.log(
            "💡 歡迎使用 Android 刷機與 Root 工具箱！\n"
            f"📂 目前工作目錄: {get_exe_dir()}\n"
            f"🔧 ADB 工具目錄: {self.platform_tools_dir.get()}\n"
            "⌨️ 下方命令列可直接輸入 adb / fastboot / 系統指令，輸入 help 查看說明\n" + "-" * 72
        )

    def _btn(self, parent, text, command, color, hover, row, col):
        kw = {"fg_color": color}
        if hover:
            kw["hover_color"] = hover
        b = ctk.CTkButton(parent, text=text, command=command, height=30, **kw)
        b.grid(row=row, column=col, padx=10, pady=3, sticky="ew")
        return b

    def setup_command_bar(self):
        bar = ctk.CTkFrame(self)
        bar.grid(row=3, column=0, padx=20, pady=(0, 14), sticky="ew")
        bar.grid_columnconfigure(1, weight=1)

        mono = ctk.CTkFont(family="Consolas", size=13)
        self.cmd_prompt = ctk.CTkLabel(
            bar, text="❯", width=22, font=ctk.CTkFont(family="Consolas", size=15, weight="bold"),
            text_color="#2A9D8F",
        )
        self.cmd_prompt.grid(row=0, column=0, padx=(10, 2), pady=8)

        self.cmd_entry = ctk.CTkEntry(
            bar,
            font=mono,
            placeholder_text="輸入指令，例如 adb devices、fastboot getvar all（help 查看說明，↑↓ 翻歷史）",
        )
        self.cmd_entry.grid(row=0, column=1, padx=4, pady=8, sticky="ew")
        self.cmd_entry.bind("<Return>", self.on_cmd_enter)
        self.cmd_entry.bind("<KP_Enter>", self.on_cmd_enter)
        self.cmd_entry.bind("<Up>", self.history_prev)
        self.cmd_entry.bind("<Down>", self.history_next)
        self.cmd_entry.bind("<Escape>", lambda e: self.cmd_entry.delete(0, "end"))
        self.cmd_entry.bind("<Control-l>", lambda e: (self.clear_log(), "break")[1])
        self.cmd_entry.bind("<Control-c>", self.on_ctrl_c)

        self.quick_menu = ctk.CTkOptionMenu(
            bar,
            values=QUICK_COMMANDS,
            command=self.fill_quick_command,
            width=130,
            dynamic_resizing=False,
            fg_color="#374151",
            button_color="#4B5563",
            button_hover_color="#6B7280",
        )
        self.quick_menu.set(QUICK_PLACEHOLDER)
        self.quick_menu.grid(row=0, column=2, padx=4, pady=8)

        self.btn_cmd_run = ctk.CTkButton(bar, text="▶ 執行", width=70, command=self.on_cmd_enter)
        self.btn_cmd_run.grid(row=0, column=3, padx=4, pady=8)

        self.btn_cmd_stop = ctk.CTkButton(
            bar, text="■ 停止", width=70, fg_color="#7F1D1D", hover_color="#991B1B",
            command=self.stop_processes, state="disabled",
        )
        self.btn_cmd_stop.grid(row=0, column=4, padx=(4, 10), pady=8)

        self.after(200, self.cmd_entry.focus_set)

    def create_responsive_label(self, parent, text, row, pady=(6, 2)):
        lbl = ctk.CTkLabel(parent, text=text, font=ctk.CTkFont(weight="bold"), anchor="w", justify="left")
        lbl.grid(row=row, column=0, columnspan=3, sticky="ew", padx=15, pady=pady)
        lbl.bind("<Configure>", lambda e, w=lbl: w.configure(wraplength=max(300, e.width - 10)))
        return lbl

    def update_progress_ui(self, pct, status_prefix="目前進度"):
        pct = max(0, min(100, int(pct)))
        self.progress_bar.set(pct / 100.0)
        self.progress_label.configure(text=f"{status_prefix}：{pct}%")

    def browse_pt_dir(self):
        path = filedialog.askdirectory(initialdir=self.platform_tools_dir.get())
        if path:
            self.platform_tools_dir.set(path)
            self.auto_detect_files()

    def create_file_row(self, parent, label_text, string_var, filetypes=None, row=0):
        ctk.CTkLabel(parent, text=label_text, width=165, anchor="w").grid(
            row=row, column=0, padx=(15, 5), pady=4, sticky="w"
        )
        ctk.CTkEntry(parent, textvariable=string_var).grid(
            row=row, column=1, columnspan=2, padx=5, pady=4, sticky="ew"
        )

        def browse():
            cur = string_var.get().strip()
            init = os.path.dirname(cur) if cur and os.path.isdir(os.path.dirname(cur)) else get_exe_dir()
            path = filedialog.askopenfilename(initialdir=init, filetypes=filetypes)
            if path:
                string_var.set(path)

        ctk.CTkButton(parent, text="瀏覽檔案...", width=150, command=browse).grid(
            row=row, column=3, padx=(4, 15), pady=4
        )

    def auto_detect_files(self):
        search_dirs = list(dict.fromkeys([get_exe_dir(), self.platform_tools_dir.get()]))
        rom_candidates = []
        for folder in search_dirs:
            if not os.path.isdir(folder):
                continue
            for f in sorted(os.listdir(folder)):
                full_path = os.path.join(folder, f)
                if not os.path.isfile(full_path):
                    continue
                lower_f = f.lower()
                stem, ext = os.path.splitext(lower_f)

                if ext == ".img" and stem in self.img_paths:
                    if not self.img_paths[stem].get():
                        self.img_paths[stem].set(full_path)
                elif ext == ".img" and "patched" in stem:
                    if not self.patched_boot_path.get():
                        self.patched_boot_path.set(full_path)
                elif ext in (".zip", ".apk") and any(
                    k in lower_f for k in ("magisk", "kernelsu", "ksu", "apatch")
                ):
                    if not self.addon_path.get():
                        self.addon_path.set(full_path)
                elif ext == ".zip" or lower_f == "payload.bin":
                    rom_candidates.append(full_path)

        if not self.rom_path.get():
            # 優先選最大的 ROM 包
            for p in sorted(rom_candidates, key=os.path.getsize, reverse=True):
                if p.lower().endswith("payload.bin") or looks_like_rom_zip(p):
                    self.rom_path.set(p)
                    break

    # ------------------------------------------------------------------ 工具下載
    def check_tools_on_startup(self):
        adb_exe = self.get_tool_cmd("adb")
        if not os.path.isfile(adb_exe) and shutil.which("adb") is None:
            self.log("⚠️ 尚未偵測到 adb / fastboot。")
            if messagebox.askyesno(
                "未偵測到 ADB 工具",
                "目前資料夾中找不到 adb 與 fastboot！\n\n是否要立即從 Google 官方自動下載並部署最新 Platform-Tools？",
            ):
                self.download_latest_platform_tools()

    def get_target_bin_dir(self):
        target_dir = self.platform_tools_dir.get().strip() or get_exe_dir()
        if hasattr(sys, "_MEIPASS") and target_dir.startswith(sys._MEIPASS):
            target_dir = os.path.join(get_exe_dir(), "bin")
        os.makedirs(target_dir, exist_ok=True)
        return target_dir

    def _make_reporthook(self, prefix, on_pct=None):
        last = [-1]

        def hook(block_num, block_size, total_size):
            if total_size > 0:
                pct = min(100, int(block_num * block_size * 100 / total_size))
                if pct != last[0]:
                    last[0] = pct
                    self.tprogress(pct, prefix)
                    if on_pct:
                        on_pct(pct)

        return hook

    def download_latest_platform_tools(self):
        target_dir = self.get_target_bin_dir()
        self.btn_update_pt.configure(state="disabled", text="⏳ 下載更新中...")
        self.update_progress_ui(0, "下載 Platform-Tools")

        def update_task():
            zip_path = os.path.join(target_dir, "pt_latest_temp.zip")
            extract_dir = os.path.join(target_dir, "pt_extract_temp")
            try:
                self.tlog("\n=== 開始下載並更新 Google 官方 Platform-Tools ===")
                self.tlog("🔄 正在關閉背景舊版 adb 程序...")
                try:
                    if IS_WIN:
                        subprocess.run(
                            ["taskkill", "/F", "/IM", "adb.exe", "/T"],
                            capture_output=True,
                            creationflags=no_window_flag(),
                        )
                    else:
                        old_adb = self.get_tool_cmd("adb")
                        subprocess.run([old_adb, "kill-server"], capture_output=True, timeout=10)
                except Exception:
                    pass

                self.tlog(f"🌐 正在從 Google 伺服器下載: {PLATFORM_TOOLS_URL}")

                def on_pct(p):
                    if p % 20 == 0:
                        self.ui(lambda: self.btn_update_pt.configure(text=f"⏳ 下載中 ({p}%)..."))

                urllib.request.urlretrieve(
                    PLATFORM_TOOLS_URL, zip_path, reporthook=self._make_reporthook("下載 Platform-Tools", on_pct)
                )

                self.tlog("📦 下載完成！正在解壓縮並覆蓋檔案...")
                shutil.rmtree(extract_dir, ignore_errors=True)
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(extract_dir)

                inner = os.path.join(extract_dir, "platform-tools")
                src_dir = inner if os.path.isdir(inner) else extract_dir
                for item in os.listdir(src_dir):
                    s = os.path.join(src_dir, item)
                    d = os.path.join(target_dir, item)
                    if os.path.isdir(s):
                        shutil.copytree(s, d, dirs_exist_ok=True)
                    else:
                        shutil.copy2(s, d)
                        if not IS_WIN:  # zipfile 不會保留執行權限
                            os.chmod(d, 0o755)

                self.ui(self.platform_tools_dir.set, target_dir)
                ver = self.run_capture([os.path.join(target_dir, "adb" + EXE_SUFFIX), "version"])
                self.tprogress(100, "✅ Platform-Tools 更新完成")
                self.tlog(
                    f"✅ 更新成功！已部署最新版 Platform-Tools 至: {target_dir}\n"
                    f"{(ver.stdout or '').strip()}\n" + "-" * 72
                )
            except Exception as e:
                self.tlog(f"❌ 更新 Platform-Tools 失敗: {e}")
            finally:
                try:
                    if os.path.exists(zip_path):
                        os.remove(zip_path)
                except Exception:
                    pass
                shutil.rmtree(extract_dir, ignore_errors=True)
                self.ui(lambda: self.btn_update_pt.configure(state="normal", text="⬇️ 下載/更新最新 ADB"))

        threading.Thread(target=update_task, daemon=True).start()

    def ensure_payload_dumper(self):
        """背景執行緒呼叫；回傳 payload-dumper-go 路徑"""
        target_bin_dir = self.get_target_bin_dir()
        pd_exe = os.path.join(target_bin_dir, PAYLOAD_DUMPER_EXE)
        if os.path.isfile(pd_exe):
            return pd_exe
        found = shutil.which("payload-dumper-go")
        if found:
            return found

        self.tlog("\n🌐 首次使用提取功能，正在自動下載 payload-dumper-go...")
        tar_path = os.path.join(target_bin_dir, "pd_temp.tar.gz")
        try:
            urllib.request.urlretrieve(
                PAYLOAD_DUMPER_URL, tar_path, reporthook=self._make_reporthook("下載 payload-dumper-go")
            )
            with tarfile.open(tar_path, "r:gz") as tar:
                for member in tar.getmembers():
                    if member.isfile() and os.path.basename(member.name) == PAYLOAD_DUMPER_EXE:
                        member.name = PAYLOAD_DUMPER_EXE
                        tar.extract(member, target_bin_dir)
                        break
        finally:
            if os.path.exists(tar_path):
                os.remove(tar_path)
        if not os.path.isfile(pd_exe):
            raise RuntimeError("壓縮檔中找不到 payload-dumper-go 執行檔")
        if not IS_WIN:
            os.chmod(pd_exe, 0o755)
        self.tlog("✅ payload-dumper-go 部署完成！")
        return pd_exe

    # ------------------------------------------------------------------ 進階 Root
    def extract_boot_from_rom(self):
        rom = self.rom_path.get().strip()
        part = self.root_partition.get()
        if not os.path.isfile(rom):
            messagebox.showwarning("缺少檔案", "請先在上方「ROM 刷機包」欄位選擇要提取的 ROM (.zip) 或 payload.bin！")
            return

        out_dir = os.path.join(get_exe_dir(), "extracted_images")
        os.makedirs(out_dir, exist_ok=True)
        self.btn_extract_boot.configure(state="disabled", text="⏳ 提取中...")
        self.update_progress_ui(0, f"準備提取 {part}.img")

        def extract_task():
            try:
                pd_exe = self.ensure_payload_dumper()
                self.tlog(f"\n📦 正在從 {os.path.basename(rom)} 提取 {part}.img...")
                self.tprogress(50, f"正在從 payload.bin 抽取 {part}.img")

                proc = self.run_capture([pd_exe, "-p", part, "-o", out_dir, rom])
                out = self.proc_output(proc)
                if out:
                    self.tlog(out)

                extracted = os.path.join(out_dir, f"{part}.img")
                if os.path.isfile(extracted):
                    final = os.path.join(get_exe_dir(), f"{part}_extracted.img")
                    shutil.copy2(extracted, final)
                    self.ui(self.img_paths[part].set, final)
                    self.tprogress(100, f"✅ {part}.img 提取完成")
                    self.tlog(
                        f"🎉 成功提取 {part}.img！已自動填入欄位: {final}\n"
                        "👉 下一步：點擊「6b. 推送鏡像至手機修補」，在手機 Magisk / KSU / APatch App 修補後再點「6c」！"
                    )
                else:
                    self.tlog(
                        f"❌ 提取結束但未找到 {part}.img。請確認 ROM 內含 payload.bin，"
                        f"且此機型確實有 {part} 分割區 (可切換上方「Root 目標分割區」)。"
                    )
            except Exception as e:
                self.tlog(f"❌ 提取鏡像發生錯誤: {e}")
            finally:
                self.ui(lambda: self.btn_extract_boot.configure(state="normal", text="📦 6a. 從 ROM 提取鏡像"))

        threading.Thread(target=extract_task, daemon=True).start()

    def push_boot_to_phone(self):
        part = self.root_partition.get()
        img = self.img_paths[part].get().strip()
        if not os.path.isfile(img):
            messagebox.showwarning("缺少檔案", f"請先選擇 {part}.img，或點擊「6a. 從 ROM 提取鏡像」！")
            return
        remote = f"/sdcard/Download/{part}.img"
        self.log(f"\n📲 正在將 {os.path.basename(img)} 推送至手機的 {remote} ...")
        self.run_command_async(
            [self.get_tool_cmd("adb"), "push", img, remote],
            f"已推送至手機 Download 資料夾！請打開 Magisk / KernelSU / APatch App →「安裝 → 選擇並修補一個檔案」"
            f"選取 {part}.img，完成後再點「6c. 拉回/刷入修補檔」。",
        )

    def pull_and_flash_patched_boot(self):
        adb = self.get_tool_cmd("adb")
        fb = self.get_tool_cmd("fastboot")
        part = self.root_partition.get()
        patched_local = self.patched_boot_path.get().strip()

        def task():
            nonlocal patched_local
            self.ui(lambda: self.btn_flash_patched.configure(state="disabled", text="⏳ 處理中..."))
            try:
                self.tlog(f"\n=== 準備拉回並刷入修補檔 → {part} ===")
                try:
                    ls_proc = self.run_capture(
                        [adb, "shell", "ls -t /sdcard/Download/*patched*.img 2>/dev/null"], timeout=15
                    )
                    remote_files = [
                        ln.strip()
                        for ln in (ls_proc.stdout or "").splitlines()
                        if ln.strip().endswith(".img") and "No such file" not in ln
                    ]
                except Exception:
                    remote_files = []

                if remote_files:
                    latest = remote_files[0]
                    local_dest = os.path.join(get_exe_dir(), os.path.basename(latest))
                    self.tlog(f"📥 在手機 Download 找到修補檔: {latest}，正在拉回電腦...")
                    pull = self.run_capture([adb, "pull", latest, local_dest])
                    self.tlog(self.proc_output(pull))
                    if os.path.isfile(local_dest):
                        patched_local = local_dest
                        self.ui(self.patched_boot_path.set, patched_local)
                        self.tlog(f"✅ 已成功拉回至電腦: {patched_local}")

                if not patched_local or not os.path.isfile(patched_local):
                    self.tlog(
                        "❌ 找不到修補後的 .img 檔案！請確認手機已開啟 USB 偵錯且完成修補，"
                        "或在上方「修補後鏡像」欄位手動選擇檔案。"
                    )
                    return

                if not (self.run_capture([fb, "devices"], timeout=10).stdout or "").strip():
                    self.tlog("🔄 手機尚未進入 Fastboot，正在發送 adb reboot bootloader...")
                    self.run_capture([adb, "reboot", "bootloader"], timeout=15)
                    self.tlog("⏳ 等待手機進入 Fastboot 模式 (最多 30 秒)...")
                    ok = False
                    for _ in range(30):
                        time.sleep(1)
                        if (self.run_capture([fb, "devices"], timeout=10).stdout or "").strip():
                            ok = True
                            break
                    if not ok:
                        self.tlog("❌ 等待逾時，未偵測到 Fastboot 裝置。請手動進入 Fastboot 後再按一次 6c。")
                        return

                self.tprogress(60, f"正在刷入修補檔 → {part}")
                self.tlog(f"🔥 正在執行: fastboot flash {part} {os.path.basename(patched_local)}")
                flash = self.run_capture([fb, "flash", part, patched_local])
                out = self.proc_output(flash)
                if out:
                    self.tlog(out)

                if flash.returncode == 0:
                    self.tprogress(100, "✅ 修補檔刷入成功")
                    self.tlog("🎉 修補檔刷入完成！正在執行 fastboot reboot 重啟進入系統...")
                    self.run_capture([fb, "reboot"], timeout=15)
                else:
                    self.tlog("❌ 刷入失敗，請確認手機已進入 Fastboot 畫面且連線正常，以及目標分割區是否正確。")
            except FileNotFoundError:
                self.tlog("❌ 找不到 adb / fastboot！請點擊右上角「⬇️ 下載/更新最新 ADB」。")
            except Exception as e:
                self.tlog(f"❌ 發生例外錯誤: {e}")
            finally:
                self.ui(lambda: self.btn_flash_patched.configure(state="normal", text="🔥 6c. 拉回/刷入修補檔"))

        threading.Thread(target=task, daemon=True).start()

    # ------------------------------------------------------------------ 日誌
    def log(self, message, overwrite_last=False):
        tb = self.log_box._textbox
        if overwrite_last and "lastline" in tb.mark_names():
            # 覆寫上一行 (用於 \r 進度列)
            tb.delete("lastline", "end-1c")
        else:
            tb.mark_set("lastline", "end-1c")
            tb.mark_gravity("lastline", "left")
        tb.insert("end", message + "\n")
        tb.see("end")

    def clear_log(self):
        self.log_box.delete("1.0", "end")
        try:
            self.log_box._textbox.mark_unset("lastline")
        except Exception:
            pass

    def get_tool_cmd(self, tool_name):
        exe_name = tool_name + EXE_SUFFIX
        for folder in (self.platform_tools_dir.get().strip(), os.path.join(get_exe_dir(), "bin")):
            local_tool = os.path.join(folder, exe_name)
            if folder and os.path.isfile(local_tool):
                return local_tool
        return tool_name

    # ------------------------------------------------------------------ 執行程序與串流輸出
    def pump_output(self, raw_stream, track_sideload=False, encoding="utf-8"):
        """逐字讀取輸出，支援 \\r 進度列覆寫與 sideload 百分比
        (以二進位讀取再自行解碼，避免 text 模式把 \\r 轉成換行)"""
        stream = io.TextIOWrapper(raw_stream, encoding=encoding, errors="replace", newline="")
        buffer = []
        last_was_cr = [False]

        def handle_segment(seg_text, is_cr):
            cleaned = seg_text.strip()
            if not cleaned:
                return
            if track_sideload:
                m = re.search(r"\(~?(\d+)%\)", cleaned)
                if m:
                    self.tprogress(int(m.group(1)), "🚀 ADB Sideload 傳輸進度")
                elif "Total xfer" in cleaned:
                    self.tprogress(100, "✅ ADB Sideload 傳輸完成")
            overwrite = last_was_cr[0]  # 上一段以 \r 結尾 → 這段覆寫它
            self.after(0, lambda c=cleaned, ow=overwrite: self.log(c, overwrite_last=ow))
            last_was_cr[0] = is_cr

        while True:
            ch = stream.read(1)
            if not ch:
                if buffer:
                    handle_segment("".join(buffer), False)
                break
            if ch in ("\r", "\n"):
                if buffer:
                    handle_segment("".join(buffer), ch == "\r")
                    buffer.clear()
            else:
                buffer.append(ch)

    def _track(self, proc, add=True):
        if add:
            self.running_procs.add(proc)
        else:
            self.running_procs.discard(proc)
        self.ui(self._refresh_stop_btn)

    def _refresh_stop_btn(self):
        alive = any(p.poll() is None for p in list(self.running_procs))
        self.btn_cmd_stop.configure(state="normal" if alive else "disabled")

    def run_command_async(self, cmd_list, finish_msg=None, track_sideload=False, cleanup_file=None):
        def task():
            self.tlog(f"\n> 執行指令: {' '.join(cmd_list)}")
            if track_sideload:
                self.ui(lambda: self.btn_sideload.configure(state="disabled"))
                self.ui(lambda: self.btn_sideload_addon.configure(state="disabled"))
                self.tprogress(0, "ADB Sideload 準備載入檔案")
            process = None
            try:
                process = subprocess.Popen(
                    cmd_list,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    bufsize=0,
                    **self.popen_kwargs(),
                )
                self._track(process)
                self.pump_output(process.stdout, track_sideload)
                rc = process.wait()
                if rc == 0:
                    if track_sideload:
                        self.tprogress(100, "✅ ADB Sideload 刷入完成")
                    if finish_msg:
                        self.tlog(f"✅ {finish_msg}")
                else:
                    self.tlog(f"⚠️ 指令結束，返回碼: {rc}")
            except FileNotFoundError:
                self.tlog("❌ 錯誤：找不到 adb 或 fastboot！請點擊右上角「⬇️ 下載/更新最新 ADB」按鈕。")
            except Exception as e:
                self.tlog(f"❌ 發生例外錯誤: {e}")
            finally:
                if process is not None:
                    self._track(process, add=False)
                if cleanup_file and os.path.exists(cleanup_file):
                    try:
                        os.remove(cleanup_file)
                    except Exception:
                        pass
                if track_sideload:
                    self.ui(lambda: self.btn_sideload.configure(state="normal"))
                    self.ui(lambda: self.btn_sideload_addon.configure(state="normal"))

        threading.Thread(target=task, daemon=True).start()

    # ------------------------------------------------------------------ 命令列
    def _load_history(self):
        try:
            with open(self.history_file, encoding="utf-8") as f:
                return [ln.rstrip("\n") for ln in f if ln.strip()][-HISTORY_LIMIT:]
        except Exception:
            return []

    def _save_history(self):
        try:
            with open(self.history_file, "w", encoding="utf-8") as f:
                f.write("\n".join(self.history[-HISTORY_LIMIT:]) + "\n")
        except Exception:
            pass

    def _set_entry(self, text):
        self.cmd_entry.delete(0, "end")
        self.cmd_entry.insert(0, text)
        self.cmd_entry.icursor("end")

    def history_prev(self, _event=None):
        if self.history:
            self.hist_idx = max(0, self.hist_idx - 1)
            self._set_entry(self.history[self.hist_idx])
        return "break"

    def history_next(self, _event=None):
        if self.history:
            self.hist_idx = min(len(self.history), self.hist_idx + 1)
            self._set_entry(self.history[self.hist_idx] if self.hist_idx < len(self.history) else "")
        return "break"

    def fill_quick_command(self, choice):
        self._set_entry(choice)
        self.quick_menu.set(QUICK_PLACEHOLDER)
        self.cmd_entry.focus_set()

    def on_ctrl_c(self, _event=None):
        # 有選取文字時維持原本的複製功能；沒有選取且有程序在跑時才中斷
        try:
            if self.cmd_entry._entry.selection_present():
                return None
        except Exception:
            pass
        if self.console_proc and self.console_proc.poll() is None:
            self.stop_processes()
            return "break"
        return None

    def console_busy(self):
        return self.console_proc is not None and self.console_proc.poll() is None

    def on_cmd_enter(self, _event=None):
        raw = self.cmd_entry.get()
        line = raw.strip()
        self.cmd_entry.delete(0, "end")

        if line.lower() in ("stop", "^c"):
            self.stop_processes()
            return "break"

        # 程序執行中：輸入內容送進該程序 (例如 adb shell 互動)
        if self.console_busy():
            self.log(f"» {raw}")
            try:
                enc = getattr(self.console_proc, "console_encoding", "utf-8")
                self.console_proc.stdin.write((raw + "\n").encode(enc, errors="replace"))
                self.console_proc.stdin.flush()
            except Exception as e:
                self.log(f"⚠️ 無法送出輸入: {e}")
            return "break"

        if not line:
            return "break"

        if not self.history or self.history[-1] != line:
            self.history.append(line)
            self.history = self.history[-HISTORY_LIMIT:]
            self._save_history()
        self.hist_idx = len(self.history)

        self.execute_console_command(line)
        return "break"

    def _split_args(self, text):
        if IS_WIN:
            parts = shlex.split(text, posix=False)
            return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] == '"' else p for p in parts]
        return shlex.split(text)

    def execute_console_command(self, line):
        first, _, rest = line.partition(" ")
        rest = rest.strip()
        name = first.lower()

        # ---- 內建指令
        if name in ("help", "?", "說明"):
            self.show_console_help()
            return
        if name in ("clear", "cls"):
            self.clear_log()
            return
        if name == "history":
            self.log("\n".join(f"{i + 1:>4}  {c}" for i, c in enumerate(self.history[-50:])) or "(沒有歷史紀錄)")
            return
        if name == "version":
            self.log(f"{APP_TITLE} v{APP_VERSION}")
            return
        if name == "update":
            self.check_for_update(silent=False)
            return
        if name in ("tools", "where"):
            pd = os.path.join(self.get_target_bin_dir(), PAYLOAD_DUMPER_EXE)
            self.log(
                f"adb      : {self.get_tool_cmd('adb')}\n"
                f"fastboot : {self.get_tool_cmd('fastboot')}\n"
                f"payload-dumper-go : {pd if os.path.isfile(pd) else '(尚未下載，執行 6a 時自動下載)'}\n"
                f"工作目錄 : {self.console_cwd}"
            )
            return
        if name == "cd":
            if not rest:
                self.log(self.console_cwd)
                return
            target = os.path.expanduser(rest.strip('"'))
            if not os.path.isabs(target):
                target = os.path.join(self.console_cwd, target)
            target = os.path.normpath(target)
            if os.path.isdir(target):
                self.console_cwd = target
                self.log(f"📂 {target}")
            else:
                self.log(f"❌ 找不到資料夾: {target}")
            return
        if name in ("flash", "sideload"):
            self.console_flash_shortcut(name, rest)
            return

        # ---- 外部指令
        uses_shell_ops = re.search(r"[|&<>;]", line) is not None
        if name in DIRECT_TOOLS and not uses_shell_ops:
            try:
                args = self._split_args(rest)
            except ValueError as e:
                self.log(f"❌ 引號不成對: {e}")
                return
            if name == "payload-dumper-go":
                tool = os.path.join(self.get_target_bin_dir(), PAYLOAD_DUMPER_EXE)
                tool = tool if os.path.isfile(tool) else "payload-dumper-go"
            else:
                tool = self.get_tool_cmd(name)
            self.start_console_process([tool] + args, line, shell=False, encoding="utf-8")
        else:
            enc = "utf-8" if name in DIRECT_TOOLS else SHELL_ENCODING
            self.start_console_process(line, line, shell=True, encoding=enc)

    def console_flash_shortcut(self, name, rest):
        """flash <分割區> <檔案> / sideload <檔案> 的簡寫"""
        try:
            args = self._split_args(rest)
        except ValueError as e:
            self.log(f"❌ 引號不成對: {e}")
            return
        if name == "flash":
            if len(args) != 2:
                self.log("用法: flash <分割區> <鏡像檔>   例如 flash init_boot magisk_patched.img")
                return
            part, path = args
            if not os.path.isabs(path):
                path = os.path.join(self.console_cwd, path)
            if not os.path.isfile(path):
                self.log(f"❌ 找不到檔案: {path}")
                return
            self.start_console_process(
                [self.get_tool_cmd("fastboot"), "flash", part, path],
                f"fastboot flash {part} {os.path.basename(path)}",
                shell=False,
                encoding="utf-8",
            )
        else:
            if len(args) != 1:
                self.log("用法: sideload <zip 檔>")
                return
            path = args[0] if os.path.isabs(args[0]) else os.path.join(self.console_cwd, args[0])
            if not os.path.isfile(path):
                self.log(f"❌ 找不到檔案: {path}")
                return
            self.run_command_async([self.get_tool_cmd("adb"), "sideload", path], "Sideload 結束", track_sideload=True)

    def start_console_process(self, cmd, display, shell, encoding):
        self.log(f"\n❯ {display}")
        try:
            proc = subprocess.Popen(
                cmd,
                shell=shell,
                cwd=self.console_cwd,
                env=self.tool_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                **self.popen_kwargs(),
            )
            proc.console_encoding = encoding
        except FileNotFoundError:
            self.log("❌ 找不到這個指令。若是 adb / fastboot，請先按「⬇️ 下載/更新最新 ADB」。")
            return
        except Exception as e:
            self.log(f"❌ 無法執行: {e}")
            return

        self.console_proc = proc
        self._track(proc)
        self._set_console_running(True)
        start = time.time()

        def worker():
            try:
                self.pump_output(proc.stdout, encoding=encoding)
            except Exception as e:
                self.tlog(f"⚠️ 讀取輸出中斷: {e}")
            rc = proc.wait()
            elapsed = time.time() - start
            self._track(proc, add=False)

            def done():
                mark = "✅" if rc == 0 else "⚠️"
                self.log(f"{mark} 結束 (返回碼 {rc}，耗時 {elapsed:.1f} 秒)")
                if self.console_proc is proc:
                    self.console_proc = None
                    self._set_console_running(False)

            self.ui(done)

        threading.Thread(target=worker, daemon=True).start()

    def _set_console_running(self, running):
        if running:
            self.cmd_prompt.configure(text="»", text_color="#F59E0B")
            self.btn_cmd_run.configure(text="↵ 送出")
            self.cmd_entry.configure(placeholder_text="程序執行中：輸入內容會送給它；輸入 stop 或按「停止」中斷")
        else:
            self.cmd_prompt.configure(text="❯", text_color="#2A9D8F")
            self.btn_cmd_run.configure(text="▶ 執行")
            self.cmd_entry.configure(
                placeholder_text="輸入指令，例如 adb devices、fastboot getvar all（help 查看說明，↑↓ 翻歷史）"
            )

    def stop_processes(self):
        procs = [p for p in list(self.running_procs) if p.poll() is None]
        if not procs:
            self.log("ℹ️ 目前沒有執行中的程序")
            return
        for p in procs:
            self.kill_proc(p)
        self.log(f"■ 已中斷 {len(procs)} 個執行中的程序")

    def show_console_help(self):
        self.log(
            "\n=== 命令列說明 ===\n"
            "直接輸入任何指令後按 Enter 執行，輸出會即時顯示在日誌區。\n"
            "\n"
            "  adb ... / fastboot ...      自動使用工具目錄裡的 adb / fastboot\n"
            "  payload-dumper-go ...       使用已下載的 payload-dumper-go\n"
            "  其他指令                     交給系統終端機執行 (Windows 為 cmd，可用 | > 等)\n"
            "\n"
            "內建指令：\n"
            "  help                        顯示本說明\n"
            "  clear / cls                 清空日誌 (快捷鍵 Ctrl+L)\n"
            "  cd <資料夾>                 切換命令列工作目錄 (只打 cd 顯示目前位置)\n"
            "  tools                       顯示 adb / fastboot 實際路徑\n"
            "  history                     顯示最近 50 筆指令\n"
            "  flash <分割區> <鏡像>       = fastboot flash，例如 flash init_boot magisk_patched.img\n"
            "  sideload <zip>              = adb sideload，帶進度條\n"
            "  stop                        中斷所有執行中的程序 (也可按「停止」或 Ctrl+C)\n"
            "  version / update            顯示目前版本 / 檢查 GitHub 上的新版\n"
            "\n"
            "小技巧：\n"
            "  ↑ / ↓ 翻歷史指令 (會保存在 .flasher_history)，Esc 清空輸入框\n"
            "  執行 adb shell 這類持續程序時，輸入的內容會送進該程序，可以連續下 shell 指令\n"
            "  右側「⚡ 常用指令」可快速帶入，只會填入不會直接執行\n" + "-" * 72
        )

    # ------------------------------------------------------------------ 一般操作
    def check_fastboot(self):
        self.run_command_async([self.get_tool_cmd("fastboot"), "devices"], "Fastboot 連線檢查完畢")

    def check_adb(self):
        adb = self.get_tool_cmd("adb")

        def check_seq():
            self.tlog("\n=== 檢查 ADB 版本與裝置連線 ===")
            try:
                for cmd in ([adb, "version"], [adb, "devices", "-l"]):
                    self.tlog(f"\n> 執行: {' '.join(cmd)}")
                    out = self.proc_output(self.run_capture(cmd, timeout=20))
                    if out:
                        self.tlog(out)
                self.tlog("✅ ADB 連線與版本檢查完畢")
            except FileNotFoundError:
                self.tlog("❌ 找不到 adb，請先點擊右上角「⬇️ 下載/更新最新 ADB」。")
            except Exception as e:
                self.tlog(f"❌ 發生例外錯誤: {e}")

        threading.Thread(target=check_seq, daemon=True).start()

    def flash_images(self):
        selected = []
        for part, _ in FLASH_IMAGES:
            path = self.img_paths[part].get().strip()
            if path:
                if not os.path.isfile(path):
                    messagebox.showwarning("檔案不存在", f"{part}.img 的路徑找不到檔案：\n{path}")
                    return
                selected.append((part, path))

        if not selected:
            messagebox.showwarning("缺少檔案", "請至少選擇一個要刷入的鏡像 (boot / init_boot / vendor_boot / dtbo / recovery)！")
            return

        summary = "\n".join(f"  • {p}  ←  {os.path.basename(f)}" for p, f in selected)
        if not messagebox.askyesno("確認刷入", f"即將以 fastboot 刷入以下分割區：\n\n{summary}\n\n確定要繼續嗎？"):
            return

        fb = self.get_tool_cmd("fastboot")
        self.btn_flash_img.configure(state="disabled")

        def flash_sequence():
            try:
                self.tlog("\n=== 開始刷入前置鏡像 ===")
                total = len(selected)
                for idx, (part, path) in enumerate(selected, start=1):
                    self.tprogress(int((idx - 1) * 100 / total), "刷入前置鏡像")
                    cmd = [fb, "flash", part, path]
                    self.tlog(f"\n> 執行: {' '.join(cmd)}")
                    proc = self.run_capture(cmd)
                    self.tlog(self.proc_output(proc))
                    if proc.returncode != 0:
                        self.tlog(f"❌ 刷入 {part} 時發生錯誤，已中止後續步驟！")
                        return
                    self.tlog(f"✅ {part}.img 刷入完成")
                self.tprogress(100, "✅ 前置鏡像刷入完成")
                self.tlog("🎉 前置鏡像全部刷入成功！現在請點擊「2. Fastboot 重啟進 Recovery」。")
            except FileNotFoundError:
                self.tlog("❌ 找不到 fastboot，請先點擊右上角「⬇️ 下載/更新最新 ADB」。")
            except Exception as e:
                self.tlog(f"❌ 發生例外錯誤: {e}")
            finally:
                self.ui(lambda: self.btn_flash_img.configure(state="normal"))

        threading.Thread(target=flash_sequence, daemon=True).start()

    def reboot_recovery(self):
        self.run_command_async(
            [self.get_tool_cmd("fastboot"), "reboot", "recovery"],
            "已發送 Fastboot 重啟指令！進入 Recovery 後請依 ROM 說明決定是否 Format Data。",
        )

    def fastboot_reboot_system(self):
        self.run_command_async([self.get_tool_cmd("fastboot"), "reboot"], "已發送 Fastboot 重啟系統指令！")

    def sideload_rom(self):
        rom = self.rom_path.get().strip()
        if not os.path.isfile(rom) or not rom.lower().endswith(".zip"):
            messagebox.showwarning("缺少檔案", "請先選擇 ROM 刷機包 (.zip)！")
            return

        size_gb = os.path.getsize(rom) / (1024**3)
        self.log(f"\n⏳ 準備進行主系統 ADB Sideload (檔案大小: {size_gb:.2f} GB)，請耐心等候...")
        self.log(
            "💡 提示：進度停在 47% 左右或顯示 Total xfer: 1.00x 為正常現象。\n"
            "👉 若接下來要刷入 Magisk / KernelSU，請先點擊「4a. 重啟至 Recovery」後再刷！"
        )
        self.run_command_async(
            [self.get_tool_cmd("adb"), "sideload", rom],
            "主系統 Sideload 結束！若不刷 Root 可直接點「5. 重啟進入系統」；若要刷請先重啟至 Recovery。",
            track_sideload=True,
        )

    def sideload_addon(self):
        addon = self.addon_path.get().strip()
        if not os.path.isfile(addon):
            messagebox.showwarning("缺少檔案", "請先在上方「Magisk / KSU」欄位選擇要刷入的 .zip 或 .apk 檔案！")
            return

        target_zip, temp_zip = addon, None
        if addon.lower().endswith(".apk"):
            temp_zip = addon[:-4] + "_sideload_temp.zip"
            try:
                shutil.copy2(addon, temp_zip)
                target_zip = temp_zip
                self.log(f"\n🔄 偵測到 .apk 格式，已自動建立暫存副本: {os.path.basename(temp_zip)}")
            except Exception as e:
                temp_zip = None
                self.log(f"⚠️ 無法建立暫存 .zip，將直接嘗試刷入原檔: {e}")

        size_mb = os.path.getsize(target_zip) / (1024**2)
        self.log(f"\n🧩 準備刷入附加元件: {os.path.basename(addon)} ({size_mb:.1f} MB)")
        self.log("💡 請確認手機已在 Recovery 的「Apply Update → Apply from ADB」模式（出現簽名警告請在手機點 Yes）。")
        self.run_command_async(
            [self.get_tool_cmd("adb"), "sideload", target_zip],
            "附加元件刷入完成！現在可以點擊「5. 重啟進入系統 (Reboot System)」開機。",
            track_sideload=True,
            cleanup_file=temp_zip,
        )

    def adb_reboot_recovery(self):
        self.log("\n🔄 正在透過 ADB 將手機重啟至 Recovery (切換系統槽位)...")
        self.run_command_async(
            [self.get_tool_cmd("adb"), "reboot", "recovery"],
            "已發送重啟至 Recovery 指令！進入後請再選 Apply Update → Apply from ADB，即可點 4b 刷入 Root。",
        )

    def adb_reboot_system(self):
        self.log("\n🎉 正在透過 ADB 將手機重啟進入系統...")
        self.run_command_async(
            [self.get_tool_cmd("adb"), "reboot"],
            "已發送重啟系統指令！刷新 ROM 後首次開機約需 5~10 分鐘，請耐心等候。",
        )

    # ------------------------------------------------------------------ 自動更新
    def cleanup_old_exe(self):
        """刪除上次更新留下的舊版 .old 檔"""
        if getattr(sys, "frozen", False):
            old = sys.executable + ".old"
            try:
                if os.path.exists(old):
                    os.remove(old)
            except Exception:
                pass

    def check_for_update(self, silent=True):
        if getattr(self, "_update_busy", False):
            return
        self._update_busy = True
        self.btn_update.configure(state="disabled", text="⏳ 檢查中...")

        def task():
            try:
                req = urllib.request.Request(
                    RELEASES_API,
                    headers={"Accept": "application/vnd.github+json", "User-Agent": "FlasherTool"},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.load(resp)
                tag = data.get("tag_name", "")
                if parse_version(tag) > parse_version(APP_VERSION):
                    self.ui(self.prompt_update, data)
                elif not silent:
                    self.tlog(f"✅ 目前已是最新版 v{APP_VERSION}")
                    self.ui(messagebox.showinfo, "檢查更新", f"目前已是最新版 v{APP_VERSION}")
            except Exception as e:
                if not silent:
                    self.tlog(f"⚠️ 檢查更新失敗: {e}")
                    self.ui(messagebox.showwarning, "檢查更新", f"無法連線到 GitHub 檢查更新：\n{e}")
            finally:
                self._update_busy = False
                self.ui(lambda: self.btn_update.configure(state="normal", text="🔄 檢查更新"))

        threading.Thread(target=task, daemon=True).start()

    def prompt_update(self, release):
        tag = release.get("tag_name", "")
        notes = (release.get("body") or "").strip()
        # 對話框是純文字：去掉圖片、標題 #、粗體 **、程式碼 ` 等 Markdown 符號
        notes = notes.replace("\r", "")
        notes = re.sub(r"!\[[^\]]*\]\([^)]*\)\s*", "", notes)
        notes = re.sub(r"^#+\s*", "", notes, flags=re.M)
        notes = notes.replace("**", "").replace("`", "")
        if len(notes) > 700:
            notes = notes[:700].rstrip() + "\n…"
        self.log(f"\n🆕 發現新版本 {tag}（目前 v{APP_VERSION}）")
        if not messagebox.askyesno(
            f"發現新版本 {tag}",
            f"目前版本：v{APP_VERSION}\n最新版本：{tag}\n\n{notes}\n\n要立即下載並更新嗎？",
        ):
            self.log("ℹ️ 已略過本次更新，可隨時按右上角「🔄 檢查更新」")
            return

        asset = next(
            (a for a in release.get("assets", []) if a.get("name", "").lower().endswith(".exe")), None
        )
        if not getattr(sys, "frozen", False) or asset is None:
            # 以 .py 原始碼執行時無法自我替換，改開下載頁
            self.log(f"🌐 已開啟下載頁面：{release.get('html_url', RELEASES_PAGE)}")
            webbrowser.open(release.get("html_url", RELEASES_PAGE))
            return
        self.download_and_apply_update(tag, asset)

    def download_and_apply_update(self, tag, asset):
        cur_exe = sys.executable
        new_exe = cur_exe + ".new"
        old_exe = cur_exe + ".old"
        url = asset["browser_download_url"]
        expected = (asset.get("digest") or "").removeprefix("sha256:").lower()
        self.btn_update.configure(state="disabled", text="⏳ 下載中...")
        self.update_progress_ui(0, f"下載更新 {tag}")

        def task():
            try:
                self.tlog(f"⬇️ 正在下載 {asset['name']} ({asset.get('size', 0) / 1024**2:.1f} MB)...")
                urllib.request.urlretrieve(url, new_exe, reporthook=self._make_reporthook(f"下載更新 {tag}"))

                if expected:
                    h = hashlib.sha256()
                    with open(new_exe, "rb") as f:
                        for chunk in iter(lambda: f.read(1024 * 1024), b""):
                            h.update(chunk)
                    if h.hexdigest() != expected:
                        os.remove(new_exe)
                        raise RuntimeError("SHA-256 校驗不符，檔案可能損毀，已取消更新")
                    self.tlog("🔒 SHA-256 校驗通過")

                # Windows 允許改名執行中的 exe：舊檔改成 .old，新檔放到原位置
                if os.path.exists(old_exe):
                    os.remove(old_exe)
                os.replace(cur_exe, old_exe)
                try:
                    os.replace(new_exe, cur_exe)
                except Exception:
                    os.replace(old_exe, cur_exe)  # 還原
                    raise

                self.tprogress(100, f"✅ 已更新至 {tag}")
                self.tlog(f"🎉 已更新至 {tag}，即將重新啟動...")
                self.ui(self.restart_after_update, tag)
            except Exception as e:
                self.tlog(f"❌ 更新失敗: {e}")
                try:
                    if os.path.exists(new_exe):
                        os.remove(new_exe)
                except Exception:
                    pass
                self.ui(lambda: self.btn_update.configure(state="normal", text="🔄 檢查更新"))

        threading.Thread(target=task, daemon=True).start()

    def restart_after_update(self, tag):
        messagebox.showinfo("更新完成", f"已更新至 {tag}！\n按確定後會自動重新啟動。")
        env = os.environ.copy()
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # 讓新程序使用自己的暫存目錄
        for k in list(env):
            if k.startswith("_PYI") or k == "_MEIPASS2":
                env.pop(k, None)
        try:
            subprocess.Popen([sys.executable], env=env, close_fds=True, cwd=get_exe_dir())
        except Exception as e:
            messagebox.showwarning("重新啟動失敗", f"請手動重新開啟程式。\n{e}")
        self.on_closing()

    def on_closing(self):
        for p in list(self.running_procs):
            self.kill_proc(p)
        try:
            adb = self.get_tool_cmd("adb")
            if os.path.isfile(adb):
                subprocess.run([adb, "kill-server"], creationflags=no_window_flag(), timeout=5)
        except Exception:
            pass
        self.destroy()


if __name__ == "__main__":
    app = FlasherApp()
    app.mainloop()

import contextlib
import encodings.idna  # noqa: F401  打包成 EXE 時 urllib 連網需要（否則會出現 unknown encoding: idna）
import hashlib
import io
import json
import locale
import logging
import logging.handlers
import os
import platform
import posixpath
import queue
import re
import shlex
import glob
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import sqlite3
import threading
import time
import tkinter as tk
import urllib.request
import webbrowser
import uuid
import zipfile
import zlib
from collections import deque
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import customtkinter as ctk

# ── 錯誤日誌 ──────────────────────────────────────────────
# 程式裡很多地方抓到錯誤會略過、不讓程式當掉；以前這些錯誤直接消失，刷機失敗時看不出原因。
# 現在統一記到程式資料夾的 logs/flasher_error.log（滾動：每個檔最多 1 MB，保留 3 個）。
# 只記錯誤類型、訊息和出錯位置，不記設定內容或其他個人資料（路徑裡可能有電腦使用者名稱）。
ERROR_LOG_NAME = "flasher_error.log"
ERROR_LOG_MAX_BYTES = 1_000_000
ERROR_LOG_BACKUPS = 2
ERROR_LOG_REPEAT_SECS = 60  # 同一個位置一直出錯（例如在迴圈裡）時，60 秒內只記一次，避免洗版
_errlog = logging.getLogger("flasher")
_errlog.setLevel(logging.DEBUG)
_errlog.propagate = False
_errlog.addHandler(logging.NullHandler())
logging.raiseExceptions = False  # 日誌寫不進去也不要影響程式
_ERROR_LOG_FILE = None
_err_seen = {}


def log_exc(level=logging.WARNING):
    """在 except 區塊裡呼叫：把抓到的錯誤記到錯誤日誌，原本的流程照舊。
    WARNING 以上會附上完整的錯誤追蹤；刻意忽略的小錯誤（DEBUG）和找不到檔案（INFO）只記一行。"""
    try:
        etype, exc, _tb = sys.exc_info()
        if exc is None:
            return
        if level >= logging.WARNING and isinstance(exc, (FileNotFoundError, ModuleNotFoundError)):
            level = logging.INFO  # 找不到檔案／選用模組大多是正常情況（例如第一次執行還沒有設定檔），只記一行
        caller = sys._getframe(1)
        key = (caller.f_code.co_filename, caller.f_lineno)
        now = time.monotonic()
        seen = _err_seen.get(key)
        if seen and now - seen[0] < ERROR_LOG_REPEAT_SECS:
            seen[1] += 1
            return
        repeat = f"（前 {ERROR_LOG_REPEAT_SECS} 秒內同一處另外又發生 {seen[1]} 次）" if seen and seen[1] else ""
        _err_seen[key] = [now, 0]
        _errlog.log(level, "%s: %s%s", etype.__name__, exc, repeat,
                    exc_info=level >= logging.WARNING, stacklevel=2)
    except Exception:  # 記日誌本身出錯就算了，不能因此讓程式當掉
        pass


def error_log_file():
    """錯誤日誌的位置（程式資料夾不能寫入時會改放在暫存資料夾）"""
    return _ERROR_LOG_FILE or os.path.join(get_exe_dir(), "logs", ERROR_LOG_NAME)


def setup_error_log():
    """啟動時開啟錯誤日誌檔，並接上「沒被抓到的錯誤」（主程式、背景執行緒）"""
    global _ERROR_LOG_FILE
    if _ERROR_LOG_FILE:
        return _ERROR_LOG_FILE
    for folder in (os.path.join(get_exe_dir(), "logs"), os.path.join(tempfile.gettempdir(), "FlasherTool", "logs")):
        try:
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, ERROR_LOG_NAME)
            with open(path, "a", encoding="utf-8"):
                pass
            handler = logging.handlers.RotatingFileHandler(
                path, maxBytes=ERROR_LOG_MAX_BYTES, backupCount=ERROR_LOG_BACKUPS, encoding="utf-8")
        except Exception:
            continue
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s [%(funcName)s:%(lineno)d] %(message)s", "%Y-%m-%d %H:%M:%S"))
        _errlog.addHandler(handler)
        _ERROR_LOG_FILE = path
        break
    else:
        return None
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_thread_uncaught
    _errlog.info("===== %s v%s 啟動（%s，Python %s，EXE: %s）=====", APP_TITLE, APP_VERSION,
                 platform.platform(), platform.python_version(), bool(getattr(sys, "frozen", False)))
    return _ERROR_LOG_FILE


_orig_excepthook = sys.excepthook
_orig_thread_excepthook = threading.excepthook


def _log_uncaught(etype, exc, tb):
    if not issubclass(etype, KeyboardInterrupt):
        _errlog.critical("沒被抓到的錯誤 %s: %s", etype.__name__, exc, exc_info=(etype, exc, tb))
    _orig_excepthook(etype, exc, tb)


def _log_thread_uncaught(args):
    if args.exc_type is not SystemExit:
        name = args.thread.name if args.thread else "?"
        _errlog.error("背景執行緒 %s 沒被抓到的錯誤 %s: %s", name, args.exc_type.__name__, args.exc_value,
                      exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    if sys.stderr:  # 打包成視窗程式時沒有 stderr
        _orig_thread_excepthook(args)



try:  # 拖放檔案 (選用)
    from tkinterdnd2 import DND_FILES, TkinterDnD

    HAS_DND = True
except Exception:  # pragma: no cover
    HAS_DND = False

APP_TITLE = "刷機小幫手-奇奇828"
APP_VERSION = "1.3.49"  # 發新版時要跟 GitHub 標籤 (v1.2.0) 一致
GITHUB_REPO = "4CHI828/FlasherTool"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
# 小米 USB 驅動不放在原始碼裡，放在固定標籤 drivers 的 Release 附件；下載後核對 SHA-256，內容不符就不安裝
XIAOMI_DRIVER_NAME = "xiaomi_usb_driver.rar"
XIAOMI_DRIVER_URL = f"https://github.com/{GITHUB_REPO}/releases/download/drivers/{XIAOMI_DRIVER_NAME}"
XIAOMI_DRIVER_SHA256 = "2d826ddf740164a66313055e0332ffb9a80ce21d6184dd1bcd7b61a837790c97"
XIAOMI_DRIVER_SIZE = 8672261

IS_WIN = os.name == "nt"
EXE_SUFFIX = ".exe" if IS_WIN else ""
# Windows 的 cmd.exe 內建指令 (dir、ipconfig…) 輸出為系統編碼 (繁中通常是 cp950)
SHELL_ENCODING = locale.getpreferredencoding(False) if IS_WIN else "utf-8"

# 介面語言：啟動時由設定檔決定 (zh / en)
LANG = "zh"


def T(text, **kw):
    """翻譯：英文模式查 EN 字典，找不到就用原文"""
    out = EN.get(text, text) if LANG == "en" else text
    return out.format(**kw) if kw else out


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

# 前置鏡像：全部選填，有填才刷 (順序：長名稱在前，拖放比對時才不會把 init_boot 判成 boot)
FLASH_PARTS = ["init_boot", "vendor_boot", "boot", "dtbo", "recovery"]
FLASH_ORDER = ["boot", "init_boot", "vendor_boot", "dtbo", "recovery"]
BACKUP_PARTS = ["boot", "init_boot", "vendor_boot", "dtbo", "vbmeta", "recovery"]
# 基頻／IMEI 相關分割區（高通 modemst/fsg、三星 efs、聯發科 nvram/nvdata/protect 等）；手機上沒有的會自動略過
IMEI_PARTS = ["modemst1", "modemst2", "fsg", "fsc", "persist", "efs", "sec_efs", "nvdata", "nvram", "nvcfg",
              "protect1", "protect2", "proinfo", "oplusreserve1"]


def parse_flash_script(path, root):
    """解析線刷包的 flash_all(.bat/.sh)：回傳 (指令清單, 要求的 product 或 None)。
    指令是 fastboot 參數（不含 fastboot 與 -s）；["__wait__"] 代表等待手機回到 Fastboot、["__sleep__"] 代表暫停幾秒。
    為了安全，任何 oem／flashing 指令（包括上鎖 Bootloader）一律略過。"""
    cmds, product = [], None
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    for raw in lines:
        line = raw.strip().lstrip("@")
        low = line.lower()
        if not line or low.startswith(("rem ", "::", "#", "echo", "set ", "if ", "exit", "pause", "goto", ":")):
            continue
        m = re.search(r"product:\s*\*?\s*([A-Za-z0-9_.\-]+)", line)
        if m and "getvar" in low:
            product = product or m.group(1)
            continue
        if low.startswith(("ping ", "timeout ", "sleep ")):
            cmds.append(["__sleep__"])
            continue
        if not re.match(r"^(\S*[\\/])?fastboot(\.exe)?\b", line, re.I):
            continue
        line = re.split(r"\s\|\|?\s|\s2>&1|\s>\s*nul|\s&&\s", line)[0]
        line = (line.replace("%~dp0", root + "/").replace("`dirname $0`/", root + "/")
                .replace("$(dirname $0)/", root + "/").replace('"$@"', "").replace("$*", "").replace("%*", ""))
        try:
            toks = shlex.split(line.replace("\\", "/"), posix=True)
        except ValueError:
            toks = line.replace("\\", "/").split()
        toks = [t for t in toks[1:] if t]
        args = [t for t in toks if not t.startswith("-") or t in ("-w", "--skip-reboot", "--set-active")
                or t.startswith("--set-active=") or t.startswith("--slot")]
        if not args:
            continue
        flags = [t for t in args if t.startswith("-")]
        rest = [t for t in args if not t.startswith("-")]
        if not rest:
            continue
        args = flags + rest
        sub = rest[0].lower()
        if sub in ("oem", "flashing"):
            continue  # 絕不自動上鎖／解鎖 Bootloader
        if sub in ("flash", "erase", "set_active", "reboot", "reboot-bootloader", "update"):
            fixed = []
            for t in args:
                if "/" in t:
                    t = os.path.normpath(t)
                fixed.append(t)
            if sub == "flash" and len(fixed) >= 3 and not os.path.isabs(fixed[-1]):
                fixed[-1] = os.path.join(root, fixed[-1])
            if sub == "update" and not os.path.isabs(fixed[-1]):
                fixed[-1] = os.path.join(root, fixed[-1])
            cmds.append(fixed)
            if sub == "reboot-bootloader" or (sub == "reboot" and len(rest) > 1 and rest[1] in ("bootloader", "fastboot")):
                cmds.append(["__wait__"])
    return cmds, product


def parse_anti_ver(path):
    """小米線刷包的防回滾版本（腳本裡的 CURRENT_ANTI_VER=N）；沒有寫就回傳 None"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            m = re.search(r"CURRENT_ANTI_VER\s*=\s*(\d+)", f.read())
        return int(m.group(1)) if m else None
    except OSError:
        return None


def fb_sub(cmd):
    """fastboot 參數清單裡的子指令（略過 -w 之類的選項）與它後面的第一個參數"""
    rest = [t for t in cmd if not t.startswith("-")]
    return (rest[0] if rest else ""), (rest[1] if len(rest) > 1 else "")


def find_fastboot_rom_root(folder):
    """在解壓後的資料夾裡找出含有 flash_all 腳本的那一層"""
    if not folder or not os.path.isdir(folder):
        return None
    for dirpath, _dirs, files in os.walk(folder):
        names = {f.lower() for f in files}
        if names & {"flash_all.bat", "flash_all.sh", "flash-all.bat", "flash-all.sh"}:
            return dirpath
    return None
ROOT_PARTITIONS = ["boot", "init_boot"]
DRIVER_RECHECK_SEC = 30  # 偵測不到手機時，每隔幾秒檢查一次 Windows 是否缺驅動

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
DIRECT_TOOLS = ("adb", "fastboot", "payload-dumper-go")
HISTORY_LIMIT = 300
FONT_SCALES = {"s": 0.9, "m": 1.0, "l": 1.2}  # 字體大小：小 / 中 / 大（整個介面一起縮放）
LOG_MIN_H = 60  # 日誌區最小高度
# 「裝置工具」「App 管理」分頁第一次點到才建立；只在這兩頁建立的屬性列在這裡，
# 其他功能先用到時（例如狀態列的「無線」按鈕要用 wifi_host）會自動先把那一頁建好。
# tests/check.py 會檢查這份清單有沒有漏掉。
LAZY_TAB_ATTRS = {
    "tools": {"_mi_win", "_section_openers", "btn_backup", "btn_record", "btn_restore", "btn_unlock_bl", "btn_wifi_scan",
              "slot_title", "tools_scroll", "wifi_auto", "wifi_host", "wifi_keep", "wifi_results", "wifi_section"},
    "apps": {"app_columns", "app_count", "app_tree", "cat_menu"},
    "files": {"fm_path", "fm_items", "fm_tree", "fm_status", "fm_filter", "fm_sort"},
}
TABS_MIN_H = 150  # 拖大日誌區時，上方分頁至少保留的高度
MONITOR_INTERVAL = 2.5

# 顏色 (淺色, 深色)
C_ACCENT = ("#1F7A70", "#2A9D8F")
C_MUTED = ("#6B7280", "#9CA3AF")
C_STATUS = ("#1D5F66", "#A8DADC")
C_GRAY_BTN = ("#9CA3AF", "#374151")
C_GRAY_HOVER = ("#6B7280", "#4B5563")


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


def settings_path():
    return os.path.join(get_exe_dir(), "flasher_settings.json")


def load_settings():
    # 主檔讀不到（例如寫到一半斷電）就改讀上一次的備份
    for path in (settings_path(), settings_path() + ".bak"):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            log_exc()
            continue
    return {}


def no_window_flag():
    return subprocess.CREATE_NO_WINDOW if IS_WIN else 0


def open_path(path):
    """用系統預設程式開啟檔案或資料夾"""
    try:
        if IS_WIN:
            os.startfile(path)  # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        log_exc()


def timestamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def looks_like_rom_zip(path):
    """判斷 zip 是否為 ROM：內含 payload.bin 或 recovery 刷機腳本"""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        return "payload.bin" in names or "META-INF/com/google/android/update-binary" in names
    except Exception:
        log_exc()
        return False


_ROM_INFO_CACHE = {}


def rom_info(path):
    """檢查 ROM zip：能否讀取（下載不完整的 zip 會讀不到目錄）、格式、Android 版本、安全性修補日期"""
    try:
        st = os.stat(path)
    except OSError:
        log_exc(logging.DEBUG)
        return {"ok": False, "error": "not found"}
    key = (path, st.st_size, st.st_mtime)
    if key in _ROM_INFO_CACHE:
        return _ROM_INFO_CACHE[key]
    info = {"ok": True, "size": st.st_size}
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "payload.bin" in names:
                info["kind"] = "payload.bin"
                zi = zf.getinfo("payload.bin")
                if zi.header_offset + zi.compress_size > st.st_size:
                    info.update(ok=False, error="truncated")
            elif any(n.endswith(".new.dat.br") or n.endswith(".new.dat") for n in names):
                info["kind"] = "block (new.dat)"
            elif any(n.endswith(".img") for n in names):
                info["kind"] = "images"
            meta = {}
            if "META-INF/com/android/metadata" in names:
                for line in zf.read("META-INF/com/android/metadata").decode("utf-8", "replace").splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        meta[k.strip()] = v.strip()
            fp = meta.get("post-build", "")
            m = re.search(r":(\d+(?:\.\d+)*)/", fp)
            if m:
                info["android"] = m.group(1)
            if meta.get("post-security-patch-level"):
                info["patch"] = meta["post-security-patch-level"]
            if meta.get("ota-type"):
                info["ota"] = meta["ota-type"]
    except zipfile.BadZipFile:
        log_exc(logging.DEBUG)
        info.update(ok=False, error="badzip")
    except Exception as e:
        log_exc()
        info.update(ok=False, error=str(e))
    _ROM_INFO_CACHE[key] = info
    return info


def rom_target_devices(path):
    """讀取 ROM 適用的機型代號 (OTA metadata 的 pre-device，或 updater-script 的 assert)"""
    targets = []
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "META-INF/com/android/metadata" in names:
                text = zf.read("META-INF/com/android/metadata").decode("utf-8", "replace")
                for line in text.splitlines():
                    if line.startswith("pre-device="):
                        targets += [t.strip() for t in line.split("=", 1)[1].split(",") if t.strip()]
            if not targets and "META-INF/com/google/android/updater-script" in names:
                text = zf.read("META-INF/com/google/android/updater-script").decode("utf-8", "replace")
                targets += re.findall(r'getprop\("ro\.(?:product\.)?device"\)\s*==\s*"([^"]+)"', text)
    except Exception:
        log_exc()
    seen = []
    for t in targets:
        if t and t not in seen:
            seen.append(t)
    return seen


def find_rom_image_member(names, part):
    """非 A/B 機型的 ROM（沒有 payload.bin）：在 zip 檔名清單裡找 {part}.img 或 images/{part}.img（不分大小寫）"""
    for n in names:
        if n.lower() in (f"{part}.img", f"images/{part}.img"):
            return n
    return None


def rom_root_partition(path):
    """從 ROM 判斷 Root 要修補 boot 還是 init_boot：ROM 裡有 init_boot（Android 13 以後出廠的 GKI 機型）就是 init_boot，
    只有 boot 就是 boot；不是 ROM 或讀不出來回傳 None"""
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
            if "payload.bin" not in names:  # 非 A/B：鏡像直接放在 zip 裡
                for part in ("init_boot", "boot"):
                    if find_rom_image_member(names, part):
                        return part
                return None
        f, base, length = open_payload(path)
        try:
            names = {p["name"] for p in parse_payload(f, base, length)["parts"]}
        finally:
            f.close()
        for part in ("init_boot", "boot"):
            if part in names:
                return part
    except Exception:
        log_exc(logging.DEBUG)
    return None


def device_root_partition(first_api):
    """沒有 ROM 可以看時，用手機出廠時的 API 等級推測：Android 13（API 33）以後出廠的機型用 init_boot"""
    try:
        return "init_boot" if int(str(first_api).strip()) >= 33 else "boot"
    except (TypeError, ValueError):
        return None


def download_verified(url, dest, sha256, reporthook=None):
    """下載到 dest，SHA-256 相符才保留；不符或下載失敗會刪掉暫存檔並拋出例外"""
    tmp = dest + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    try:
        urllib.request.urlretrieve(url, tmp, reporthook=reporthook)
        got = file_sha256(tmp)
        if got.lower() != sha256.lower():
            raise ValueError(T("下載的檔案內容不符（SHA-256 {g}），已刪除", g=got[:16] + "…"))
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                log_exc(logging.DEBUG)
    return dest


def classify_image(filename):
    """依檔名判斷鏡像屬於哪個分割區；修補檔回傳 'patched'"""
    stem = os.path.splitext(os.path.basename(filename))[0].lower()
    if "patched" in stem:
        return "patched"
    for part in FLASH_PARTS:  # 長名稱優先
        if stem == part or stem.startswith(part + "_") or stem.startswith(part + "-"):
            return part
    return None


def parse_getprop(text):
    props = {}
    for m in re.finditer(r"^\[([^\]]+)\]:\s*\[(.*)\]\s*$", text, re.M):
        props[m.group(1)] = m.group(2)
    return props


def parse_patched_stat(text, since=None):
    """解析手機上 stat -c '%s %Y %n' 的輸出（最新的 *patched*.img）：回傳 (路徑, 大小)；
    沒有檔案、格式不對、或檔案比 since（手機時間，秒）還舊（以前留下的舊修補檔）時回傳 None"""
    for line in reversed((text or "").strip().splitlines()):
        parts = line.strip().split(" ", 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit() and parts[2].startswith("/"):
            size, mtime, path = int(parts[0]), int(parts[1]), parts[2]
            if since is not None and mtime < since - 5:
                return None
            return path, size
    return None


def parse_getvar_all(text):
    """fastboot getvar all 的輸出：(bootloader) key: value"""
    vars_ = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("(bootloader)"):
            line = line[len("(bootloader)"):].strip()
        m = re.match(r"^([\w\-.:]+?):\s*(.*)$", line)
        if m and m.group(1) not in vars_:
            vars_[m.group(1)] = m.group(2).strip()
    return vars_


# ---- Windows USB 驅動（Fastboot / ADB 偵測不到手機的常見原因）
GOOGLE_USB_DRIVER_URL = "https://dl.google.com/android/repository/usb_driver_r13-windows.zip"
OEM_DRIVER_PAGE = "https://developer.android.com/studio/run/oem-usb"
# USB 廠商編號 (VID) → (品牌, 原廠驅動頁面；None 代表改用網頁搜尋)
USB_VENDORS = {
    "18D1": ("Google", None),
    "04E8": ("Samsung", "https://developer.samsung.com/galaxy/others/android-usb-driver-for-windows"),
    "2717": ("Xiaomi", None),
    "22B8": ("Motorola", "https://motorola-global-portal.custhelp.com/app/answers/detail/a_id/88481/"),
    "0B05": ("ASUS", "https://www.asus.com/support/Download-Center/"),
    "12D1": ("Huawei", "https://consumer.huawei.com/en/support/index.htm"),
    "1004": ("LG", "https://www.lg.com/us/support/software-firmware"),
    "054C": ("Sony", None),
    "0BB4": ("HTC", "https://www.htc.com/support"),
    "19D2": ("ZTE", None),
    "0502": ("Acer", "https://www.acer.com/worldwide/support/"),
    "22D9": ("OPPO / Realme", None),
    "2A70": ("OnePlus", None),
    "2D95": ("vivo", None),
}
AUTO_BIND_PS = r'''
param([string]$Inf, [string]$Ids, [string]$Want)
$ErrorActionPreference = 'Continue'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class Binder {
  [StructLayout(LayoutKind.Sequential)] public struct DEVINFO { public uint cbSize; public Guid ClassGuid; public uint DevInst; public IntPtr Reserved; }
  [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct INSTALLPARAMS {
    public uint cbSize; public uint Flags; public uint FlagsEx; public IntPtr hwndParent; public IntPtr InstallMsgHandler;
    public IntPtr InstallMsgHandlerContext; public IntPtr FileQueue; public UIntPtr ClassInstallReserved; public uint Reserved;
    [MarshalAs(UnmanagedType.ByValTStr, SizeConst=260)] public string DriverPath; }
  [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct DRVINFO {
    public uint cbSize; public uint DriverType; public UIntPtr Reserved;
    [MarshalAs(UnmanagedType.ByValTStr, SizeConst=256)] public string Description;
    [MarshalAs(UnmanagedType.ByValTStr, SizeConst=256)] public string MfgName;
    [MarshalAs(UnmanagedType.ByValTStr, SizeConst=256)] public string ProviderName;
    public uint DateLow; public uint DateHigh; public ulong DriverVersion; }
  [DllImport("setupapi.dll", SetLastError=true)] static extern IntPtr SetupDiCreateDeviceInfoList(IntPtr cls, IntPtr hwnd);
  [DllImport("setupapi.dll", SetLastError=true, CharSet=CharSet.Unicode)] static extern bool SetupDiOpenDeviceInfo(IntPtr set, string id, IntPtr hwnd, uint flags, ref DEVINFO d);
  [DllImport("setupapi.dll", SetLastError=true)] static extern bool SetupDiSetSelectedDevice(IntPtr set, ref DEVINFO d);
  [DllImport("setupapi.dll", SetLastError=true, CharSet=CharSet.Unicode)] static extern bool SetupDiGetDeviceInstallParams(IntPtr set, ref DEVINFO d, ref INSTALLPARAMS p);
  [DllImport("setupapi.dll", SetLastError=true, CharSet=CharSet.Unicode)] static extern bool SetupDiSetDeviceInstallParams(IntPtr set, ref DEVINFO d, ref INSTALLPARAMS p);
  [DllImport("setupapi.dll", SetLastError=true)] static extern bool SetupDiBuildDriverInfoList(IntPtr set, ref DEVINFO d, uint type);
  [DllImport("setupapi.dll", SetLastError=true, CharSet=CharSet.Unicode)] static extern bool SetupDiEnumDriverInfo(IntPtr set, ref DEVINFO d, uint type, uint idx, ref DRVINFO drv);
  [DllImport("setupapi.dll", SetLastError=true, CharSet=CharSet.Unicode)] static extern bool SetupDiSetSelectedDriver(IntPtr set, ref DEVINFO d, ref DRVINFO drv);
  [DllImport("setupapi.dll", SetLastError=true)] static extern bool SetupDiCallClassInstaller(uint fn, IntPtr set, ref DEVINFO d);
  [DllImport("setupapi.dll", SetLastError=true)] static extern bool SetupDiDestroyDeviceInfoList(IntPtr set);
  [DllImport("newdev.dll", SetLastError=true, CharSet=CharSet.Unicode)] static extern bool UpdateDriverForPlugAndPlayDevicesW(IntPtr hwnd, string hwid, string inf, uint flags, out bool reboot);

  public static string UpdateByHwid(string hwid, string inf) {
    bool reboot; bool ok = UpdateDriverForPlugAndPlayDevicesW(IntPtr.Zero, hwid, inf, 1, out reboot);
    return ok ? "OK" + (reboot ? " (reboot needed)" : "") : "FAIL err=" + Marshal.GetLastWin32Error();
  }

  public static string ForceBind(string instanceId, string inf, string want) {
    Guid android = new Guid("3F966BD9-FA04-4ec5-991C-D326973B5128");
    IntPtr set = SetupDiCreateDeviceInfoList(IntPtr.Zero, IntPtr.Zero);
    if (set == (IntPtr)(-1)) return "FAIL CreateDeviceInfoList err=" + Marshal.GetLastWin32Error();
    try {
      DEVINFO d = new DEVINFO(); d.cbSize = (uint)Marshal.SizeOf(typeof(DEVINFO));
      if (!SetupDiOpenDeviceInfo(set, instanceId, IntPtr.Zero, 0, ref d)) return "FAIL OpenDeviceInfo err=" + Marshal.GetLastWin32Error();
      d.ClassGuid = android;
      if (!SetupDiSetSelectedDevice(set, ref d)) return "FAIL SetSelectedDevice err=" + Marshal.GetLastWin32Error();
      INSTALLPARAMS p = new INSTALLPARAMS(); p.cbSize = (uint)Marshal.SizeOf(typeof(INSTALLPARAMS));
      if (!SetupDiGetDeviceInstallParams(set, ref d, ref p)) return "FAIL GetInstallParams err=" + Marshal.GetLastWin32Error();
      p.Flags |= 0x00010000; p.DriverPath = inf;
      if (!SetupDiSetDeviceInstallParams(set, ref d, ref p)) return "FAIL SetInstallParams err=" + Marshal.GetLastWin32Error();
      if (!SetupDiBuildDriverInfoList(set, ref d, 1)) return "FAIL BuildDriverInfoList err=" + Marshal.GetLastWin32Error();
      DRVINFO pick = new DRVINFO(); bool found = false; string names = "";
      for (uint i = 0; ; i++) {
        DRVINFO drv = new DRVINFO(); drv.cbSize = (uint)Marshal.SizeOf(typeof(DRVINFO)); drv.DriverType = 1;
        if (!SetupDiEnumDriverInfo(set, ref d, 1, i, ref drv)) break;
        if (names.Length < 300) names += drv.Description + "; ";
        if (!found && drv.Description != null && drv.Description.IndexOf(want, StringComparison.OrdinalIgnoreCase) >= 0) { pick = drv; found = true; }
      }
      if (!found) return "FAIL no model matching '" + want + "' in INF. Models: " + names;
      if (!SetupDiSetSelectedDriver(set, ref d, ref pick)) return "FAIL SetSelectedDriver err=" + Marshal.GetLastWin32Error();
      if (!SetupDiCallClassInstaller(2, set, ref d)) return "FAIL InstallDevice err=" + Marshal.GetLastWin32Error();
      return "OK bound: " + pick.Description;
    } finally { SetupDiDestroyDeviceInfoList(set); }
  }
}
'@
Write-Output "INF: $Inf"
foreach ($id in ($Ids -split '\|')) {
  if (-not $id) { continue }
  Write-Output "== $id"
  $hwid = ($id -split '\\')[0..1] -join '\'
  Write-Output ("  [A] UpdateDriver (hwid $hwid): " + [Binder]::UpdateByHwid($hwid, $Inf))
  Write-Output ("  [B] ForceBind ($Want): " + [Binder]::ForceBind($id, $Inf, $Want))
}
'''


DRIVER_NAME_RE = re.compile(r"android|fastboot|bootloader|adb|composite", re.I)


def parse_usb_problem_devices(text):
    """解析 PowerShell 輸出的 JSON，回傳「手機相關、且驅動有問題」的 USB 裝置清單"""
    text = (text or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        log_exc(logging.DEBUG)
        return []
    if isinstance(data, dict):
        data = [data]
    out = []
    for d in data if isinstance(data, list) else []:
        pnp = str(d.get("PNPDeviceID") or "")
        m = re.search(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})", pnp)
        try:
            code = int(d.get("ConfigManagerErrorCode") or 0)
        except (TypeError, ValueError):
            log_exc(logging.DEBUG)
            code = 0
        if not m or code == 0:  # 0 = 驅動正常
            continue
        vid = m.group(1).upper()
        name = str(d.get("Name") or "")
        if vid not in USB_VENDORS and not DRIVER_NAME_RE.search(name):
            continue  # 不是手機的 USB 裝置（滑鼠、隨身碟等有問題也不要誤報）
        out.append({"name": name or "Unknown", "vid": vid, "pid": m.group(2).upper(), "code": code, "id": pnp})
    return out


HELPER_JAR = "flasher_helper.jar"
HELPER_REMOTE = "/data/local/tmp/flasher_helper.jar"
OLD_INSTALL_MS = 1262304000000  # 2010-01-01：系統 App 常顯示 1970/2009 這種假日期，視為未知


# ---- 自動分類規則與桌面整理
# 每條規則：(分類名稱, 完整套件名稱, 關鍵字)。依序比對，先符合的勝出。
# 關鍵字比對「使用者 App」的套件名稱與 App 名稱（不分大小寫）；系統 App 只看完整套件名稱，
# 避免幾百個系統元件被關鍵字誤分。程式旁放 launcher_categories.json 可覆寫這份內建規則。
CAT_RULES_FILE = "launcher_categories.json"
DEFAULT_CAT_RULES = [
    ("市場", ["co.tech.apkgames", "com.apkpure.aegon", "com.liteapks.androidapps", "com.android.vending",
            "com.revanced.net.revancedmanager"],
     ["apk", "store", "market", "revanced", "商店", "市集"]),
    ("系統", ["ccc71.at.free", "com.catalinagroup.callrecorder", "com.catalinagroup.callrecorder.helper",
            "com.chiller3.bcr", "com.topjohnwu.magisk", "me.weishu.kernelsu", "me.bmax.apatch",
            "io.chaldeaprjkt.gamespace", "org.lunaris.dolby", "com.android.axion.sandbox",
            "com.google.android.apps.safetyhub"],
     ["magisk", "kernelsu", "apatch", "root", "battery", "recorder", "dolby", "安全", "電池", "錄音"]),
    ("影音", ["com.hgplayer.app", "cc.astron.player", "com.codex.publicmediadownloader",
            "com.google.android.apps.photos", "com.android.camera", "com.caf.fmradio",
            "com.google.android.youtube"],
     ["player", "video", "music", "camera", "photo", "gallery", "radio", "youtube", "播放", "影音", "音樂", "相機", "相簿"]),
    ("網路", ["alook.browser", "com.google.android.googlequicksearchbox", "com.google.android.apps.bard",
            "org.zwanoo.android.speedtest", "com.overlook.android.fing", "com.idea.share"],
     ["browser", "speedtest", "wifi", "vpn", "share", "瀏覽器", "網路"]),
    ("導航天氣", ["com.kingwaytek.naviking3d", "tw.com.ainvest.outpack", "de.mdiener.rain.usa",
              "com.droid27.sensev2flipclockweather", "com.google.android.apps.weather", "com.t11.skyview",
              "com.google.android.apps.maps"],
     ["navi", "map", "weather", "rain", "導航", "天氣", "氣象", "測速"]),
    ("社群", ["com.facebook.katana", "com.instagram.android", "com.phantom.checker", "jp.naver.line.android",
            "com.facebook.orca", "org.telegram.messenger", "com.whatsapp", "com.discord"],
     ["facebook", "instagram", "whatsapp", "telegram", "messenger", "threads", "twitter", "discord"]),
    ("工具", ["com.estrongs.android.pop", "com.google.android.apps.nbu.files", "com.google.android.calculator",
            "com.google.android.calendar", "com.google.android.deskclock", "com.google.android.contacts",
            "com.clover.daysmatter"],
     ["file", "calculator", "calendar", "clock", "contacts", "notes", "檔案", "計算機", "日曆", "時鐘"]),
]
# 整理桌面時不放進資料夾、直接擺在桌面的 App
HOME_STANDALONE = ("com.android.settings",)
LAUNCHER_TMP_REMOTE = "/sdcard/Download/_flasher_launcher.db"
LAUNCHER_INTENT = ("#Intent;action=android.intent.action.MAIN;category=android.intent.category.LAUNCHER;"
                   "launchFlags=0x10200000;component={c};end")


def load_cat_rules():
    """讀取程式旁的 launcher_categories.json（格式：{"folders":[{"name","packages","keywords"}]}），沒有就用內建規則"""
    path = os.path.join(get_exe_dir(), CAT_RULES_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        rules = [(str(x["name"]), list(x.get("packages") or []), list(x.get("keywords") or []))
                 for x in data.get("folders", []) if x.get("name")]
        if rules:
            return rules
    except Exception:
        log_exc()
    return DEFAULT_CAT_RULES


def guess_category(pkg, label, system, rules):
    """依規則猜分類；猜不到回傳空字串"""
    for name, pkgs, _kw in rules:
        if pkg in pkgs:
            return name
    if system:
        return ""
    text = f"{pkg}\n{label}".lower()
    for name, _pkgs, kws in rules:
        for k in kws:
            try:
                if k and re.search(k.lower(), text):
                    return name
            except re.error:
                log_exc(logging.DEBUG)
                if k.lower() in text:
                    return name
    return ""


def find_helper_jar():
    """手機端小程式：EXE 內建 → 程式旁 helper/ → 程式旁"""
    for p in (resource_path(HELPER_JAR), os.path.join(get_exe_dir(), "helper", HELPER_JAR),
              os.path.join(get_exe_dir(), HELPER_JAR)):
        if os.path.isfile(p):
            return p
    return None


def parse_app_icons(text):
    """解析 AppIcons 輸出 → {套件名稱: (版本代碼, PNG Base64)}"""
    icons, started = {}, False
    for line in text.splitlines():
        if line.startswith("FLASHER_ICONS"):
            started = True
            continue
        if line.startswith("FLASHER_END"):
            break
        f = line.rstrip("\r").split("\t")
        if started and len(f) == 3 and f[2]:
            try:
                icons[f[0]] = (int(f[1]), f[2])
            except ValueError:
                log_exc(logging.DEBUG)
    return icons


def parse_app_lister(text):
    """解析 AppLister 輸出；格式不對回傳 None"""
    apps = {}
    started = False
    for line in text.splitlines():
        if line.startswith("FLASHER_APPS"):
            started = True
            continue
        if line.startswith("FLASHER_END"):
            break
        if not started:
            continue
        f = line.rstrip("\r").split("\t")
        if len(f) < 9:
            continue

        def num(x):
            try:
                return int(x)
            except ValueError:
                log_exc(logging.DEBUG)
                return 0

        apps[f[0]] = {
            "pkg": f[0], "label": f[1] or f[0], "version": f[2], "code": num(f[3]),
            "system": f[4] == "1", "enabled": f[5] == "1",
            "installed": num(f[6]), "updated": num(f[7]), "size": num(f[8]),
        }
    return apps if started else None


def parse_dumpsys_packages(text):
    """備用：從 dumpsys package packages 取版本與安裝時間（沒有 App 名稱與大小）"""
    info = {}
    cur = None
    for line in text.splitlines():
        m = re.match(r"^\s{2}Package \[([^\]]+)\]", line)
        if m:
            cur = info.setdefault(m.group(1), {})
            continue
        if cur is None:
            continue
        t = line.strip()
        for key, name in (("versionName=", "version"), ("firstInstallTime=", "installed"),
                          ("lastUpdateTime=", "updated")):
            if t.startswith(key) and name not in cur:
                val = t[len(key):].strip()
                if name == "version":
                    cur[name] = val
                else:
                    try:
                        cur[name] = int(datetime.strptime(val, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
                    except ValueError:
                        log_exc(logging.DEBUG)
    return info


# 小米／HyperOS 預載 App：(套件, 名稱, 說明, rec=建議移除 / opt=可選)。只列移除後系統不會壞、可以用 install-existing 裝回來的
XIAOMI_DEBLOAT = [
    ("com.miui.analytics", "小米分析", "使用資料統計上傳", "rec"),
    ("com.miui.msa.global", "MSA 系統廣告", "系統 App 裡的廣告推播", "rec"),
    ("com.miui.systemAdSolution", "廣告服務", "開機與 App 內的廣告", "rec"),
    ("com.miui.daemon", "MIUI Daemon", "背景收集使用資料", "rec"),
    ("com.miui.bugreport", "問題回饋", "錯誤回報上傳", "rec"),
    ("com.miui.miservice", "服務與意見回饋", "客服與回饋頁面", "rec"),
    ("com.miui.hybrid", "快應用服務框架", "免安裝小程式，常跳通知", "rec"),
    ("com.miui.hybrid.accessory", "快應用附件", "快應用的附加元件", "rec"),
    ("com.miui.yellowpage", "黃頁", "號碼黃頁與廣告", "rec"),
    ("com.facebook.appmanager", "Facebook App Manager", "預載的 Facebook 更新服務", "rec"),
    ("com.facebook.services", "Facebook Services", "預載的 Facebook 背景服務", "rec"),
    ("com.facebook.system", "Facebook App Installer", "預載的 Facebook 安裝器", "rec"),
    ("com.netflix.partner.activation", "Netflix 啟用服務", "預載的 Netflix 合作程式", "rec"),
    ("com.miui.android.fashiongallery", "鎖定畫面畫報", "鎖屏換圖與廣告內容", "opt"),
    ("com.mi.android.globalminusscreen", "負一屏（App Vault）", "主畫面最左邊的資訊頁", "opt"),
    ("com.mi.globalbrowser", "小米瀏覽器", "有用 Chrome 等其他瀏覽器再移除", "opt"),
    ("com.android.browser", "小米瀏覽器（中國版）", "有用其他瀏覽器再移除", "opt"),
    ("com.miui.videoplayer", "小米影片", "內建影片播放器", "opt"),
    ("com.miui.player", "小米音樂", "內建音樂播放器", "opt"),
    ("com.xiaomi.mipicks", "GetApps 應用商店", "用 Google Play 就可以移除", "opt"),
    ("com.xiaomi.glgm", "小米遊戲", "遊戲中心", "opt"),
    ("com.miui.compass", "指南針", "不用可以移除", "opt"),
    ("com.mi.health", "小米運動健康", "沒有小米手環／手錶再移除", "opt"),
]

LS_LINE = re.compile(r"^([dlcbps-])[rwxsStT-]{9}\S*\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(\d{4}-\d\d-\d\d\s+\d\d:\d\d)\s+(.+)$")


def parse_ls_la(text):
    """解析手機 `ls -lA` 的輸出：回傳 (項目清單, 錯誤訊息清單)。項目是 {name, kind(dir/file/link), size, date}"""
    items, errs = [], []
    for line in text.splitlines():
        line = line.rstrip("\r")
        m = LS_LINE.match(line)
        if not m:
            if line.strip() and not line.startswith("total"):
                errs.append(line.strip())
            continue
        t, size, date, name = m.groups()
        if t == "l" and " -> " in name:
            name = name.split(" -> ", 1)[0]
        if name in (".", ".."):
            continue
        kind = {"d": "dir", "l": "link"}.get(t, "file")
        items.append({"name": name, "kind": kind, "size": int(size), "date": date})
    return items, errs


def human_size(n):
    if not n:
        return "—"
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.1f} MB"
    return f"{max(1, n // 1024)} KB"


def fmt_duration(sec):
    sec = max(0, int(round(sec)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_speed(bps):
    if not bps or bps <= 0:
        return "—"
    if bps >= 1024 ** 2:
        return f"{bps / 1024 ** 2:.1f} MB/s"
    return f"{bps / 1024:.0f} KB/s"


class ProgressTracker:
    """記錄傳輸量與時間，算出已用時間、傳輸速度與剩餘時間。執行緒間共用，只讀寫簡單數值"""

    WINDOW = 8.0  # 速度以最近幾秒平均，避免被一開始的停頓拖慢

    def __init__(self, total_bytes=0):
        self.total = int(total_bytes or 0)
        self.done = 0
        self.t0 = time.time()
        self.t_end = None
        self.samples = deque([(self.t0, 0)])
        self.extra = ""  # 額外說明 (例如 fastboot 傳送 / 寫入速度)

    def update(self, done):
        now = time.time()
        self.done = max(0, min(int(done), self.total) if self.total else int(done))
        self.samples.append((now, self.done))
        while len(self.samples) > 2 and now - self.samples[1][0] > self.WINDOW:
            self.samples.popleft()

    def finish(self):
        if self.t_end is None:
            self.t_end = time.time()
            if self.total:
                self.done = self.total

    def abort(self):
        if self.t_end is None:
            self.t_end = time.time()
            self.failed = True

    failed = False

    def elapsed(self):
        return (self.t_end or time.time()) - self.t0

    def speed(self):
        if self.t_end is not None:
            return self.total / max(self.elapsed(), 0.001) if self.total else 0
        (t1, d1), (t2, d2) = self.samples[0], self.samples[-1]
        if t2 - t1 >= 1.0 and d2 > d1:
            return (d2 - d1) / (t2 - t1)
        el = self.elapsed()
        return self.done / el if el >= 1.0 and self.done else 0

    def eta(self):
        sp = self.speed()
        if not self.total or not sp or self.done <= 0:
            return None
        return max(0, (self.total - self.done) / sp)

    def line(self):
        """給畫面顯示的一行文字"""
        parts = []
        if self.failed:
            parts.append(T("⏹ 已中斷，用時 {t}", t=fmt_duration(self.elapsed())))
            if self.total:
                parts.append(f"{human_size(self.done) if self.done else '0 KB'} / {human_size(self.total)}")
        elif self.t_end is not None:
            parts.append(T("⏱ 共用時 {t}", t=fmt_duration(self.elapsed())))
            if self.total:
                parts.append(T("平均 {s}", s=fmt_speed(self.speed())))
                parts.append(human_size(self.total))
        else:
            parts.append(T("⏱ 已用 {t}", t=fmt_duration(self.elapsed())))
            eta = self.eta()
            parts.append(T("剩餘約 {t}", t=fmt_duration(eta)) if eta is not None else T("剩餘 計算中…"))
            sp = self.speed()
            if sp:
                parts.append(T("🚀 {s}", s=fmt_speed(sp)))
            if self.total:
                parts.append(f"{human_size(self.done) if self.done else '0 KB'} / {human_size(self.total)}")
        if self.extra:
            parts.append(self.extra)
        return "  ·  ".join(parts)


def sniff_image(path):
    """讀鏡像檔頭判斷種類：回傳 (分割區或 None, 說明)。
    ANDROID! = boot 類 (kernel 大小 0 的是 init_boot)；VNDRBOOT = vendor_boot；dtbo 有專用魔術碼"""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except Exception:
        log_exc()
        return None, "unreadable"
    if head[:8] == b"ANDROID!":
        kernel_size = int.from_bytes(head[8:12], "little")
        return ("init_boot" if kernel_size == 0 else "boot"), "boot"
    if head[:8] == b"VNDRBOOT":
        return "vendor_boot", "vendor_boot"
    if head[:4] == b"\xd7\xb7\xab\x1e" or head[:4] == b"\x1e\xab\xb7\xd7":
        return "dtbo", "dtbo"
    if head[:4] == b"AVB0":
        return "vbmeta", "vbmeta"
    return None, "unknown"


def zip_image_members(path):
    """非 ROM 的 zip 裡有哪些可刷的 .img (只看第一層)：回傳 {分割區: 壓縮檔內名稱}"""
    found = {}
    try:
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if "/" in name.strip("/") or not name.lower().endswith(".img"):
                    continue
                kind = classify_image(name)
                if kind and kind != "patched" and kind not in found:
                    found[kind] = name
    except Exception:
        log_exc()
    return found


def rom_kind(path):
    """ROM 類型：'payload' (A/B OTA)、'script' (傳統 recovery 刷機腳本)、'bin' (單獨 payload.bin)、None"""
    if path.lower().endswith("payload.bin") or path.lower().endswith(".bin"):
        return "bin"
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        if "payload.bin" in names:
            return "payload"
        if "META-INF/com/google/android/update-binary" in names:
            return "script"
    except Exception:
        log_exc()
    return None


def check_files(imgs, rom, addon, patched, codename="", dev_mode=None):
    """檢查已選的檔案，回傳 (項目清單, 摘要文字, 摘要等級)。
    項目 = (名稱, 狀態 ok/optional/missing/warn, 說明)；等級 ok / missing / warn。
    imgs 是 {分割區: 路徑}；純函式，方便測試"""
    items = []

    def info(path):
        try:
            return f"{os.path.basename(path)} ({human_size(os.path.getsize(path))})"
        except OSError:
            log_exc(logging.DEBUG)
            return os.path.basename(path)

    for part in FLASH_ORDER:
        path = (imgs.get(part) or "").strip()
        if not path:
            items.append((part, "optional", T("選填，沒選就不刷")))
        elif not os.path.isfile(path):
            items.append((part, "missing", T("找不到檔案：{n}", n=os.path.basename(path))))
        else:
            kind, _ = sniff_image(path)
            if kind in ("vendor_boot", "dtbo", "vbmeta") and kind != part:
                items.append((part, "warn", T("{i}　⚠️ 內容看起來是 {k}，不是 {p}", i=info(path), k=kind, p=part)))
            elif part == "boot" and kind == "init_boot":
                items.append((part, "warn", T("{i}　⚠️ 內容看起來是 init_boot，請確認", i=info(path))))
            elif part == "init_boot" and kind == "boot":
                items.append((part, "warn", T("{i}　⚠️ 內容看起來是 boot，請確認", i=info(path))))
            elif kind is None and part != "recovery":
                items.append((part, "warn", T("{i}　⚠️ 檔案格式不像 Android 鏡像", i=info(path))))
            else:
                items.append((part, "ok", info(path)))

    rom = (rom or "").strip()
    if not rom:
        items.append(("ROM", "missing", T("必要：ROM 刷機包 (.zip)，沒有它無法 Sideload")))
    elif not os.path.isfile(rom):
        items.append(("ROM", "missing", T("找不到檔案：{n}", n=os.path.basename(rom))))
    else:
        kind = rom_kind(rom)
        if kind == "bin":
            items.append(("ROM", "warn", T("{i}　⚠️ payload.bin 不能直接 Sideload，請選整個 .zip", i=info(rom))))
        elif kind is None:
            items.append(("ROM", "warn", T("{i}　⚠️ 看起來不是 ROM 刷機包", i=info(rom))))
        else:
            targets = rom_target_devices(rom)
            note = ""
            state = "ok"
            if targets and codename and codename.lower() not in [t.lower() for t in targets]:
                state, note = "warn", T("　⚠️ 適用 {t}，目前是 {c}", t=", ".join(targets), c=codename)
            items.append(("ROM", state, info(rom) + note))

    root_bits = []
    addon = (addon or "").strip()
    patched = (patched or "").strip()
    state = "optional"
    if addon:
        if os.path.isfile(addon):
            root_bits.append(info(addon))
            state = "ok"
        else:
            root_bits.append(T("找不到檔案：{n}", n=os.path.basename(addon)))
            state = "missing"
    if patched:
        if os.path.isfile(patched):
            root_bits.append(info(patched))
            state = "ok" if state != "missing" else state
        else:
            root_bits.append(T("找不到檔案：{n}", n=os.path.basename(patched)))
            state = "missing"
    items.append(("Root", state, "  +  ".join(root_bits) if root_bits else T("選填，不刷 Root 可略過")))

    missing = [n for n, st, _ in items if st == "missing"]
    warns = [n for n, st, _ in items if st == "warn"]
    chosen_imgs = [n for n, st, _ in items[: len(FLASH_ORDER)] if st in ("ok", "warn")]
    if missing:
        names = "、".join(T("ROM 刷機包") if n == "ROM" else (T("Magisk / KSU 或修補檔") if n == "Root" else f"{n}.img") for n in missing)
        return items, T("❌ 還缺少：{n}", n=names), "missing"
    if warns:
        return items, T("⚠️ 檔案都有了，但有 {c} 項需要確認（見上方標示）", c=len(warns)), "warn"
    if not chosen_imgs and dev_mode not in ("recovery", "sideload"):
        return items, T("✅ ROM 已就緒。沒有選前置鏡像：若手機已經在 Recovery 可直接 Sideload，否則請先放 recovery / boot 鏡像"), "ok"
    return items, T("✅ 必要檔案齊全，可以開始刷機"), "ok"


def ms_date(ms):
    if not ms or ms < OLD_INSTALL_MS:
        return "—"
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        log_exc(logging.DEBUG)
        return "—"


# 預設開啟畫面用「佔螢幕的比例」表示，任何解析度／縮放比例的螢幕都照同樣比例開啟。
# 基準：4096×2160 螢幕上的 1330×1648 視窗（約寬 32%、高 76%），日誌區佔視窗高度約 34%（942 中的 317）
DEFAULT_LOG_RATIO = 0.125  # 日誌區預設約佔視窗高度 1/8，新手首頁才放得下不用捲動
LOW_BATTERY = 30  # 電量低於這個 % 時，刷機前先警告


_PATH_RE = re.compile(r"[A-Za-z]:\\[^\n\"<>|*?：，。；、）)\]]+|(?<![\w.:/])/(?:[^\s\"<>|*?：，。；、）)\]]+)")


def find_paths(text):
    """找出文字裡實際存在的檔案或資料夾路徑，回傳 [(起點, 終點)]（字元位置）"""
    out = []
    for m in _PATH_RE.finditer(text or ""):
        cand = m.group(0).rstrip(" .\n")
        # 路徑後面可能接著說明文字，從右邊一段一段截掉，直到找到存在的路徑
        while cand:
            if len(cand) > 3 and os.path.exists(cand):
                out.append((m.start(), m.start() + len(cand)))
                break
            cut = cand.rfind(" ")
            if cut <= 0:
                break
            cand = cand[:cut].rstrip(" .")
    return out


def local_ipv4():
    """這台電腦在區網的 IPv4（用 UDP 連一下外部位址取得，不會真的送出封包）"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        log_exc()
        return None
    finally:
        s.close()


def scan_port_5555(timeout=0.35):
    """掃描同一個 /24 網段開著 5555 埠（adb tcpip）的位址，64 條執行緒約 2 秒"""
    import socket
    from concurrent.futures import ThreadPoolExecutor
    me = local_ipv4()
    if not me or me.startswith("127."):
        return []
    base = me.rsplit(".", 1)[0]

    def probe(i):
        ip = f"{base}.{i}"
        if ip == me:
            return None
        try:
            with socket.create_connection((ip, 5555), timeout=timeout):
                return ip
        except Exception:
            log_exc()
            return None
    with ThreadPoolExecutor(64) as ex:
        return [ip for ip in ex.map(probe, range(1, 255)) if ip]


def is_wifi_serial(serial):
    """無線 ADB 的序號是「IP:埠號」或 mDNS 名稱（adb-xxxx._adb-tls-connect._tcp）"""
    return bool(re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", serial or "")) or "_adb-tls-connect" in (serial or "")


# 常見的 fastboot／adb 英文錯誤 → 中文原因與解法（日誌出現時自動在下一行補充說明）
ERROR_HINTS = [
    (r"not allowed in lock(ed)? state|flashing is not allowed|Device is locked|locked device",
     "Bootloader 還是鎖定狀態，不能刷入。請先到「裝置工具 → Bootloader 解鎖」解鎖（會清除所有資料）。"),
    (r"no such partition|partition (does not exist|not found)|Couldn't parse partition size|unknown partition",
     "手機沒有這個分割區：可能選錯了檔案、這支手機不是 A/B 機型，或 system/vendor 這類動態分割區要在 Fastbootd 模式刷（重新啟動 → Fastbootd）。"),
    (r"partition table doesn't exist|Partition table doesn't exist",
     "分割區表讀不到：請確認是在 Bootloader（Fastboot）模式，換一條傳輸線或 USB 孔再試。"),
    (r"unauthorized",
     "手機還沒允許這台電腦偵錯：請看手機螢幕，勾選「一律允許」後按「允許」；沒跳出來就把 USB 線拔掉重插。"),
    (r"device offline",
     "手機顯示離線：把 USB 線拔掉重插；還是不行就到手機「開發人員選項」撤銷 USB 偵錯授權後重新允許。"),
    (r"no devices/emulators found|device '.*' not found|no devices found|waiting for any device|< waiting for",
     "找不到手機：確認 USB 線有接好、手機在正確的模式，Fastboot／Recovery 偵測不到多半是缺驅動（按狀態列的「❓ 連不上？」）。"),
    (r"more than one device",
     "同時接了多支手機：請用狀態列的「📱 切換手機」選一支，或拔掉其他手機。"),
    (r"Invalid sparse file format|too many links|Size too large|sparse.*error",
     "鏡像檔格式或大小不對：可能下載不完整，或這個檔案不是給 fastboot 刷的（例如要 Sideload 的 zip）。"),
    (r"Remote: '?(Download|Requested download) size is more than max allowed|download size.*too large",
     "檔案超過手機一次可接收的大小：請更新 ADB／Fastboot（狀態列「⬇️ ADB」），新版會自動分段傳送。"),
    (r"signature verification failed|Signature verification failed|E:footer is wrong|verification failed",
     "ROM 簽章驗證失敗：官方 Recovery 只接受官方簽章的更新包，第三方 ROM 要先刷入第三方 Recovery。"),
    (r"adb: sideload connection failed|sideload connection failed",
     "Sideload 連線中斷：確認手機停在 Recovery 的「Apply update from ADB」畫面，再重新開始。"),
    (r"insufficient permissions|no permissions",
     "權限不足：Windows 請重新安裝 USB 驅動；Linux 需要設定 udev 規則。"),
    (r"FAILED \(remote: '?unknown command|unknown command",
     "這支手機的 Bootloader 不支援這個指令：不同品牌指令不同（例如小米解鎖要用官方工具）。"),
    (r"Write to device failed|Read from device failed|ERROR: usb_write failed|Bulk transfer",
     "USB 傳輸失敗：換一條傳輸線、改插電腦背面的 USB 2.0 孔，避開 USB Hub 後再試。"),
    (r"set_active.*(not supported|unknown)|Slot.*not supported",
     "這支手機不是 A/B 機型，沒有 A／B 槽位可以切換。"),
]


def explain_error(line):
    """回傳 (規則編號, 中文說明)，找不到對應就回傳 None"""
    for i, (pat, hint) in enumerate(ERROR_HINTS):
        if re.search(pat, line, re.I):
            return i, hint
    return None


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_battery(text):
    """從 sysfs 的 capacity、dumpsys battery 的「level: 85」或 fastboot 的 battery-level 取出電量 %"""
    m = re.search(r"level:\s*(\d+)", text or "") or re.match(r"\s*(\d{1,3})\s*(?:$|\n)", text or "")
    if not m:
        return None
    v = int(m.group(1))
    return v if 0 <= v <= 100 else None


def parse_adb_devices(text):
    """回傳 [(serial, state)]"""
    out = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and not line.startswith("*"):
            out.append((parts[0], parts[1]))
    return out


def parse_fastboot_devices(text):
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ("fastboot", "fastbootd"):
            out.append((parts[0], "fastboot"))
    return out


_DnDBase = (TkinterDnD.DnDWrapper,) if HAS_DND else ()


# App 清單依分類上色（深色／淺色背景各一組，確保都看得清楚）
CAT_COLORS_DARK = ["#60A5FA", "#34D399", "#FBBF24", "#F472B6", "#A78BFA", "#FB923C", "#2DD4BF", "#F87171"]
CAT_COLORS_LIGHT = ["#1D4ED8", "#047857", "#B45309", "#BE185D", "#6D28D9", "#C2410C", "#0F766E", "#B91C1C"]


def cat_color_tag(name):
    """分類名稱對應固定的顏色編號（用雜湊，同一個名稱每次都同一種顏色）"""
    return f"cat{zlib.crc32(name.encode('utf-8')) % len(CAT_COLORS_DARK)}"


class Tooltip:
    """滑鼠停在元件上約 0.5 秒後，在旁邊顯示一小塊說明文字"""

    def __init__(self, widget, text, font=None):
        self.widget, self.text, self.tip, self._job = widget, text, None, None
        self.font = font  # None＝系統預設字型
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _e=None):
        self._hide()
        self._job = self.widget.after(500, self._show)

    def _show(self):
        if self.tip is not None or not self.text:
            return
        try:
            x = self.widget.winfo_rootx()
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            self.tip = tk.Toplevel(self.widget)
            self.tip.wm_overrideredirect(True)
            self.tip.wm_geometry(f"+{x}+{y}")
            font = self.font
            if font is None:  # 沒指定就用主視窗的提示字型（比系統預設大，跟著視窗縮放）
                getter = getattr(self.widget.winfo_toplevel(), "tooltip_font", None)
                font = getter() if callable(getter) else None
            kw = {"font": font} if font else {}
            wrap = 0 if self.font else (int(font[1] * 34) if font else 320)
            tk.Label(self.tip, text=self.text, justify="left", background="#111827", foreground="#F9FAFB",
                     relief="solid", borderwidth=1, padx=12 if font else 8, pady=7 if font else 4,
                     wraplength=wrap, **kw).pack()
            # 靠近螢幕右邊或下緣時往內移，避免提示被切掉
            self.tip.update_idletasks()
            tw, th = self.tip.winfo_width(), self.tip.winfo_height()
            sw, sh = self.tip.winfo_screenwidth(), self.tip.winfo_screenheight()
            top = self.widget.winfo_toplevel()
            right = top.winfo_rootx() + top.winfo_width()
            if x + tw > right - 8:  # 盡量留在主視窗範圍內
                x = max(top.winfo_rootx() + 8, right - tw - 8)
            if x + tw > sw - 8:
                x = max(8, sw - tw - 8)
            if y + th > sh - 8:
                y = max(8, self.widget.winfo_rooty() - th - 6)
            self.tip.wm_geometry(f"+{x}+{y}")
        except Exception:
            log_exc()
            self.tip = None

    def _hide(self, _e=None):
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except Exception:
                log_exc()
            self._job = None
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                log_exc()
            self.tip = None


class FlasherApp(ctk.CTk, *_DnDBase):

    def __init__(self, settings=None):
        super().__init__()
        self.settings = settings if settings is not None else load_settings()

        self.title(f"{APP_TITLE}  v{APP_VERSION}")
        self.set_window_icon()
        self.fit_to_screen()
        self._install_context_menus()
        self._res_job = None
        self.bind("<Configure>", self._on_root_configure, add="+")
        self.bind("<F5>", lambda e: self.refresh_device_info(), add="+")
        self.bind("<Control-k>", lambda e: (self.show_palette(), "break")[1], add="+")
        self.bind("<Control-K>", lambda e: (self.show_palette(), "break")[1], add="+")
        self.bind("<Control-l>", lambda e: self.toggle_log_filter(), add="+")
        self.bind("<Control-Tab>", lambda e: self.cycle_tab(1), add="+")
        self.bind("<Control-Shift-Tab>", lambda e: self.cycle_tab(-1), add="+")
        self.bind("<Control-ISO_Left_Tab>", lambda e: self.cycle_tab(-1), add="+")
        self.font_size = self.settings.get("font_size") if self.settings.get("font_size") in FONT_SCALES else "m"

        self.dnd_ok = False
        if HAS_DND:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self.dnd_ok = True
            except Exception:
                log_exc()
                self.dnd_ok = False

        self.platform_tools_dir = ctk.StringVar(value=get_default_tools_dir())
        self.img_paths = {part: ctk.StringVar() for part in FLASH_ORDER}
        self.rom_path = ctk.StringVar()
        self.addon_path = ctk.StringVar()
        self.patched_boot_path = ctk.StringVar()
        self.root_partition = ctk.StringVar(value="boot")
        self.backup_vars = {p: ctk.BooleanVar(value=p in ("boot", "init_boot", "vbmeta")) for p in BACKUP_PARTS}
        self.show_system_apps = ctk.BooleanVar(value=False)
        self.app_filter = ctk.StringVar()

        # 裝置狀態
        self.dev_mode = None  # adb / recovery / sideload / fastboot / unauthorized / offline / None
        self.dev_serial = None
        self.preferred_serial = None  # 接多支手機時使用者選的那一支
        self.device_choices = []  # 目前偵測到的所有裝置 [(serial, mode)]
        self.battery = {}  # serial → 電量 %
        self._apps_serial = None  # App 清單是哪一支手機的（切到 App 管理分頁時自動載入）
        self.device_info = {}
        self._busy = 0
        self._busy_lock = threading.Lock()
        self._closing = False
        self.cat_filter = ctk.StringVar(value=T("全部分類"))
        self._apps = {}  # 套件名稱 → App 資訊
        self._app_sort = ("label", False)
        self._label_cache = self._load_label_cache()
        self.record_proc = None
        self.logcat_win = None

        # 命令列狀態
        self.console_proc = None
        self.console_cwd = get_exe_dir()
        self.running_procs = set()
        self.history_file = os.path.join(get_exe_dir(), ".flasher_history")
        self.history = self._load_history()
        self.hist_idx = len(self.history)

        self.restore_settings()
        self.setup_ui()
        self.auto_detect_files()
        self.update_rom_hint()
        for var in (self.rom_path,):
            var.trace_add("write", lambda *_: self.after(300, self.update_rom_hint))
        self._easy_patched = False
        self._root_part_manual = False
        self._root_part_rom = (None, None)  # (ROM 路徑, 從 ROM 判斷出的分割區)
        self.rom_path.trace_add("write", lambda *_: self.after(400, self.detect_rom_root_partition))
        self.rom_path.trace_add("write", lambda *_: self.after(450, self._update_easy_steps))
        self.after(800, self.detect_rom_root_partition)
        self.patched_boot_path.trace_add("write", lambda *_: self._on_patched_set())

        if self.dnd_ok:
            self.register_drop_targets(self)

        self.protocol("WM_DELETE_WINDOW", self.on_closing)
        self.after(500, self.check_tools_on_startup)
        self.after(3000, lambda: self.check_for_update(silent=True))
        self.after(800, self.start_device_monitor)
        self._locked_btns = []
        self.after(1000, self.sync_busy_ui)
        self._geo_ok, self._geo_job = False, None  # 啟動完成後（2.5 秒）才開始隨時記住視窗大小與位置
        self.after(2500, lambda: setattr(self, "_geo_ok", True))
        self.after(200, self.restore_ui_state)
        self.after(1500, self.wifi_auto_reconnect)
        self.after(10000, self.wifi_keepalive)
        try:  # Windows 切換深淺色時跟著更新清單顏色（主題設成「跟隨 Windows」時才會發生）
            ctk.AppearanceModeTracker.add(self.on_appearance_change, self)
        except Exception:
            log_exc()
        self.cleanup_old_exe()

    # ------------------------------------------------------------------ 設定
    def resolution_text(self):
        """目前視窗與螢幕的實際像素解析度，以及 Windows 縮放比例"""
        try:
            scale = ctk.ScalingTracker.get_window_scaling(self) or 1.0
        except Exception:
            log_exc()
            scale = 1.0
        # 主數字用跟解析度選單相同的單位（未縮放）；有 Windows 縮放時括號附上實際像素
        ww, wh = self.winfo_width(), self.winfo_height()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        if abs(scale - 1.0) <= 0.01:
            return T("視窗 {w}×{h}", w=ww, h=wh) + T(" · 螢幕 {w}×{h}", w=sw, h=sh)
        text = T("視窗 {w}×{h}", w=round(ww / scale), h=round(wh / scale)) + T("（實際 {w}×{h}）", w=ww, h=wh)
        text += T(" · 螢幕 {w}×{h}", w=round(sw / scale), h=round(sh / scale)) + T("（實際 {w}×{h}）", w=sw, h=sh)
        text += T(" · 縮放 {p}%", p=round(scale * 100))
        return text

    def update_resolution_label(self):
        self._res_job = None
        lbl = getattr(self, "res_label", None)
        if lbl is None:
            return
        try:
            full = self.resolution_text()
            if self.is_narrow():  # 窄視窗只顯示視窗大小，完整資訊（螢幕、縮放）放在滑鼠提示
                short = full.split(" · ")[0]
                lbl.configure(text=short)
            else:
                lbl.configure(text=full)
            if getattr(self, "_res_tip", None) is None:
                self._res_tip = Tooltip(lbl, "", font=self.menu_font())  # 跟解析度選單一樣的大字
            self._res_tip.text = full.replace(" · ", "\n")
        except Exception:
            log_exc()

    NARROW_W = 900  # 視窗寬度（未縮放單位）小於這個值時，改用精簡版文字

    def is_narrow(self):
        try:
            sc = ctk.ScalingTracker.get_window_scaling(self) or 1.0
        except Exception:
            log_exc()
            sc = 1.0
        return self.winfo_width() / sc < self.NARROW_W

    def apply_narrow(self):
        """依視窗寬度切換精簡版：日誌按鈕只留圖示、標題縮短、指令列提示縮短"""
        self._narrow_job = None
        narrow = self.is_narrow()
        if narrow == getattr(self, "_narrow", None):
            return
        self._narrow = narrow
        try:
            self.log_title.configure(text=T("執行日誌") if narrow else T("執行日誌 (Console Output):"))
            for b, full, width, tip in self.log_head_btns:
                if narrow:
                    icon = self._full_btn_text(b, full).split(" ")[0]
                    b.configure(text=icon, width=34)
                    tip.text = self._full_btn_text(b, full).split(" ", 1)[-1]
                else:
                    b.configure(text=self._full_btn_text(b, full), width=width)
                    tip.text = ""
            self.cmd_entry.configure(placeholder_text=self._cmd_placeholder())
            # 窄視窗時右上角省掉「字體」兩個字，避免版本號＋按鈕列擠到標題
            if narrow:
                self.font_title.pack_forget()
            else:
                self.font_title.pack(side="left", padx=(6, 2), before=self.font_seg)
        except Exception:
            log_exc()

    def renarrow(self):
        """按鈕文字被其他功能改掉後，重新套用精簡版"""
        self._narrow = None
        self.apply_narrow()
        self.update_resolution_label()

    def _full_btn_text(self, b, full):
        # 「最大化」「只看錯誤」按鈕文字會隨狀態改變，還原時用目前狀態的文字
        if b is getattr(self, "btn_log_max", None):
            return T("🗗 還原") if getattr(self, "log_maximized", False) else T("⛶ 最大化")
        if b is getattr(self, "btn_log_filter", None):
            return T("🔍 顯示全部") if getattr(self, "log_errors_only", False) else T("🔍 只看錯誤")
        return full

    def _on_root_configure(self, event):
        if event.widget is not self:
            return
        if getattr(self, "_narrow_job", None) is None:
            self._narrow_job = self.after(200, self.apply_narrow)
        if getattr(self, "_geo_ok", False) and self._geo_job is None:
            # 拖曳調整大小或移動視窗時，停手 0.8 秒後就存起來，即使程式被強制結束也不會丟失
            self._geo_job = self.after(800, self._save_geometry_now)
        if getattr(self, "_res_job", None) is not None:
            return
        self._res_job = self.after(150, self.update_resolution_label)

    def _save_geometry_now(self):
        self._geo_job = None
        try:
            if not self.is_maximized() and self.state() == "normal":
                self.save_settings()
        except Exception:
            log_exc()

    def screen_area(self):
        """可用螢幕大小（已扣除 Windows 縮放比例，單位與 geometry() 相同）"""
        try:
            scale = ctk.ScalingTracker.get_window_scaling(self) or 1.0
        except Exception:
            log_exc()
            scale = 1.0
        sw = int(self.winfo_screenwidth() / scale)
        sh = int(self.winfo_screenheight() / scale)
        return sw, sh, scale

    def _install_context_menus(self):
        """所有輸入框（命令列、路徑欄…）與日誌都可以按右鍵：剪下／複製／貼上／全選"""
        btns = ("<Button-3>", "<Button-2>") if sys.platform == "darwin" else ("<Button-3>",)
        for b in btns:
            self.bind_class("Entry", b, self._entry_context_menu, add="+")
            self.bind_class("Text", b, self._text_context_menu, add="+")

    def _popup(self, event, items):
        menu = tk.Menu(self, tearoff=0, font=self.menu_font(), activeborderwidth=6)
        for item in items:
            if item is None:
                menu.add_separator()
            else:
                label, cmd, ok = item
                menu.add_command(label=label, command=cmd, state="normal" if ok else "disabled")
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _clipboard_text(self):
        try:
            return self.clipboard_get()
        except Exception:
            return ""

    def _entry_context_menu(self, event):
        w = event.widget
        try:
            w.focus_set()
            sel = bool(w.selection_present())
            editable = str(w.cget("state")) == "normal"
        except Exception:
            return

        def select_all():
            w.select_range(0, "end")
            w.icursor("end")

        def clear():
            w.delete(0, "end")
        self._popup(event, [
            (T("✂ 剪下"), lambda: w.event_generate("<<Cut>>"), sel and editable),
            (T("📋 複製"), lambda: w.event_generate("<<Copy>>"), sel),
            (T("📥 貼上"), lambda: w.event_generate("<<Paste>>"), editable and bool(self._clipboard_text())),
            None,
            (T("全選"), select_all, True),
            (T("清除"), clear, editable),
        ])
        return "break"

    def _text_context_menu(self, event):
        w = event.widget
        try:
            sel = bool(w.tag_ranges("sel"))
        except Exception:
            return

        def copy_all():
            self.clipboard_clear()
            self.clipboard_append(w.get("1.0", "end-1c"))

        def select_all():
            w.tag_add("sel", "1.0", "end-1c")

        def to_cmd():
            try:
                txt = w.get("sel.first", "sel.last").strip().splitlines()[0]
                self.cmd_entry.delete(0, "end")
                self.cmd_entry.insert(0, txt)
                self.cmd_entry.focus_set()
            except Exception:
                log_exc(logging.DEBUG)
        items = [
            (T("📋 複製"), lambda: w.event_generate("<<Copy>>"), sel),
            (T("全選"), select_all, True),
            (T("複製全部"), copy_all, True),
        ]
        if hasattr(self, "cmd_entry"):
            items.append((T("放到命令列"), to_cmd, sel))
        self._popup(event, items)
        return "break"

    def fit_to_screen(self):
        """依螢幕解析度與縮放比例決定視窗大小，保證不超出螢幕"""
        sw, sh, scale = self.screen_area()
        avail_w = max(480, sw - 24)
        avail_h = max(400, sh - 90)  # 預留工作列與標題列
        self.compact = avail_h < 800  # 筆電小螢幕：縮小日誌區與分頁預設高度
        w, h = self.default_size()  # 預設視窗大小（寬 x 高，螢幕放不下會自動縮小）
        if self.settings.get("layout_v", 0) < 2:  # v1.3.46 新的預設大小：舊版存的視窗大小與日誌高度只重設一次
            for k in ("geometry", "geo_screen", "pos", "log_height", "maximized"):
                self.settings.pop(k, None)
            self.settings["layout_v"] = 2
        m = re.match(r"^(\d+)x(\d+)$", str(self.settings.get("geometry") or ""))
        self._screen_changed = False
        if m:  # 上次關閉時的大小：照原樣還原，只要不超過整個螢幕就好（不再套用預設值那種保守的上限）
            w, h = int(m.group(1)), int(m.group(2))
            avail_w, avail_h = max(480, sw), max(400, sh - 30)
            om = re.match(r"^(\d+)x(\d+)$", str(self.settings.get("geo_screen") or ""))
            if om and (int(om.group(1)), int(om.group(2))) != (sw, sh):
                # 換了不同大小的螢幕：視窗與日誌區照比例縮放，位置改回置中
                osw, osh = int(om.group(1)), int(om.group(2))
                self._log_scale = sh / osh
                w, h = round(w * sw / osw), round(h * sh / osh)
                self._screen_changed = True
        w = min(max(w, 760), avail_w)
        h = min(max(h, 560), avail_h)
        self.compact = self.compact or h < 860  # 視窗不高時也縮小日誌區與分頁預設高度
        x = max(0, int((sw - w) / 2 * scale))
        y = max(0, int((sh - 40 - h) / 2 * scale))
        pm = re.match(r"^(-?\d+),(-?\d+)$", str(self.settings.get("pos") or ""))
        if pm and not self._screen_changed:  # 上次關閉時的位置；若已經跑到螢幕外（例如換過螢幕）就維持置中
            px, py = int(pm.group(1)), int(pm.group(2))
            if 0 <= px <= self.winfo_screenwidth() - 200 and 0 <= py <= self.winfo_screenheight() - 120:
                x, y = px, py
                # 視窗底部超出螢幕就往上挪，大小不變
                y = max(0, min(y, int(self.winfo_screenheight() - (h + 30) * scale)))
        self.minsize(min(760, avail_w), min(560, avail_h))
        self._init_h = h
        self.geometry(f"{w}x{h}+{x}+{y}")
        if self.settings.get("maximized"):
            self.after(100, self.maximize)

    RES_PRESETS = [(850, 1040), (920, 1100), (1280, 900), (1280, 800), (1100, 760), (960, 640)]

    def set_window_size(self, w, h):
        """一鍵調整視窗大小：超出螢幕就縮小，並置中"""
        sw, sh, scale = self.screen_area()
        w = min(max(w, 760), max(480, sw - 24))
        h = min(max(h, 560), max(400, sh - 90))
        try:
            if self.is_maximized():
                self.state("normal") if IS_WIN else self.attributes("-zoomed", False)
        except Exception:
            log_exc()
        x = max(0, int((sw - w) / 2 * scale))
        y = max(0, int((sh - 40 - h) / 2 * scale))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.after(200, self.update_resolution_label)

    def restore_default_layout(self, w, h):
        """還原預設：視窗大小與日誌高度一起回到預設的開啟畫面"""
        self.set_window_size(w, h)
        self.after(300, lambda: self.set_log_height(self.default_log_height(h)))

    def default_size(self):
        """依目前螢幕大小算出預設視窗（geometry() 單位），太小的螢幕至少 760×560，也不超出螢幕"""
        sw, sh, _scale = self.screen_area()
        w = min(850, max(480, sw - 24))  # 寬 850：新手首頁三欄剛好，命令列也完整
        h = min(max(560, 1040), max(400, sh - 60))  # 高：最多 1040，螢幕不夠就貼齊可用高度
        return w, h

    @staticmethod
    def default_log_height(win_h):
        return max(LOG_MIN_H, round(win_h * DEFAULT_LOG_RATIO))

    def best_window_size(self):
        sw, sh, _ = self.screen_area()
        return min(1000, sw - 24), sh - 90

    def _build_rest_tabs(self):
        if getattr(self, "_rest_built", True):
            return
        self._rest_built = True
        try:  # 主視窗已經畫出來：先關啟動畫面，讓使用者馬上看到新手首頁
            self.update_idletasks()
            for cb in getattr(self, "_shown_cbs", []):
                try:
                    cb()
                except Exception:
                    log_exc()
            self._shown_cbs = []
        except Exception:
            log_exc()
        try:
            self.build_flash_tab(self.tab_flash)
            if self.dnd_ok:
                self.register_drop_targets(self.tab_flash)
            try:
                self.update_rom_hint()
            except Exception:
                log_exc()
            # 「裝置工具」「App 管理」等第一次點到（或其他功能用到）才建立，開啟後馬上就能操作
            self._lazy_ready = True
            try:
                cur = self.tabs.get()
                key = {T("🧰 裝置工具"): "tools", T("📦 App 管理"): "apps", T("📁 檔案"): "files"}.get(cur)
                if key:
                    self._build_lazy_tab(key)
            except Exception:
                log_exc()
        finally:
            for cb in getattr(self, "_ready_cbs", []):
                try:
                    cb()
                except Exception:
                    log_exc()
            self._ready_cbs = []

    def __getattr__(self, name):
        # 還沒建立的分頁屬性被用到時，先建立那一頁（只處理 LAZY_TAB_ATTRS 列出的名稱，其他照 Tk 原本的行為）
        d = self.__dict__
        if d.get("_lazy_ready") and not name.startswith("__"):
            for key, names in LAZY_TAB_ATTRS.items():
                if name in names and not d.get("_built_" + key):
                    self._build_lazy_tab(key)
                    if name in d:
                        return d[name]
        return super().__getattr__(name)

    def _build_lazy_tab(self, key):
        if self.__dict__.get("_built_" + key):
            return
        self.__dict__["_built_" + key] = True
        tab = {"tools": self.tab_tools, "apps": self.tab_apps, "files": self.tab_files}[key]
        try:
            if key == "tools":
                self.build_tools_tab(tab)
                self.update_slot_title()
            elif key == "files":
                self.build_files_tab(tab)
            else:
                self.build_apps_tab(tab)
            if self.dnd_ok:
                self.register_drop_targets(tab)
            if self._busy:
                self.sync_busy_ui()
        except Exception:
            log_exc()

    def on_tab_change(self):
        """切換分頁：記住目前分頁；切到 App 管理時，這支手機還沒載入過清單就自動載入"""
        try:
            cur = self.tabs.get()
            if cur == T("🧰 裝置工具"):
                self._build_lazy_tab("tools")
            elif cur == T("📦 App 管理"):
                self._build_lazy_tab("apps")
            elif cur == T("📁 檔案"):
                if self.__dict__.get("_built_files"):
                    self.fm_refresh()
                self._build_lazy_tab("files")
        except Exception:
            log_exc()
        try:
            names = list(self.tabs._tab_dict.keys())
            self.settings["last_tab2"] = names.index(self.tabs.get())
            self.save_settings()
        except Exception:
            log_exc()
        self.maybe_load_apps()

    def maybe_load_apps(self):
        try:
            on_apps = self.tabs.get() == T("📦 App 管理")
        except Exception:
            log_exc()
            return
        if on_apps and self.dev_mode == "adb" and self.dev_serial and self._apps_serial != self.dev_serial \
                and not self.is_busy():
            self._apps_serial = self.dev_serial
            self.refresh_packages()

    def restore_ui_state(self):
        """還原上次的分頁、「只看錯誤」與日誌最大化狀態"""
        try:
            names = list(self.tabs._tab_dict.keys())
            i = self.settings.get("last_tab2", 0)
            if isinstance(i, int) and 0 <= i < len(names):
                self.tabs.set(names[i])
        except Exception:
            log_exc()
        if self.settings.get("log_errors_only") and not self.log_errors_only:
            self.toggle_log_filter()
        if self.settings.get("log_maximized") and not self.log_maximized:
            self.toggle_log_maximize()

    def last_dir(self, key):
        """檔案對話框起始資料夾：上次在這類對話框選檔的位置，沒有就用程式資料夾"""
        d = (self.settings.get("last_dirs") or {}).get(key)
        return d if d and os.path.isdir(d) else get_exe_dir()

    def remember_dir(self, key, path):
        if not path:
            return
        d = path if os.path.isdir(path) else os.path.dirname(path)
        if os.path.isdir(d):
            self.settings.setdefault("last_dirs", {})[key] = d
            self.save_settings()

    def palette_actions(self):
        """指令面板的功能清單：(名稱, 搜尋用關鍵字, 動作)"""
        tab = lambda name: (lambda: (self.tabs.set(name), self.on_tab_change()))
        return [
            (T("🚀 一鍵完整刷機流程"), "oneclick 一鍵 刷機 rom", self.one_click_flow),
            (T("⚡ 刷入前置鏡像"), "flash img boot 鏡像", self.flash_images),
            (T("📦 Sideload 刷入 ROM"), "sideload rom zip", self.sideload_rom),
            (T("📂 掃描資料夾"), "scan folder 資料夾", self.scan_folder),
            (T("🔁 重新啟動到系統"), "reboot system 重開 開機", lambda: self.reboot_to("system")),
            (T("🔁 重新啟動到 Bootloader"), "reboot bootloader fastboot", lambda: self.reboot_to("bootloader")),
            (T("🔁 重新啟動到 Recovery"), "reboot recovery", lambda: self.reboot_to("recovery")),
            (T("🔁 重新啟動到 Fastbootd"), "reboot fastbootd", lambda: self.reboot_to("fastboot")),
            (T("🅰 切換到 A 槽"), "slot a 槽位", lambda: self.set_slot("a")),
            (T("🅱 切換到 B 槽"), "slot b 槽位", lambda: self.set_slot("b")),
            (T("🔀 切換到另一槽"), "slot other 槽位", lambda: self.set_slot("other")),
            (T("💾 備份勾選的分割區"), "backup 備份", self.backup_partitions),
            (T("♻ 從備份還原"), "restore 還原", self.restore_backup),
            (T("📸 截圖"), "screenshot 截圖 畫面", self.take_screenshot),
            (T("🎥 開始／停止錄影"), "record 錄影", self.toggle_record),
            (T("📜 Logcat 系統日誌"), "logcat log 日誌", self.open_logcat),
            (T("📶 無線 ADB"), "wifi ip 無線 連線", self.goto_wifi),
            (T("📷 QR code 配對"), "qr pair 配對", self.wifi_qr_pair),
            (T("🔍 搜尋區網內的手機"), "scan wifi 搜尋", self.wifi_scan),
            (T("📱 安裝手機版 App"), "apk mobile 手機版", self.install_mobile_app),
            (T("⬇️ 下載 Magisk zip"), "magisk root zip 下載", self.download_root_tool),
            (T("⬇️ 下載 Root App 安裝到手機"), "magisk kernelsu apatch apk root", self.download_root_apk),
            (T("⬇️ 更新 ADB / Fastboot"), "adb platform tools 更新", self.download_latest_platform_tools),
            (T("🔌 檢查 USB 驅動"), "driver usb 驅動", self.check_usb_driver),
            (T("❓ 連不上？檢查步驟"), "help connect 連不上", self.show_connect_help),
            (T("🗒 刷機紀錄"), "history 紀錄", self.show_history),
            (T("🧾 匯出診斷報告"), "diag 診斷 報告", self.export_diagnostics),
            (T("🧾 問題回報（自動存檔＋複製摘要）"), "report 回報 問題", self.quick_report),
            (T("🧹 小米／HyperOS 精簡"), "debloat xiaomi 精簡 廣告", self.show_debloat),
            (T("📂 開啟錯誤日誌"), "error log 錯誤 日誌", self.open_error_log),
            (T("📤 匯出設定"), "export settings 設定", self.export_settings),
            (T("📥 匯入設定"), "import settings 設定", self.import_settings),
            (T("📦 App 管理：重新載入清單"), "apps 清單 app", self.refresh_packages),
            (T("📐 調整視窗解析度"), "resolution 解析度 視窗", self.show_resolution_menu),
            (T("🎨 切換主題"), "theme 主題 深色 淺色", self.toggle_theme),
            (T("🔄 檢查更新"), "update 更新 版本", lambda: self.check_for_update(silent=False)),
            (T("🧹 清空日誌"), "clear log 清空", self.clear_log),
            (T("💾 匯出日誌"), "export log 日誌", self.export_log),
            (T("⚡ 切到「刷機」分頁"), "tab flash 刷機", tab(T("⚡ 刷機"))),
            (T("🧰 切到「裝置工具」分頁"), "tab tools 工具", tab(T("🧰 裝置工具"))),
            (T("📦 切到「App 管理」分頁"), "tab apps app", tab(T("📦 App 管理"))),
        ]

    def show_palette(self):
        """Ctrl+K 指令面板：輸入關鍵字找功能，↑↓ 選擇、Enter 執行、Esc 關閉"""
        if getattr(self, "_palette", None) is not None:
            try:
                self._palette.destroy()
            except Exception:
                log_exc()
        actions = self.palette_actions()
        win = self._palette = ctk.CTkToplevel(self)
        win.title(T("指令面板"))
        win.transient(self)
        win.geometry(f"520x440+{self.winfo_rootx() + 80}+{self.winfo_rooty() + 90}")
        entry = ctk.CTkEntry(win, placeholder_text=T("輸入要做的事，例如 截圖、B 槽、recovery…"), height=36,
                             font=ctk.CTkFont(size=15))
        entry.pack(fill="x", padx=12, pady=(12, 6))
        lb = tk.Listbox(win, font=self.menu_font(), activestyle="none", borderwidth=0, highlightthickness=0,
                        selectbackground="#2563EB", selectforeground="white")
        dark = ctk.get_appearance_mode() == "Dark"
        lb.configure(bg="#1F2937" if dark else "#F8FAFC", fg="#E5E7EB" if dark else "#111827")
        lb.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        shown = []

        def refresh(*_):
            q = entry.get().strip().lower()
            shown.clear()
            lb.delete(0, "end")
            for name, keys, fn in actions:
                hay = (name + " " + keys).lower()
                if all(w in hay for w in q.split()):
                    shown.append((name, fn))
                    lb.insert("end", "  " + name)
            if shown:
                lb.selection_set(0)

        def run(*_):
            sel = lb.curselection()
            if not sel or not shown:
                return "break"
            fn = shown[sel[0]][1]
            win.destroy()
            self._palette = None
            self.after(50, fn)
            return "break"

        def move(step):
            sel = lb.curselection()
            i = (sel[0] if sel else -1) + step
            if shown:
                i = max(0, min(len(shown) - 1, i))
                lb.selection_clear(0, "end")
                lb.selection_set(i)
                lb.see(i)
            return "break"

        entry.bind("<KeyRelease>", lambda e: None if e.keysym in ("Up", "Down", "Return", "Escape") else refresh())
        entry.bind("<Return>", run)
        entry.bind("<Down>", lambda e: move(1))
        entry.bind("<Up>", lambda e: move(-1))
        win.bind("<Escape>", lambda e: win.destroy())
        lb.bind("<Double-Button-1>", run)
        lb.bind("<Return>", run)
        refresh()
        win.after(120, lambda: (win.lift(), entry.focus_set()))

    def cycle_tab(self, step):
        """Ctrl+Tab / Ctrl+Shift+Tab 切換分頁"""
        try:
            names = list(self.tabs._tab_dict.keys())
            i = names.index(self.tabs.get())
            self.tabs.set(names[(i + step) % len(names)])
            self.on_tab_change()
        except Exception:
            log_exc()
        return "break"

    def tooltip_font(self):
        """滑鼠停在按鈕上顯示的說明文字：比系統預設大，跟著視窗縮放"""
        return ("Microsoft JhengHei UI", max(13, int(15 * self._scale())))

    def menu_font(self):
        """彈出選單（tk.Menu）用的字型：預設的 Tk 選單字很小，這裡放大並跟著視窗縮放"""
        return ("Microsoft JhengHei UI", max(16, int(18 * self._scale())))

    def show_resolution_menu(self, event=None):
        sw, sh, _ = self.screen_area()
        menu = tk.Menu(self, tearoff=0, font=self.menu_font(), activeborderwidth=6)  # 字放大、選取框加厚讓列高變大
        bw, bh = self.best_window_size()
        try:
            cur = (self.winfo_width(), self.winfo_height())
        except Exception:
            log_exc()
            cur = (0, 0)

        def mark(w, h):  # 目前視窗大小與該項相同就打勾
            return "✔ " if abs(cur[0] - w) <= 6 and abs(cur[1] - h) <= 6 else "    "
        menu.add_command(label="  " + mark(bw, bh) + T("✨ 自動最佳（{w}×{h}）", w=bw, h=bh) + "  ",
                         command=lambda: self.set_window_size(bw, bh))
        menu.add_separator()
        for w, h in self.RES_PRESETS:
            fits = w <= sw - 24 and h <= sh - 90
            menu.add_command(
                label="  " + mark(w, h) + f"{w}×{h}" + ("" if fits else T("（螢幕放不下，會自動縮小）")) + "  ",
                command=lambda w=w, h=h: self.set_window_size(w, h),
            )
        menu.add_separator()
        menu.add_command(label="  " + ("✔ " if self.is_maximized() else "    ") + T("⛶ 最大化視窗") + "  ", command=self.maximize)
        dw, dh = self.default_size()
        menu.add_command(label="  " + mark(dw, dh) + T("↩ 還原預設（依螢幕比例 {w}×{h}）", w=dw, h=dh) + "  ",
                         command=lambda: self.restore_default_layout(dw, dh))
        try:
            if event is not None:
                menu.tk_popup(event.x_root, event.y_root)
            else:
                menu.tk_popup(self.btn_res.winfo_rootx(), self.btn_res.winfo_rooty() + self.btn_res.winfo_height())
        finally:
            menu.grab_release()

    def maximize(self):
        try:
            if IS_WIN:
                self.state("zoomed")
            else:
                self.attributes("-zoomed", True)
        except Exception:
            log_exc()

    def is_maximized(self):
        try:
            if IS_WIN:
                return self.state() == "zoomed"
            return bool(self.attributes("-zoomed"))
        except Exception:
            log_exc()
            return False

    def restore_settings(self):
        s = self.settings
        pt = s.get("platform_tools_dir")
        if pt and os.path.isdir(pt):
            self.platform_tools_dir.set(pt)
        paths = s.get("paths", {})
        for part, var in self.img_paths.items():
            p = paths.get(part)
            if p and os.path.isfile(p):
                var.set(p)
        for key, var in (("rom", self.rom_path), ("addon", self.addon_path), ("patched", self.patched_boot_path)):
            p = paths.get(key)
            if p and os.path.isfile(p):
                var.set(p)
        if s.get("root_partition") in ROOT_PARTITIONS:
            self.root_partition.set(s["root_partition"])
        for p, v in s.get("backup_parts", {}).items():
            if p in self.backup_vars:
                self.backup_vars[p].set(bool(v))

    def save_settings(self):
        if getattr(self, "_skip_save", False):
            return
        paths = {part: var.get().strip() for part, var in self.img_paths.items()}
        paths.update(
            rom=self.rom_path.get().strip(),
            addon=self.addon_path.get().strip(),
            patched=self.patched_boot_path.get().strip(),
        )
        self.settings.update(
            platform_tools_dir=self.platform_tools_dir.get().strip(),
            paths=paths,
            root_partition=self.root_partition.get(),
            backup_parts={p: v.get() for p, v in self.backup_vars.items()},
            theme=self.settings.get("theme") if self.settings.get("theme") in ("dark", "light", "system") else "dark",
            lang=LANG,
            font_size=self.font_size,
            log_height=self.log_height,
        )
        try:
            maximized = self.is_maximized()
            self.settings["maximized"] = maximized
            if not maximized and self.state() == "normal":
                # winfo_width 是實際像素；存成「未縮放」的大小，否則高 DPI 螢幕每次開啟都會變大
                w = self._reverse_window_scaling(self.winfo_width())
                h = self._reverse_window_scaling(self.winfo_height())
                self.settings["geometry"] = f"{w}x{h}"
                sw, sh, _sc = self.screen_area()
                self.settings["geo_screen"] = f"{sw}x{sh}"  # 記下當時的螢幕大小，換螢幕時才知道要照比例縮放
                # 用 wm geometry 的外框位置（winfo_x/y 是內容區，Windows 會多算標題列高度，每次開啟視窗就往下掉一點）
                gm = re.search(r"\+(-?\d+)\+(-?\d+)$", self.wm_geometry())
                px, py = (int(gm.group(1)), int(gm.group(2))) if gm else (self.winfo_x(), self.winfo_y())
                self.settings["pos"] = f"{px},{py}"
        except Exception:
            log_exc()
        # 先寫暫存檔再整個換掉，程式當掉或斷電也不會留下寫一半的設定檔；舊檔留一份 .bak 備用
        path = settings_path()
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.settings, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            if os.path.isfile(path):
                try:
                    shutil.copyfile(path, path + ".bak")
                except Exception:
                    log_exc()
            os.replace(tmp, path)
        except Exception:
            log_exc()
            try:
                os.remove(tmp)
            except Exception:
                log_exc()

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
            log_exc()

    # ------------------------------------------------------------------ 共用小工具
    def ui(self, func, *args):
        """從背景執行緒安全地呼叫 UI"""
        if not self._closing:
            self.after(0, func, *args)

    def tlog(self, message):
        self.ui(self.log, message)

    def tprogress(self, pct, prefix=None, tracker=None):
        self.ui(self.update_progress_ui, pct, prefix, tracker)

    def ask_main(self, func, *args, **kw):
        """背景執行緒中呼叫對話框，等待使用者回應"""
        ev = threading.Event()
        res = {}

        def run():
            try:
                res["v"] = func(*args, **kw)
            finally:
                ev.set()

        self.after(0, run)
        ev.wait()
        return res.get("v")

    @contextlib.contextmanager
    def busy(self):
        with self._busy_lock:
            self._busy += 1
        try:
            yield
        finally:
            with self._busy_lock:
                self._busy -= 1

    def sync_busy_ui(self):
        """有長時間操作（刷機、安裝、備份…）進行時，把三個分頁裡的按鈕暫時反灰，避免重複按到；
        操作結束後只恢復「被這裡反灰」的按鈕。標記了 _keep_enabled 的按鈕（展開收合、停止錄影）一律不鎖。"""
        try:
            busy = self.is_busy()
            h = getattr(self, "_hist", None)
            if h:
                if busy:
                    h["_busy_seen"] = True
                elif h["_busy_seen"] or time.time() - h["_t"] > 4:
                    self.hist_finish()
            if busy and not getattr(self, "_was_busy", False):
                self._busy_since = time.time()
            elif not busy and getattr(self, "_was_busy", False):
                self.notify_done(time.time() - getattr(self, "_busy_since", time.time()))
            self._was_busy = busy
            if busy and not self._locked_btns:
                def walk(w):
                    for c in w.winfo_children():
                        if isinstance(c, ctk.CTkButton):
                            if not getattr(c, "_keep_enabled", False) and c.cget("state") == "normal":
                                c.configure(state="disabled")
                                self._locked_btns.append(c)
                        walk(c)
                for tab in (self.tab_easy, self.tab_flash, self.tab_tools, self.tab_apps):
                    walk(tab)
            elif not busy and self._locked_btns:
                for c in self._locked_btns:
                    try:
                        c.configure(state="normal")
                    except Exception:
                        log_exc()
                self._locked_btns = []
        except Exception:
            log_exc()
        self.after(500, self.sync_busy_ui)

    # ---------------------------------------------------------------- 刷機紀錄
    def history_path(self):
        return os.path.join(get_exe_dir(), "flash_history.jsonl")

    def hist_start(self, action, files=None):
        """記下一筆刷機類操作；結束後依日誌的 🎉／✅（成功）或 ❌（失敗）判定結果再寫進檔案"""
        self.hist_finish()
        info = self.device_info or {}
        self._hist = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "action": action,
            "model": info.get("model") or info.get("codename") or "", "codename": info.get("codename") or "",
            "serial": self.dev_serial or "", "files": [os.path.basename(f) for f in (files or []) if f],
            "result": None, "_t": time.time(), "_busy_seen": False,
        }

    def hist_mark(self, line):
        h = getattr(self, "_hist", None)
        if not h:
            return
        line = re.sub(r"^\s*\[\d\d:\d\d:\d\d\]\s*", "", line)  # 去掉時間戳記再判斷
        if "🎉" in line or line.lstrip().startswith("✅"):
            h["result"] = "ok"
        elif "❌" in line or "⚠️ 指令結束" in line or "⚠️ Command ended" in line:
            h["result"] = "fail"

    def hist_finish(self):
        h = getattr(self, "_hist", None)
        if not h:
            return
        self._hist = None
        h["result"] = h["result"] or "unknown"
        h["seconds"] = int(time.time() - h.pop("_t"))
        h.pop("_busy_seen", None)
        try:
            path = self.history_path()
            lines = []
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as f:
                    lines = f.read().splitlines()[-499:]
            lines.append(json.dumps(h, ensure_ascii=False))
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except Exception:
            log_exc()

    def show_history(self):
        try:
            with open(self.history_path(), encoding="utf-8") as f:
                rows = [json.loads(x) for x in f if x.strip()]
        except Exception:
            log_exc()
            rows = []
        win = ctk.CTkToplevel(self)
        win.title(T("刷機紀錄"))
        win.geometry("820x520")
        win.transient(self)
        box = ctk.CTkTextbox(win, font=ctk.CTkFont(family="Consolas", size=13), wrap="word")
        box.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        tb = box._textbox
        tb.tag_configure("ok", foreground="#2E9E5B")
        tb.tag_configure("fail", foreground="#E5484D")
        tb.tag_configure("unknown", foreground="#D98E04")
        tb.tag_configure("dim", foreground="#8B95A5")
        if not rows:
            tb.insert("end", T("還沒有紀錄。刷鏡像、Sideload、一鍵流程、解鎖、切槽位、還原備份都會自動記錄在這裡。"))
        label = {"ok": T("✅ 成功"), "fail": T("❌ 失敗"), "unknown": T("❔ 未確認")}
        for r in reversed(rows):
            res = r.get("result", "unknown")
            tb.insert("end", f"{r.get('time', '')}  ", ("dim",))
            tb.insert("end", f"{label.get(res, res)}  ", (res,))
            tb.insert("end", f"{r.get('action', '')}\n")
            dev = " · ".join(x for x in (r.get("model"), r.get("serial")) if x)
            tb.insert("end", "    📱 " + (dev or T("未知機型")) + T("　耗時 {s} 秒", s=r.get("seconds", 0)) + "\n", ("dim",))
            if r.get("files"):
                tb.insert("end", "    📄 " + "、".join(r["files"]) + "\n", ("dim",))
            tb.insert("end", "\n")
        tb.configure(state="disabled")
        bar = ctk.CTkFrame(win, fg_color="transparent")
        bar.pack(fill="x", padx=10, pady=(0, 10))
        ctk.CTkButton(bar, text=T("📂 開啟紀錄檔"), width=130, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=lambda: open_path(get_exe_dir())).pack(side="left")
        ctk.CTkButton(bar, text=T("關閉"), width=90, command=win.destroy).pack(side="right")
        win.after(150, win.lift)

    def notify_done(self, seconds):
        """長時間操作（≥15 秒）結束：視窗不在前景時響一聲並閃爍工作列，離開畫面也知道做完了"""
        if seconds < 15:
            return
        try:
            if self.focus_displayof() is not None:
                return
            self.bell()
            if IS_WIN:
                import ctypes

                class FLASHWINFO(ctypes.Structure):
                    _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p), ("dwFlags", ctypes.c_uint),
                                ("uCount", ctypes.c_uint), ("dwTimeout", ctypes.c_uint)]
                hwnd = ctypes.windll.user32.GetParent(self.winfo_id()) or self.winfo_id()
                info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x0000000F | 0x0000000C, 5, 0)  # ALL|TIMERNOFG
                ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
        except Exception:
            log_exc()

    def is_busy(self):
        return self._busy > 0 or any(p.poll() is None for p in list(self.running_procs))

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

    def run_bytes(self, cmd, timeout=None):
        return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=no_window_flag())

    @staticmethod
    def proc_output(proc):
        return ((proc.stdout or "") + (proc.stderr or "")).strip()

    def get_tool_cmd(self, tool_name):
        exe_name = tool_name + EXE_SUFFIX
        for folder in (self.platform_tools_dir.get().strip(), os.path.join(get_exe_dir(), "bin")):
            local_tool = os.path.join(folder, exe_name)
            if folder and os.path.isfile(local_tool):
                return local_tool
        return tool_name

    def adb(self, *args):
        cmd = [self.get_tool_cmd("adb")]
        if self.dev_serial and self.dev_mode not in ("fastboot", None):
            cmd += ["-s", self.dev_serial]
        return cmd + list(args)

    def fastboot(self, *args):
        cmd = [self.get_tool_cmd("fastboot")]
        if self.dev_serial and self.dev_mode == "fastboot":
            cmd += ["-s", self.dev_serial]
        return cmd + list(args)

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
            log_exc()
            try:
                proc.kill()
            except Exception:
                log_exc()

    def require_mode(self, modes, action_name, then=None):
        """檢查裝置模式；不符時提示並回傳 False。
        then：需要 Fastboot、手機卻在系統／Recovery 時，可以讓程式幫忙重啟到 Fastboot，連上後呼叫 then() 繼續"""
        if self.dev_mode in modes:
            return True
        if then is not None and "fastboot" in modes and self.dev_mode in ("adb", "recovery") and not self.is_busy():
            if messagebox.askyesno(
                action_name,
                T("這個功能需要手機在 Fastboot 模式，目前是「{now}」。\n\n要幫你重啟到 Fastboot，連上後自動繼續嗎？",
                  now=self.mode_text(self.dev_mode)) + self.device_desc(),
            ):
                self.reboot_to_fastboot_then(action_name, then)
            return False
        names = {
            "adb": T("系統 (ADB)"),
            "recovery": "Recovery",
            "sideload": "Sideload",
            "fastboot": "Fastboot",
        }
        need = " / ".join(names.get(m, m) for m in modes)
        now = self.mode_text(self.dev_mode)
        messagebox.showwarning(
            action_name,
            T("這個功能需要手機在「{need}」模式。\n目前狀態：{now}", need=need, now=now),
        )
        return False

    def reboot_to_fastboot_then(self, action_name, then):
        """adb reboot bootloader，等手機進 Fastboot（最多 60 秒）後在主執行緒呼叫 then()"""
        def task():
            ok = False
            try:
                with self.busy():
                    self.tlog(T("🔄 為了「{a}」，正在讓手機重啟到 Fastboot...", a=action_name))
                    self.run_capture(self.adb("reboot", "bootloader"), timeout=15)
                    ok = bool(self.wait_for_mode(("fastboot",), 60, T("⏳ 等待手機進入 Fastboot 模式 (最多 60 秒)...")))
                    if not ok:
                        self.tlog(T("❌ 等待逾時，沒有偵測到 Fastboot。請手動進入 Fastboot（多數機型是 電源鍵 + 音量減）後再按一次。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 重啟到 Fastboot 失敗：{e}", e=e))
            if ok:
                self.tlog(T("✅ 已進入 Fastboot，繼續「{a}」", a=action_name))
                self.ui(then)
        threading.Thread(target=task, daemon=True).start()

    # ------------------------------------------------------------------ 介面
    def setup_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        self.grid_rowconfigure(5, weight=0)
        init_h = getattr(self, "_init_h", 942)
        default_log_h = 90 if init_h < 700 else self.default_log_height(init_h)  # 日誌區照視窗高度比例
        try:
            self.log_height = max(LOG_MIN_H, int(self.settings.get("log_height", default_log_h)))
            if getattr(self, "_screen_changed", False):  # 換螢幕時日誌區跟著視窗高度等比例縮放
                self.log_height = max(LOG_MIN_H, round(self.log_height * getattr(self, "_log_scale", 1.0)))
        except (TypeError, ValueError):
            log_exc(logging.DEBUG)
            self.log_height = default_log_h
        self.log_maximized = False

        self.build_header()
        self.build_status_panel()

        self.tabs = ctk.CTkTabview(self, height=280 if self.compact else 420)
        self.tabs.grid(row=2, column=0, padx=16, pady=(0, 4), sticky="nsew")
        self.tab_easy = self.tabs.add(T("🚀 新手"))
        self.tab_flash = self.tabs.add(T("⚡ 刷機"))
        self.tab_tools = self.tabs.add(T("🧰 裝置工具"))
        self.tab_apps = self.tabs.add(T("📦 App 管理"))
        self.tab_files = self.tabs.add(T("📁 檔案"))
        try:  # 分頁標籤加寬、加高、字放大，三個分頁平均撐滿整排（用到 customtkinter 內部元件，失敗就維持預設外觀）
            seg = self.tabs._segmented_button
            seg.configure(height=36, font=ctk.CTkFont(size=14, weight="bold"))
            seg.grid_configure(sticky="ew")
        except Exception:
            log_exc()
        for t in (self.tab_easy, self.tab_flash, self.tab_tools, self.tab_apps):
            t.grid_columnconfigure(0, weight=1)
            t.grid_rowconfigure(0, weight=1)
        self.tabs.configure(command=self.on_tab_change)
        self.build_easy_tab(self.tab_easy)
        # 「刷機」「裝置工具」「App 管理」三頁元件很多（約佔啟動時間 2/3），等主視窗（新手首頁）畫出來之後再建
        self._rest_built = False
        self.after_idle(lambda: self.after(10, self._build_rest_tabs))

        # 進度
        progress_frame = ctk.CTkFrame(self, fg_color="transparent")
        progress_frame.grid(row=3, column=0, padx=22, pady=(0, 2), sticky="ew")
        progress_frame.grid_columnconfigure(1, weight=1)
        self.progress_label = ctk.CTkLabel(
            progress_frame,
            text=T("目前狀態：待機中 (0%)"),
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=C_STATUS,
            anchor="w",
            width=300,
        )
        self.progress_label.grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.progress_bar = ctk.CTkProgressBar(progress_frame, height=12, progress_color="#2A9D8F")
        self.progress_bar.grid(row=0, column=1, sticky="ew")
        self.progress_bar.set(0)
        self.progress_stats = ctk.CTkLabel(
            progress_frame, text="", anchor="w", font=ctk.CTkFont(size=12), text_color=C_MUTED, height=16,
        )
        self.progress_stats.grid(row=1, column=0, columnspan=2, sticky="w", pady=(1, 0))
        self.active_tracker = None
        self.after(1000, self._tick_stats)

        # 日誌
        log_head = ctk.CTkFrame(self, fg_color="transparent")
        log_head.grid(row=4, column=0, padx=20, pady=(0, 0), sticky="ew")
        log_head.grid_columnconfigure(0, weight=1)
        # 分割線：上下拖曳調整日誌區大小
        self.log_sash = ctk.CTkFrame(log_head, height=8, corner_radius=0, fg_color="transparent", cursor="sb_v_double_arrow")
        self.log_sash.grid(row=0, column=0, columnspan=6, sticky="ew", pady=(0, 2))
        grip = ctk.CTkFrame(self.log_sash, height=5, width=120, corner_radius=2, fg_color=("#9CA3AF", "#6B7280"),
                            cursor="sb_v_double_arrow")
        grip.place(relx=0.5, rely=0.5, anchor="center")
        for w in (self.log_sash, grip):
            w.bind("<ButtonPress-1>", self._sash_press)
            w.bind("<B1-Motion>", self._sash_drag)
            w.bind("<ButtonRelease-1>", lambda _e: self.save_settings())
            w.bind("<Double-Button-1>", lambda _e: self.toggle_log_maximize())
        self.log_title = ctk.CTkLabel(log_head, text=T("執行日誌 (Console Output):"), anchor="w")
        self.log_title.grid(row=1, column=0, sticky="w")
        Tooltip(self.log_sash, T("上下拖曳調整日誌區大小，雙擊可最大化／還原"))
        small = dict(height=24, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER)
        self.btn_copy = ctk.CTkButton(log_head, text=T("📋 複製"), width=72, command=self.copy_log, **small)
        self.btn_copy.grid(row=1, column=1, padx=(4, 0))
        ctk.CTkButton(log_head, text=T("📌 貼上"), width=64, command=self.paste_to_cmd, **small).grid(
            row=1, column=2, padx=(4, 0))
        ctk.CTkButton(log_head, text=T("➕ 加大"), width=64, command=lambda: self.resize_log(+80), **small).grid(
            row=1, column=3, padx=(4, 0))
        ctk.CTkButton(log_head, text=T("➖ 縮小"), width=64, command=lambda: self.resize_log(-80), **small).grid(
            row=1, column=4, padx=(4, 0))
        self.btn_log_max = ctk.CTkButton(log_head, text=T("⛶ 最大化"), width=80, command=self.toggle_log_maximize, **small)
        self.btn_log_max.grid(row=1, column=5, padx=(4, 0))
        ctk.CTkButton(log_head, text=T("💾 匯出日誌"), width=96, command=self.export_log, **small).grid(
            row=1, column=6, padx=4)
        ctk.CTkButton(log_head, text=T("🧹 清空"), width=70, command=self.clear_log, **small).grid(row=1, column=7)
        ctk.CTkButton(log_head, text=T("🧾 問題回報"), width=96, command=self.quick_report, **small).grid(
            row=1, column=9, padx=(4, 0))
        self.log_errors_only = False
        self.btn_log_filter = ctk.CTkButton(log_head, text=T("🔍 只看錯誤"), width=96, command=self.toggle_log_filter, **small)
        self.btn_log_filter.grid(row=1, column=8, padx=(4, 0))
        # 窄視窗時日誌按鈕只留圖示（文字改成滑鼠提示），標題縮短，避免把「執行日誌」擠掉
        self.log_head_btns = []
        for b in log_head.grid_slaves(row=1):
            if isinstance(b, ctk.CTkButton):
                self.log_head_btns.append((b, b.cget("text"), b.cget("width"), Tooltip(b, "")))

        self.log_box = ctk.CTkTextbox(self, height=self.log_height, font=ctk.CTkFont(family="Consolas", size=13))
        self.log_box.grid(row=5, column=0, padx=20, pady=(4, 4), sticky="nsew")
        _tb = self.log_box._textbox
        _tb.tag_configure("err", foreground="#E5484D")    # 錯誤／失敗
        _tb.tag_configure("warn", foreground="#D98E04")   # 警告
        _tb.tag_configure("ok", foreground="#2E9E5B")     # 成功
        _tb.tag_configure("cmd", foreground="#2AA9C9")    # 執行的指令（❯ adb ...）
        _tb.tag_configure("info", foreground="#5B8DEF")   # 提示／說明（💡 ℹ️ 📌 🔎 👉 …）
        _tb.tag_configure("normal", elide=False)          # 其他（「只看錯誤」時隱藏）
        _tb.tag_configure("ts", foreground="#8B95A5")     # 時間戳記用灰色，最後設定所以優先於上面的顏色
        _tb.tag_configure("link", underline=True, foreground="#38BDF8")  # 檔案路徑：點一下開啟所在資料夾
        _tb.tag_bind("link", "<Button-1>", self.on_log_link)
        _tb.tag_bind("link", "<Enter>", lambda e: _tb.configure(cursor="hand2"))
        _tb.tag_bind("link", "<Leave>", lambda e: _tb.configure(cursor=""))

        self.setup_command_bar()

        self.log(
            T("💡 歡迎使用 Android 刷機與 Root 工具箱！") + "\n"
            + T("📂 目前工作目錄: {d}", d=get_exe_dir()) + "\n"
            + T("🔧 ADB 工具目錄: {d}", d=self.platform_tools_dir.get()) + "\n"
            + T("⌨️ 下方命令列可直接輸入 adb / fastboot / 系統指令，輸入 help 查看說明") + "\n"
            + (T("🖱️ 可以把 img / zip / apk 檔案直接拖進視窗") + "\n" if self.dnd_ok else "")
            + "-" * 72
        )

    def build_header(self):
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, padx=20, pady=(8, 0), sticky="ew")
        head.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            head, text=T("Android 刷機與 Root 工具箱"), font=ctk.CTkFont(size=22, weight="bold")
        ).grid(row=0, column=0, sticky="w")
        self.res_label = None
        if not self.compact:  # 小螢幕省略副標題，把空間留給操作區
            ctk.CTkLabel(
                head,
                text=T("通用 A/B 機型 · ADB 自動更新 · 一鍵刷機 · 分割區備份 · Magisk / KSU / APatch · 內建命令列"),
                text_color=C_ACCENT, anchor="w",
            ).grid(row=1, column=0, columnspan=2, sticky="w")
            self._subtitle_base = ""  # 版本號移到右上角「檢查更新」前面
            self.res_label = ctk.CTkLabel(head, text="", text_color=C_MUTED, anchor="w",
                                          font=ctk.CTkFont(size=13))
            self.res_label.grid(row=2, column=0, sticky="e", padx=(0, 8))  # 緊貼在「一鍵調整解析度」按鈕前面

        right = ctk.CTkFrame(head, fg_color="transparent")
        right.grid(row=0, column=1, sticky="e")
        # 解析度按鈕與解析度顯示自己一行（放在標題下方，不跟右上角的更新／字體／主題／語言擠在一起）
        self.btn_res = ctk.CTkButton(
            head, text=T("📐 一鍵調整解析度"), width=150, height=30,
            fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER, command=self.show_resolution_menu,
            font=ctk.CTkFont(size=13),
        )
        if self.compact:
            self.btn_res.grid(row=1, column=1, sticky="e", pady=(2, 0))
            self._subtitle_base = ""  # 版本號移到右上角「檢查更新」前面
            self.res_label = ctk.CTkLabel(head, text="", text_color=C_MUTED, anchor="w",
                                          font=ctk.CTkFont(size=13))
            self.res_label.grid(row=1, column=0, sticky="e", padx=(0, 8))
        else:
            self.btn_res.grid(row=2, column=1, sticky="e", pady=(2, 0))
        self.btn_update = ctk.CTkButton(
            right, text=T("🔄 檢查更新"), width=100, height=28,
            fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
            command=lambda: self.check_for_update(silent=False),
        )
        self.ver_label = ctk.CTkLabel(right, text=f"v{APP_VERSION}", text_color=C_MUTED,
                                      font=ctk.CTkFont(size=13, weight="bold"))
        self.ver_label.pack(side="left", padx=(0, 6))
        self.btn_update.pack(side="left", padx=2)
        self.font_title = ctk.CTkLabel(right, text=T("字體"), text_color=C_MUTED)
        self.font_title.pack(side="left", padx=(6, 2))
        self.font_seg = ctk.CTkSegmentedButton(
            right, values=[T("小"), T("中"), T("大")], height=28, command=self.change_font_size,
        )
        self.font_seg.set({"s": T("小"), "l": T("大")}.get(self.font_size, T("中")))
        self.font_seg.pack(side="left", padx=(0, 4))
        self.btn_theme = ctk.CTkButton(
            right, text=self.THEME_ICONS.get(self.settings.get("theme"), "☀️"), width=36, height=28,
            fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER, command=self.toggle_theme,
        )
        self.btn_theme.pack(side="left", padx=2)
        self.lang_menu = ctk.CTkOptionMenu(
            right, values=["繁體中文", "English"], width=110, height=28,
            command=self.change_language,
        )
        self.lang_menu.set("English" if LANG == "en" else "繁體中文")
        self.lang_menu.pack(side="left", padx=(2, 0))

    def build_status_panel(self):
        panel = ctk.CTkFrame(self)
        panel.grid(row=1, column=0, padx=20, pady=(6, 2), sticky="ew")
        panel.grid_columnconfigure(1, weight=1)

        self.status_label = ctk.CTkLabel(
            panel, text=T("⚪ 偵測裝置中..."), font=ctk.CTkFont(size=14, weight="bold"), anchor="w"
        )
        self.status_label.grid(row=0, column=0, columnspan=2, padx=12, pady=(6, 0), sticky="w")
        self._status_color_default = self.status_label.cget("text_color")

        btns = ctk.CTkFrame(panel, fg_color="transparent")
        btns.grid(row=0, column=2, padx=10, pady=(6, 0), sticky="e")
        self.btn_no_dev = ctk.CTkButton(  # 只有偵測不到裝置時才顯示
            btns, text=T("❓ 連不上？"), width=92, height=26,
            fg_color="#B45309", hover_color="#92400E", command=self.show_connect_help,
        )
        self.btn_no_dev._keep_enabled = True
        Tooltip(self.btn_no_dev, T("偵測不到手機時的檢查步驟"))
        self.btn_pick_dev = ctk.CTkButton(  # 只有同時接多支手機才顯示
            btns, text=T("📱 切換手機"), width=96, height=26,
            fg_color="#2563EB", hover_color="#1D4ED8", command=self.show_device_picker,
        )
        self.btn_pick_dev._keep_enabled = True
        Tooltip(self.btn_pick_dev, T("同時接了多支手機：選擇要操作哪一支"))
        self.btn_wifi = ctk.CTkButton(
            btns, text=T("📶 無線"), width=70, height=26,
            fg_color="#0EA5E9", hover_color="#0284C7", command=self.goto_wifi,
        )
        self.btn_wifi._keep_enabled = True
        self.btn_wifi.pack(side="left", padx=(0, 6))
        Tooltip(self.btn_wifi, T("用 IP 無線連線手機（跳到「裝置工具 → 無線 ADB」）"))
        self.btn_scrcpy = ctk.CTkButton(
            btns, text=T("🖥️ 投影"), width=70, height=26,
            fg_color="#0F766E", hover_color="#115E59", command=self.start_scrcpy,
        )
        self.btn_scrcpy.pack(side="left", padx=(0, 6))
        Tooltip(self.btn_scrcpy, T("在電腦上看手機畫面，用滑鼠鍵盤操作（scrcpy，第一次使用會自動下載）"))
        self.btn_dl_root = ctk.CTkButton(
            btns, text=T("⬇️ Root"), width=78, height=26,
            fg_color="#16A085", hover_color="#12876F", command=self.download_root_apk,
        )
        self.btn_dl_root.pack(side="left", padx=(0, 6))
        Tooltip(self.btn_dl_root, T("下載 Root App（Magisk／KernelSU／KernelSU Next／APatch）的最新版 APK，推送到手機並直接安裝"))
        self.btn_update_pt = ctk.CTkButton(
            btns, text="⬇️ ADB", width=70, height=26,
            fg_color="#8E44AD", hover_color="#732D91", command=self.download_latest_platform_tools,
        )
        self.btn_update_pt.pack(side="left", padx=(0, 6))
        Tooltip(self.btn_update_pt, T("下載最新版 Google 官方 ADB / Fastboot（platform-tools）"))
        btn_refresh = ctk.CTkButton(
            btns, text=T("🔄 重新整理"), width=90, height=26,
            fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER, command=self.refresh_device_info,
        )
        btn_refresh.pack(side="left")
        Tooltip(btn_refresh, T("重新偵測手機連線狀態並讀取裝置資訊"))

        info = ctk.CTkFrame(panel, fg_color="transparent")
        info.grid(row=1, column=0, columnspan=3, padx=12, pady=(2, 6), sticky="ew")
        self.info_labels = {}
        fields = [
            ("model", T("型號")),
            ("codename", T("代號")),
            ("android", "Android"),
            ("slot", T("槽位")),
            ("bootloader", "Bootloader"),
            ("build", T("版本")),
        ]
        self.info_titles = dict(fields)
        for i, (key, title) in enumerate(fields):
            info.grid_columnconfigure(i, weight=1)
            if self.compact:
                # 小螢幕：標題和數值放同一行，省掉一整列高度
                lbl = ctk.CTkLabel(info, text=f"{title} —", font=ctk.CTkFont(size=12, weight="bold"), anchor="w")
                lbl.grid(row=0, column=i, sticky="w", padx=4)
            else:
                ctk.CTkLabel(info, text=title, text_color=C_MUTED, font=ctk.CTkFont(size=11)).grid(
                    row=0, column=i, sticky="w", padx=4
                )
                lbl = ctk.CTkLabel(info, text="—", font=ctk.CTkFont(size=13, weight="bold"), anchor="w")
                lbl.grid(row=1, column=i, sticky="w", padx=4)
            self.info_labels[key] = lbl

    def section_label(self, parent, text, row, columnspan=3):
        lbl = ctk.CTkLabel(parent, text=text, font=ctk.CTkFont(weight="bold"), anchor="w", justify="left")
        lbl.grid(row=row, column=0, columnspan=columnspan, sticky="ew", padx=15, pady=(8, 2))
        self.auto_wrap(lbl)
        return lbl

    def make_collapsible(self, frame, header, key, default_open=True):
        """把一個區塊（frame，row 0 是標題 header）做成可收合：點標題或右側箭頭展開／收起，狀態記在設定檔。
        要在區塊裡的內容都建好之後才呼叫。"""
        opened = (self.settings.get("tools_open") or {}).get(key, default_open)
        cols = max(1, frame.grid_size()[0])
        arrow = ctk.CTkButton(frame, text="▾", width=28, height=22, fg_color="transparent",
                              hover_color=C_GRAY_HOVER, text_color=C_MUTED)
        arrow.grid(row=0, column=cols - 1, padx=(0, 10), pady=(6, 0), sticky="e")

        # 先記下內容元件：grid_remove() 之後它們就不在 grid_slaves() 裡了，展開時要靠這份清單
        body = [w for w in frame.grid_slaves() if w is not header and w is not arrow]

        def apply():
            for w in body:
                if opened:
                    w.grid()
                else:
                    w.grid_remove()
            arrow.configure(text="▾" if opened else "▸")

        def toggle(_e=None):
            nonlocal opened
            opened = not opened
            store = self.settings.setdefault("tools_open", {})
            store[key] = opened
            apply()
            self.save_settings()

        arrow._keep_enabled = True
        arrow.configure(command=toggle)
        header.configure(cursor="hand2")
        header.bind("<Button-1>", toggle)
        apply()
        # 讓其他地方可以「確保展開」這個區塊（例如狀態列的 📶 無線按鈕）
        if not hasattr(self, "_section_openers"):
            self._section_openers = {}
        self._section_openers[key] = lambda: None if opened else toggle()

    def _btn(self, parent, text, command, color, hover, row, col, colspan=1, height=30, tip=None):
        kw = {"fg_color": color}
        if hover:
            kw["hover_color"] = hover
        b = ctk.CTkButton(parent, text=text, command=command, height=height, **kw)
        b.grid(row=row, column=col, columnspan=colspan, padx=8, pady=3, sticky="ew")
        if tip:
            Tooltip(b, tip)
        return b

    def create_file_row(self, parent, label_text, string_var, filetypes=None, row=0, extra=None, flash_part=None):
        ctk.CTkLabel(parent, text=label_text, width=175, anchor="w").grid(
            row=row, column=0, padx=(12, 5), pady=3, sticky="w"
        )
        ctk.CTkEntry(parent, textvariable=string_var).grid(row=row, column=1, padx=5, pady=3, sticky="ew")

        def browse():
            cur = string_var.get().strip()
            init = os.path.dirname(cur) if cur and os.path.isdir(os.path.dirname(cur)) else self.last_dir("files")
            path = filedialog.askopenfilename(initialdir=init, filetypes=filetypes)
            if path:
                self.remember_dir("files", path)
                string_var.set(path)

        if extra:
            box = ctk.CTkFrame(parent, fg_color="transparent")
            box.grid(row=row, column=2, padx=(4, 4), pady=3)
            ctk.CTkButton(box, text=T("瀏覽..."), width=70, command=browse).pack(side="left")
            ctk.CTkButton(box, text=extra[0], width=110, command=extra[1], fg_color="#10B981",
                          hover_color="#059669").pack(side="left", padx=(4, 0))
        else:
            ctk.CTkButton(parent, text=T("瀏覽..."), width=80, command=browse).grid(
                row=row, column=2, padx=(4, 4), pady=3
            )
        ctk.CTkButton(
            parent, text="✕", width=28, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
            command=lambda: string_var.set(""),
        ).grid(row=row, column=3, padx=(0, 12 if not flash_part else 4), pady=3)
        if flash_part:  # 選好檔案後直接在這一列刷入（flash_part：分割區名稱，或回傳分割區名稱的函式）
            ctk.CTkButton(
                parent, text=T("⚡ 刷入"), width=64, fg_color="#E07A5F", hover_color="#C86448",
                command=lambda: self.flash_one(flash_part() if callable(flash_part) else flash_part, string_var),
            ).grid(row=row, column=4, padx=(0, 12), pady=3)

    def flash_one(self, part, string_var):
        """只刷這一列選的鏡像到指定分割區（fastboot flash），不用整批"""
        path = string_var.get().strip()
        if not path or not os.path.isfile(path):
            messagebox.showwarning(T("缺少檔案"), T("請先選擇要刷入 {p} 的鏡像檔！", p=part))
            return
        low = os.path.basename(path).lower()
        note = ""
        if "patched" in low or "magisk" in low:
            note = T("\n\n⚠️ 這是修補過的鏡像（Root 用）。若刷了之後一直重開，請改刷原廠、沒修補的鏡像。")
            w = self.patch_warning(part, path)
            if w:
                note += "\n" + w
        if not self.bootloader_ok(T("刷入鏡像")):
            return
        if not self.battery_ok(T("刷入鏡像")):
            return
        if not messagebox.askyesno(T("確認刷入"), T("即將以 fastboot 刷入以下分割區：\n\n{s}\n\n確定要繼續嗎？",
                                                    s=f"  • {part}  ←  {os.path.basename(path)}") + note + self.device_desc()):
            return
        self.hist_start(T("刷入鏡像"), [path])

        def task():
            try:
                with self.busy():
                    self.tlog(T("\n=== 刷入 {p} ===", p=part))
                    if self.flash_list([(part, path)], T("刷入鏡像")):
                        self.tprogress(100, T("✅ {p} 刷入完成", p=part), self.flash_tracker)
                        self.tlog(T("🎉 {p} 刷入成功！需要的話按「🔄 Fastboot 重啟進系統」。", p=part))
            except FileNotFoundError:
                log_exc(logging.DEBUG)
                self.tlog(T("❌ 找不到 fastboot，請先點擊「⬇️ ADB」按鈕下載。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 發生例外錯誤: {e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def auto_wrap(self, label, min_w=300, pad=10):
        """標籤寬度改變時重新換行；加上延遲與門檻，避免捲動條出現 / 消失造成寬度來回震盪"""
        state = {"job": None, "wrap": 0}

        def apply():
            state["job"] = None
            try:
                try:  # winfo_width 是實際像素，CTkLabel 的 wraplength 會再乘上縮放比例，所以要先除回來
                    sc = label._get_widget_scaling()
                except Exception:
                    log_exc()
                    sc = 1.0
                new = max(min_w, int((label.winfo_width() - pad) / sc))
                if abs(new - state["wrap"]) >= 24:
                    state["wrap"] = new
                    label.configure(wraplength=new)
            except Exception:
                log_exc()

        def on_cfg(_e):
            if state["job"] is None:
                state["job"] = label.after(120, apply)

        label.bind("<Configure>", on_cfg)

    def build_drop_card(self, top):
        card = ctk.CTkFrame(top, border_width=2, border_color=("#2A9D8F", "#2A9D8F"))
        card.grid(row=1, column=0, padx=8, pady=4, sticky="ew")
        card.grid_columnconfigure((0, 1, 2), weight=1, uniform="chip")
        head = ctk.CTkLabel(
            card, anchor="w", justify="left", font=ctk.CTkFont(size=14, weight="bold"),
            text=T("📥 把鏡像 (.img)、ROM (.zip)、Magisk / KSU 或整個資料夾，拖到這裡（拖到視窗任何位置都可以）"),
        )
        head.grid(row=0, column=0, columnspan=3, padx=12, pady=(8, 0), sticky="ew")
        self.auto_wrap(head)
        sub = ctk.CTkLabel(
            card, anchor="w", justify="left", text_color=C_MUTED,
            text=T("程式會依檔名與檔案內容自動歸類到對應欄位，下面清單會顯示已放入與還缺少的檔案。"),
        )
        sub.grid(row=1, column=0, columnspan=3, padx=12, pady=(0, 4), sticky="ew")
        self.auto_wrap(sub)
        self.drop_sub = sub
        self.chip_detail_open = False  # 檔案齊全時預設只顯示一行摘要，按「檔案明細」才展開
        self.chip_labels = {}
        names = list(FLASH_ORDER) + ["ROM", "Root"]
        for i, name in enumerate(names):
            lbl = ctk.CTkLabel(card, text="", anchor="w", justify="left", font=ctk.CTkFont(size=12))
            lbl.grid(row=2 + i // 3, column=i % 3, padx=(12, 4), pady=1, sticky="ew")
            self.auto_wrap(lbl, 120, 8)
            self.chip_labels[name] = lbl
        last_row = 2 + (len(names) + 2) // 3
        self.check_summary = ctk.CTkLabel(card, text="", anchor="w", justify="left", font=ctk.CTkFont(size=13, weight="bold"))
        self.check_summary.grid(row=last_row, column=0, columnspan=3, padx=12, pady=(6, 0), sticky="ew")
        self.auto_wrap(self.check_summary)
        self.drop_result = ctk.CTkLabel(card, text="", anchor="w", justify="left", text_color=C_MUTED)
        self.drop_result.grid(row=last_row + 1, column=0, columnspan=3, padx=12, pady=(0, 2), sticky="ew")
        self.auto_wrap(self.drop_result)
        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.grid(row=last_row + 2, column=0, columnspan=3, padx=8, pady=(0, 8), sticky="w")
        ctk.CTkButton(btns, text=T("📂 掃描資料夾"), width=120, command=self.scan_folder).pack(side="left", padx=4)
        ctk.CTkButton(btns, text=T("🧹 全部清空"), width=100, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=self.clear_all_files).pack(side="left", padx=4)
        self.btn_chip_detail = ctk.CTkButton(btns, text=T("👁 檔案明細"), width=100, fg_color=C_GRAY_BTN,
                                             hover_color=C_GRAY_HOVER, command=self.toggle_chip_detail)
        self.btn_chip_detail._keep_enabled = True
        self.btn_chip_detail.pack(side="left", padx=4)
        self._check_job = None
        for var in list(self.img_paths.values()) + [self.addon_path, self.patched_boot_path]:
            var.trace_add("write", lambda *_: self.schedule_file_check())
        self.update_file_check()

    def schedule_file_check(self):
        if self._check_job is not None:
            try:
                self.after_cancel(self._check_job)
            except Exception:
                log_exc()
        self._check_job = self.after(200, self.update_file_check)

    def toggle_files(self):
        self.files_open = not self.files_open
        self.settings["files_open"] = self.files_open
        self.apply_files_open()

    def apply_files_open(self):
        if not hasattr(self, "btn_files_toggle") or not hasattr(self, "file_frame"):
            return
        if self.files_open:
            self.file_frame.grid()
        else:
            self.file_frame.grid_remove()
        n = 0
        try:
            n = sum(1 for v in list(self.img_paths.values()) + [self.rom_path, self.addon_path, self.patched_boot_path] if v.get().strip())
        except Exception:
            log_exc()
        arrow = "▼" if self.files_open else "▶"
        hint = T("　（點一下收合）") if self.files_open else T("　（手動指定檔案、ADB 路徑、Root 分割區；平常直接拖拉即可）")
        self.btn_files_toggle.configure(text=f"{arrow}  " + T("📁 選擇檔案（已放入 {n} 個）", n=n) + hint)

    def update_file_check(self):
        if not hasattr(self, "chip_labels"):
            return
        self._check_job = None
        self.apply_files_open()
        imgs = {p: v.get() for p, v in self.img_paths.items()}
        items, summary, level = check_files(
            imgs, self.rom_path.get(), self.addon_path.get(), self.patched_boot_path.get(),
            (self.device_info.get("codename") or ""), self.dev_mode,
        )
        colors = {
            "ok": ("#047857", "#34D399"), "optional": C_MUTED,
            "missing": ("#B91C1C", "#F87171"), "warn": ("#B45309", "#FBBF24"),
        }
        icons = {"ok": "✅", "optional": "⬜", "missing": "❌", "warn": "⚠️"}
        for name, state, detail in items:
            title = {"ROM": T("ROM 刷機包"), "Root": T("Root (Magisk / KSU / 修補檔)")}.get(name, f"{name}.img")
            self.chip_labels[name].configure(text=f"{icons[state]} {title}\n     {detail}", text_color=colors[state])
        self.check_summary.configure(
            text=summary,
            text_color={"ok": ("#047857", "#34D399"), "warn": ("#B45309", "#FBBF24"), "missing": ("#B91C1C", "#F87171")}[level],
        )
        # 檔案都齊全時把每個檔案的明細收起來，只留一行摘要；有缺漏或警告時一定展開
        self._chip_level = level
        show = level != "ok" or self.chip_detail_open
        for w in [self.drop_sub] + list(self.chip_labels.values()):
            if show:
                w.grid()
            else:
                w.grid_remove()
        self.btn_chip_detail.configure(
            text=T("🙈 收起明細") if (level == "ok" and self.chip_detail_open) else T("👁 檔案明細"),
            state="normal" if level == "ok" else "disabled",
        )
        self.update_step_highlight()

    def toggle_chip_detail(self):
        self.chip_detail_open = not self.chip_detail_open
        self.update_file_check()

    def update_step_highlight(self):
        """依目前手機模式，把對應的步驟標題標成醒目顏色並加上「▶」，其餘維持一般"""
        heads = getattr(self, "step_heads", None)
        if not heads:
            return
        cur = {"fastboot": 1, "recovery": 2, "sideload": 2, "adb": 3}.get(self.dev_mode)
        for n, (lbl, base) in heads.items():
            if n == cur:
                lbl.configure(text="▶ " + base, text_color=("#047857", "#34D399"))
            else:
                lbl.configure(text=base, text_color=("gray10", "gray90"))

    def scan_folder(self):
        d = filedialog.askdirectory(initialdir=self.last_dir("rom_folder"), title=T("選擇放有鏡像 / ROM 的資料夾"))
        if d:
            self.remember_dir("rom_folder", d)
            self.handle_dropped_files([d])

    def clear_all_files(self):
        for v in self.img_paths.values():
            v.set("")
        for v in (self.rom_path, self.addon_path, self.patched_boot_path):
            v.set("")
        self.drop_result.configure(text="")

    def build_flash_tab(self, tab):
        top = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        self.flash_scroll = top
        top.grid(row=0, column=0, sticky="nsew")
        top.grid_columnconfigure(0, weight=1)

        # 一鍵流程
        self.btn_oneclick = ctk.CTkButton(
            top,
            text=T("🚀 一鍵完整刷機流程（刷前置鏡像 → Sideload ROM → 刷 Root → 開機）"),
            command=self.one_click_flow,
            fg_color="#7C3AED", hover_color="#6D28D9", height=38,
            font=ctk.CTkFont(size=14, weight="bold"),
        )
        self.btn_oneclick.grid(row=0, column=0, padx=8, pady=(4, 6), sticky="ew")

        self.build_drop_card(top)

        self.files_open = bool(self.settings.get("files_open", False))
        self.btn_files_toggle = ctk.CTkButton(
            top, text="", anchor="w", height=30, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
            command=self.toggle_files,
        )
        self.btn_files_toggle._keep_enabled = True
        self.btn_files_toggle.grid(row=2, column=0, padx=8, pady=(4, 0), sticky="ew")
        file_frame = self.file_frame = ctk.CTkFrame(top)
        file_frame.grid(row=3, column=0, padx=8, pady=4, sticky="ew")
        file_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(file_frame, text=T("ADB/Fastboot 路徑:"), width=175, anchor="w").grid(
            row=0, column=0, padx=(12, 5), pady=3, sticky="w"
        )
        ctk.CTkEntry(file_frame, textvariable=self.platform_tools_dir).grid(row=0, column=1, padx=5, pady=3, sticky="ew")
        ctk.CTkButton(file_frame, text=T("瀏覽..."), width=80, command=self.browse_pt_dir).grid(
            row=0, column=2, padx=4, pady=3
        )

        row = 1
        for part in FLASH_ORDER:
            self.create_file_row(
                file_frame, T("{p}.img (選填):", p=part), self.img_paths[part], [("Image", "*.img")], row,
                flash_part=part,
            )
            row += 1
        self.create_file_row(
            file_frame, T("ROM 刷機包 (.zip):"), self.rom_path,
            [("ROM", "*.zip"), ("payload.bin", "*.bin"), ("All", "*.*")], row,
        )
        row += 1
        self.rom_hint = ctk.CTkLabel(file_frame, text="", anchor="w", text_color=C_MUTED)
        self.rom_hint.grid(row=row, column=1, columnspan=3, padx=5, sticky="w")
        row += 1
        self.create_file_row(
            file_frame, T("Magisk / KSU (.zip/.apk):"), self.addon_path, [("Root / Addon", "*.zip *.apk")], row,
            extra=(T("⬇️ 自動下載"), self.download_root_tool),
        )
        row += 1
        self.create_file_row(
            file_frame, T("修補後鏡像 (*_patched.img):"), self.patched_boot_path, [("Patched Image", "*.img")], row,
            flash_part=lambda: self.root_partition.get(),
        )
        row += 1

        ctk.CTkLabel(file_frame, text=T("Root 目標分割區:"), width=175, anchor="w").grid(
            row=row, column=0, padx=(12, 5), pady=(4, 8), sticky="w"
        )
        part_box = ctk.CTkFrame(file_frame, fg_color="transparent")
        part_box.grid(row=row, column=1, columnspan=3, padx=5, pady=(4, 8), sticky="ew")
        ctk.CTkSegmentedButton(part_box, values=ROOT_PARTITIONS, variable=self.root_partition,
                               command=self.mark_root_part_manual).pack(side="left")
        ctk.CTkLabel(
            part_box,
            text=T("  ← 6a/6b/6c 使用。Android 13 以後出廠的機型 (如 Pixel 7 之後) 多為 init_boot"),
            text_color=C_MUTED,
        ).pack(side="left")

        self.apply_files_open()
        af = ctk.CTkFrame(top)
        af.grid(row=4, column=0, padx=8, pady=6, sticky="ew")
        af.grid_columnconfigure((0, 1, 2), weight=1, uniform="col")

        self.step_heads = {}
        t1 = T("【步驟 1：Fastboot 模式 (多數機型為 電源鍵 + 音量減)】")
        self.step_heads[1] = (self.section_label(af, t1, 0), t1)
        self.btn_flash_img = self._btn(af, T("⚡ 1. 刷入前置鏡像 (有選的都刷)"), self.flash_images, "#E07A5F", "#C86448", 1, 0)
        self._btn(af, T("🔄 2. Fastboot 重啟進 Recovery"), self.reboot_recovery, "#E07A5F", "#C86448", 1, 1)
        self._btn(af, T("🔄 Fastboot 重啟進系統"), self.fastboot_reboot_system, "#6C757D", "#5A6268", 1, 2)

        t2 = T("【步驟 2：Recovery 刷入主系統 (視 ROM 說明先 Format Data，再選 Apply Update → Apply from ADB)】")
        self.step_heads[2] = (self.section_label(af, t2, 2, columnspan=2), t2)
        self._btn(af, T("❓ Sideload 說明"), self.show_sideload_guide, "#6C757D", "#5A6268", 2, 2, height=26)
        self.btn_sideload = self._btn(af, T("🚀 3. 開始 ADB Sideload 刷入 ROM"), self.sideload_rom, "#2A9D8F", "#21867A", 3, 0, colspan=3, height=34)
        self.sideload_hint = ctk.CTkLabel(af, text="", anchor="w", justify="left", text_color=C_MUTED)
        self.sideload_hint.grid(row=4, column=0, columnspan=3, padx=15, pady=(0, 2), sticky="ew")
        self.auto_wrap(self.sideload_hint)

        t3 = T("【步驟 3：Recovery Sideload 選刷 Magisk / KernelSU 與重啟控制】")
        self.step_heads[3] = (self.section_label(af, t3, 5), t3)
        self._btn(af, T("🔄 4a. 重啟至 Recovery (切換槽位)"), self.adb_reboot_recovery, "#6C757D", "#5A6268", 6, 0)
        self.btn_sideload_addon = self._btn(af, T("🧩 4b. Sideload 刷入 Magisk / KSU"), self.sideload_addon, "#D97706", "#B45309", 6, 1)
        self._btn(af, T("🎉 5. 重啟進入系統 (Reboot System)"), self.adb_reboot_system, "#10B981", "#059669", 6, 2)

        self.section_label(af, T("【步驟 4：進階 Root - 從 ROM 提取鏡像 → 手機 App 修補 → 刷入修補檔】"), 7)
        self.btn_extract_boot = self._btn(af, T("📦 6a. 從 ROM 提取鏡像"), self.extract_boot_from_rom, "#0284C7", "#0369A1", 8, 0)
        self._btn(af, T("📲 6b. 推送鏡像至手機修補"), self.push_boot_to_phone, "#0284C7", "#0369A1", 8, 1)
        self.btn_flash_patched = self._btn(af, T("🔥 6c. 拉回/刷入修補檔"), self.pull_and_flash_patched_boot, "#DC2626", "#B91C1C", 8, 2)
        self.btn_rescue = self._btn(af, T("🛟 7. 救援：刷回原廠鏡像"), self.rescue_boot, "#B45309", "#92400E", 9, 0,
                                    tip=T("刷了 Root 一直重開時：把 6b 記下的原廠（沒修補）鏡像，或最近一次備份，刷回去"))
        self._btn(af, T("📖 一直重開怎麼辦"), self.show_bootloop_help, "#6C757D", "#5A6268", 9, 1, height=26)
        self._btn(af, T("🔓 刷入 vbmeta（關閉驗證）"), self.flash_vbmeta_disabled, "#6C757D", "#5A6268", 9, 2, height=26,
                  tip=T("刷了修改過的 boot 卻一直重開，有些機型要關閉 vbmeta 驗證才能開機"))
        ctk.CTkFrame(af, fg_color="transparent", height=4).grid(row=10, column=0)

    def build_tools_tab(self, tab):
        box = self.tools_scroll = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        box.grid(row=0, column=0, sticky="nsew")
        box.grid_columnconfigure(0, weight=1)

        # 備份與還原
        bk = ctk.CTkFrame(box)
        bk.grid(row=0, column=0, padx=8, pady=4, sticky="ew")
        bk.grid_columnconfigure((0, 1, 2), weight=1, uniform="c")
        bk_h = self.section_label(bk, T("💾 分割區備份 / 還原（備份需 Root 或在 Recovery；還原在 Fastboot）"), 0)
        chk = ctk.CTkFrame(bk, fg_color="transparent")
        chk.grid(row=1, column=0, columnspan=3, padx=12, sticky="w")
        for p in BACKUP_PARTS:
            ctk.CTkCheckBox(chk, text=p, variable=self.backup_vars[p], width=90).pack(side="left", padx=4, pady=2)
        self.btn_backup = self._btn(bk, T("💾 備份勾選的分割區"), self.backup_partitions, "#0D9488", "#0F766E", 2, 0, tip=T("把勾選的分割區從手機讀出存到電腦（需 Root 開機進系統，或在 Recovery）"))
        self.btn_restore = self._btn(bk, T("♻️ 從備份還原"), self.restore_backup, "#DC2626", "#B91C1C", 2, 1, tip=T("把之前備份的分割區刷回手機目前的槽位（需 Fastboot 模式）"))
        self._btn(bk, T("📂 開啟備份資料夾"), lambda: self.open_dir("backups"), "#6C757D", "#5A6268", 2, 2, tip=T("開啟電腦上存放備份檔的資料夾"))
        self._btn(bk, T("🛡️ 備份基頻／IMEI"), self.backup_imei, "#0369A1", "#075985", 3, 0, colspan=3,
                  tip=T("把基頻與 IMEI 相關分割區（modemst、fsg、persist、efs、nvram…）存到電腦。刷壞時 IMEI 消失，可以用「從備份還原」刷回"))
        ctk.CTkFrame(bk, fg_color="transparent", height=4).grid(row=4, column=0)
        self.make_collapsible(bk, bk_h, "backup")

        # 槽位
        sl = ctk.CTkFrame(box)
        sl.grid(row=1, column=0, padx=8, pady=4, sticky="ew")
        sl.grid_columnconfigure((0, 1, 2), weight=1, uniform="c")
        self.slot_title = self.section_label(sl, T("🔀 槽位管理（需 Fastboot 模式）"), 0)
        self._btn(sl, T("切換到 A 槽"), lambda: self.set_slot("a"), "#3B82F6", "#2563EB", 1, 0, tip=T("把開機槽位設為 A，下次開機從 A 槽啟動（需 Fastboot 模式）"))
        self._btn(sl, T("切換到 B 槽"), lambda: self.set_slot("b"), "#3B82F6", "#2563EB", 1, 1, tip=T("把開機槽位設為 B，下次開機從 B 槽啟動（需 Fastboot 模式）"))
        self._btn(sl, T("切換到另一槽"), lambda: self.set_slot("other"), "#6366F1", "#4F46E5", 1, 2, tip=T("切到目前沒在用的那個槽位，常用於刷壞後退回舊系統（需 Fastboot 模式）"))
        ctk.CTkFrame(sl, fg_color="transparent", height=4).grid(row=2, column=0)
        self.make_collapsible(sl, self.slot_title, "slot")

        # 重新啟動
        rb = ctk.CTkFrame(box)
        rb.grid(row=2, column=0, padx=8, pady=4, sticky="ew")
        rb.grid_columnconfigure((0, 1, 2, 3), weight=1, uniform="c")
        rb_h = self.section_label(rb, T("🔁 重新啟動到…（自動依目前模式使用 adb 或 fastboot）"), 0, columnspan=4)
        self._btn(rb, T("系統"), lambda: self.reboot_to("system"), "#10B981", "#059669", 1, 0, tip=T("重新開機進入 Android 系統（任何模式都可用）"))
        self._btn(rb, "Bootloader", lambda: self.reboot_to("bootloader"), "#6C757D", "#5A6268", 1, 1, tip=T("重啟到 Bootloader（Fastboot 模式），刷鏡像、解鎖、切槽位用"))
        self._btn(rb, "Recovery", lambda: self.reboot_to("recovery"), "#6C757D", "#5A6268", 1, 2, tip=T("重啟到 Recovery，Sideload 刷 ROM 或 Magisk 用"))
        self._btn(rb, "Fastbootd", lambda: self.reboot_to("fastboot"), "#6C757D", "#5A6268", 1, 3, tip=T("重啟到 Fastbootd（使用者空間 Fastboot），刷 system / vendor 等動態分割區用"))
        ctk.CTkFrame(rb, fg_color="transparent", height=4).grid(row=2, column=0)
        self.make_collapsible(rb, rb_h, "reboot")

        # 螢幕與日誌
        sc = ctk.CTkFrame(box)
        sc.grid(row=3, column=0, padx=8, pady=4, sticky="ew")
        sc.grid_columnconfigure((0, 1, 2, 3), weight=1, uniform="c")
        sc_h = self.section_label(sc, T("📸 螢幕擷取與系統日誌（需開機進系統並開啟 USB 偵錯）"), 0, columnspan=4)
        self._btn(sc, T("📸 截圖"), self.take_screenshot, "#0284C7", "#0369A1", 1, 0, tip=T("擷取手機目前畫面存到電腦（需開機進系統）"))
        self.btn_record = self._btn(sc, T("⏺ 開始錄影"), self.toggle_record, "#DB2777", "#BE185D", 1, 1, tip=T("錄製手機畫面，再按一次停止並存到電腦（需開機進系統）"))
        self.btn_record._keep_enabled = True  # 錄影中要能按「停止錄影」
        self._btn(sc, T("📂 開啟截圖資料夾"), lambda: self.open_dir("screenshots"), "#6C757D", "#5A6268", 1, 2, tip=T("開啟電腦上存放截圖與錄影的資料夾"))
        self._btn(sc, T("📜 Logcat 檢視器"), self.open_logcat, "#7C3AED", "#6D28D9", 1, 3, tip=T("即時查看手機系統日誌，可篩選、暫停、存檔（系統或 Recovery 模式）"))
        ctk.CTkFrame(sc, fg_color="transparent", height=4).grid(row=2, column=0)
        self.make_collapsible(sc, sc_h, "screen")

        # 檢查
        ck = ctk.CTkFrame(box)
        ck.grid(row=4, column=0, padx=8, pady=4, sticky="ew")
        ck.grid_columnconfigure((0, 1), weight=1, uniform="c")
        ck_h = self.section_label(ck, T("🔍 連線檢查"), 0, columnspan=2)
        self._btn(ck, T("🔍 檢查 Fastboot 連線"), self.check_fastboot, "#3B8ED0", None, 1, 0, tip=T("列出 Fastboot 模式下偵測到的手機"))
        self._btn(ck, T("🔍 檢查 ADB 連線與版本"), self.check_adb, "#3B8ED0", None, 1, 1, tip=T("列出 ADB 偵測到的手機與 ADB 版本"))
        self._btn(ck, T("🧾 匯出診斷報告"), self.export_diagnostics, "#475569", "#334155", 2, 1,
                  tip=T("把程式版本、系統、裝置資訊、偵測紀錄、刷機紀錄與日誌打包成 zip，回報問題時傳給開發者"))
        self._btn(ck, T("🗒 刷機紀錄"), self.show_history, "#475569", "#334155", 2, 0,
                  tip=T("每次刷鏡像、Sideload、一鍵流程、解鎖、切槽位、還原的時間、機型、檔案與成功或失敗"))
        self._btn(ck, T("📤 匯出設定"), self.export_settings, "#475569", "#334155", 3, 0,
                  tip=T("把視窗大小、無線 IP 紀錄、App 名稱與分類、指令歷史、刷機紀錄打包成一個檔案，換電腦或重灌後可匯入"))
        self._btn(ck, T("📥 匯入設定"), self.import_settings, "#475569", "#334155", 3, 1,
                  tip=T("從匯出的設定檔還原，完成後重新啟動程式"))
        self._btn(ck, T("📂 開啟錯誤日誌"), self.open_error_log, "#475569", "#334155", 4, 0, colspan=2,
                  tip=T("程式內部被略過或沒被抓到的錯誤都記在 logs/flasher_error.log，刷機失敗找原因時可以看這裡（匯出診斷報告也會附上）"))
        ctk.CTkFrame(ck, fg_color="transparent", height=4).grid(row=5, column=0)
        self.make_collapsible(ck, ck_h, "check")

        # 無線 ADB：用 IP 連線
        wf = ctk.CTkFrame(box)
        wf.grid(row=5, column=0, padx=8, pady=4, sticky="ew")
        wf.grid_columnconfigure((0, 1), weight=1, uniform="w")
        wf_h = self.section_label(wf, T("📶 無線 ADB（用 IP 連線）"), 0, columnspan=2)
        row1 = ctk.CTkFrame(wf, fg_color="transparent")
        row1.grid(row=1, column=0, columnspan=2, padx=8, pady=3, sticky="ew")
        row1.grid_columnconfigure(0, weight=1)
        hosts = [h for h in (self.settings.get("wifi_hosts") or []) if isinstance(h, str)]
        self.wifi_host = ctk.CTkComboBox(row1, values=hosts or [""], height=30)
        self.wifi_host.set(self.settings.get("wifi_last") or (hosts[0] if hosts else ""))
        self.wifi_host.grid(row=0, column=0, sticky="ew")
        self.wifi_host._entry.bind("<Return>", lambda _e: self.wifi_connect())
        Tooltip(self.wifi_host, T("輸入手機的 IP（可加 :埠號，沒寫預設 5555），按 Enter 或「連線」。下拉可選之前連過的 IP"))
        b = ctk.CTkButton(row1, text=T("🔗 連線"), width=80, height=30, fg_color="#0EA5E9", hover_color="#0284C7",
                          command=self.wifi_connect)
        b.grid(row=0, column=1, padx=(6, 0))
        Tooltip(b, T("用 adb connect 連到這個 IP（手機和電腦要在同一個 Wi-Fi）"))
        b = ctk.CTkButton(row1, text=T("⛔ 中斷"), width=74, height=30, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                          command=self.wifi_disconnect)
        b.grid(row=0, column=2, padx=(6, 0))
        Tooltip(b, T("中斷這個 IP 的無線連線（欄位空白時中斷全部）"))
        self._btn(wf, T("📡 用 USB 開啟無線並連線"), self.wifi_enable_from_usb, "#0891B2", "#0E7490", 2, 0,
                  tip=T("手機先用 USB 連著（系統 ADB 模式）：自動抓手機 IP、開啟 5555 埠並連線，之後就能拔掉 USB 線"))
        self._btn(wf, T("📷 QR code 配對（Android 11+）"), self.wifi_qr_pair, "#7C3AED", "#6D28D9", 2, 1,
                  tip=T("不用 USB 線也不用打字：電腦顯示 QR code，手機在「無線偵錯 → 使用 QR code 配對裝置」掃描，自動配對並連線"))
        self._btn(wf, T("🔐 配對碼配對（Android 11+）"), self.wifi_pair, "#6366F1", "#4F46E5", 3, 0,
                  tip=T("不用 USB 線：在手機「開發人員選項 → 無線偵錯 → 使用配對碼配對裝置」，輸入畫面上的 IP:埠號與 6 位數配對碼"))
        self._btn(wf, T("📱 安裝手機版 App 到這支手機"), self.install_mobile_app, "#2563EB", "#1D4ED8", 7, 0, colspan=2,
                  tip=T("從 GitHub 下載最新的「刷機小幫手 手機版」APK，透過 USB／無線直接安裝到目前連線的手機"))
        self.btn_wifi_scan = self._btn(
            wf, T("🔍 自動搜尋區網內的手機"), self.wifi_scan, "#0F766E", "#115E59", 3, 1,
            tip=T("用 mDNS 找出開著「無線偵錯」的手機，並掃描同網段開著 5555 埠的手機，找到後點一下就連線"))
        self.wifi_results = ctk.CTkFrame(wf, fg_color="transparent", height=1)  # 空的 CTkFrame 預設 200 高，會留一大塊空白
        self.wifi_results.grid(row=4, column=0, columnspan=2, padx=8, pady=(0, 2), sticky="ew")
        self.wifi_results.grid_columnconfigure(0, weight=1)
        opts = ctk.CTkFrame(wf, fg_color="transparent")
        opts.grid(row=5, column=0, columnspan=2, padx=4, pady=(4, 2), sticky="w")
        self.wifi_auto = ctk.BooleanVar(value=bool(self.settings.get("wifi_auto", False)))
        ctk.CTkCheckBox(opts, text=T("開啟程式時自動重新連線上次的 IP"), variable=self.wifi_auto,
                        command=lambda: (self.settings.__setitem__("wifi_auto", self.wifi_auto.get()), self.save_settings())
                        ).pack(side="left", padx=8)
        self.wifi_keep = ctk.BooleanVar(value=bool(self.settings.get("wifi_keep", True)))
        cb = ctk.CTkCheckBox(opts, text=T("斷線時自動重連"), variable=self.wifi_keep,
                             command=lambda: (self.settings.__setitem__("wifi_keep", self.wifi_keep.get()), self.save_settings()))
        cb.pack(side="left", padx=8)
        Tooltip(cb, T("無線連線中斷（手機螢幕關閉、Wi-Fi 短暫斷線）時，每 10 秒自動重新連線，直到按「⛔ 中斷」為止"))
        ctk.CTkFrame(wf, fg_color="transparent", height=4).grid(row=8, column=0)
        self.wifi_section = wf
        self.make_collapsible(wf, wf_h, "wifi")

        # 進階工具
        ad = ctk.CTkFrame(box)
        ad.grid(row=6, column=0, padx=8, pady=4, sticky="ew")
        ad.grid_columnconfigure((0, 1), weight=1, uniform="a")
        ad_h = self.section_label(ad, T("🧪 進階工具"), 0, columnspan=2)
        self._btn(ad, T("🔍 驗證分割區（比對鏡像）"), self.verify_partition, "#0EA5E9", "#0284C7", 1, 0,
                  tip=T("刷完開機後，比對手機上的分割區跟電腦上的鏡像是否完全相同，確認真的寫進去了（需 Root）"))
        self._btn(ad, T("📤 從 OTA 提取鏡像（含增量包）"), self.extract_ota, "#9333EA", "#7E22CE", 1, 1,
                  tip=T("從 OTA 更新包或 payload.bin 提取 boot 等鏡像；增量包需要提供更新前的舊版鏡像，完成後自動用 SHA-256 驗證"))
        self._btn(ad, T("🗄 備份 App 資料"), lambda: self.backup_app_data(), "#0D9488", "#0F766E", 2, 0,
                  tip=T("把「App 管理」選取的 App 資料打包存到電腦（需 Root），換機或刷機後可以還原"))
        self._btn(ad, T("♻️ 還原 App 資料"), self.restore_app_data, "#F59E0B", "#D97706", 2, 1,
                  tip=T("把之前備份的 App 資料寫回手機（需 Root，App 要先安裝好）"))
        self._btn(ad, T("📱 多支手機同時操作"), self.open_multi_device, "#2563EB", "#1D4ED8", 3, 0, colspan=2,
                  tip=T("同時接多支手機時，勾選後一起安裝 APK、刷入同一個鏡像或重開機"))
        ctk.CTkFrame(ad, fg_color="transparent", height=4).grid(row=4, column=0)
        self.make_collapsible(ad, ad_h, "advanced")

        # USB 驅動（平常用不到，預設收起）
        dv = ctk.CTkFrame(box)
        dv.grid(row=7, column=0, padx=8, pady=4, sticky="ew")
        dv.grid_columnconfigure((0, 1), weight=1, uniform="d")
        dv_h = self.section_label(dv, T("🔌 USB 驅動（偵測不到手機時才需要）"), 0, columnspan=2)
        self._btn(dv, T("🔌 檢查 / 安裝 USB 驅動（偵測不到手機時）"), self.check_usb_driver, "#7C3AED", None, 1, 0, colspan=2, tip=T("檢查 Windows 是否缺少手機的 USB 驅動，缺的話協助下載安裝"))
        self._btn(dv, T("🔄 重新掃描裝置 / 從 Windows Update 找驅動"), self.rescan_usb_devices, "#6D28D9", None, 2, 0, colspan=2, tip=T("重新掃描 USB 裝置，並嘗試從 Windows Update 自動找驅動"))
        self._btn(dv, T("📦 安裝小米驅動（xiaomi_usb_driver.rar）/ 其他品牌選資料夾"), self.install_driver_folder, "#5B21B6", None, 3, 0, colspan=2, tip=T("安裝小米驅動，或選擇其他品牌的驅動資料夾手動安裝"))
        ctk.CTkFrame(dv, fg_color="transparent", height=4).grid(row=4, column=0)
        self.make_collapsible(dv, dv_h, "driver", default_open=False)

        # Bootloader 解鎖（危險操作，預設收起，標題用紅字）
        ul = ctk.CTkFrame(box)
        ul.grid(row=8, column=0, padx=8, pady=4, sticky="ew")
        ul.grid_columnconfigure((0, 1), weight=1, uniform="u")
        ul_h = self.section_label(ul, T("🔓 Bootloader 解鎖（會清除手機所有資料）"), 0, columnspan=2)
        ul_h.configure(text_color="#EF4444")
        self.btn_unlock_bl = self._btn(ul, T("🔓 解鎖 Bootloader"), self.unlock_bootloader, "#DC2626", "#B91C1C", 1, 0, tip=T("解鎖 Bootloader：會清除手機所有資料（需 Fastboot 模式，會再次確認）"))
        self._btn(ul, T("📖 解鎖前須知"), self.show_unlock_guide, "#6C757D", "#5A6268", 1, 1, tip=T("解鎖前要先在手機上開啟的設定與注意事項"))
        self._btn(ul, T("🟠 小米 / Redmi / POCO 解鎖助手"), self.show_xiaomi_assistant, "#EA580C", "#C2410C", 2, 0, colspan=2, tip=T("小米 / Redmi / POCO 官方解鎖流程的步驟說明與工具"))
        ctk.CTkFrame(ul, fg_color="transparent", height=4).grid(row=3, column=0)
        self.make_collapsible(ul, ul_h, "unlock", default_open=False)

    # ------------------------------------------------------------------ 進階工具
    def _partition_path(self, part):
        """找出分割區的區塊裝置路徑（含目前槽位）；需要 Root"""
        suffix = (self.run_capture(self.adb("shell", "getprop", "ro.boot.slot_suffix"), timeout=15).stdout or "").strip()
        names = [part] if part.endswith(("_a", "_b")) else [part + suffix, part] if suffix else [part]
        for n in names:
            for d in ("/dev/block/by-name", "/dev/block/bootdevice/by-name"):
                p = f"{d}/{n}"
                out = (self.run_capture(self.adb("shell", f"su -c 'ls {p}'"), timeout=15).stdout or "").strip()
                if out == p:
                    return p
        return None

    def has_root(self):
        out = self.run_capture(self.adb("shell", "su -c id"), timeout=20).stdout or ""
        return "uid=0" in out

    def verify_partition(self):
        """刷完後比對：手機上分割區的內容跟電腦上的鏡像是否一模一樣（需開機進系統並 Root）"""
        if not self.require_mode(("adb",), T("驗證分割區")):
            return
        path = filedialog.askopenfilename(title=T("選擇要比對的鏡像（剛刷進去的 .img）"), initialdir=get_exe_dir(),
                                          filetypes=[("Image", "*.img"), ("All", "*.*")])
        if not path:
            return
        guess = re.sub(r"(_patched.*|-patched.*|magisk_patched.*)$", "", os.path.splitext(os.path.basename(path))[0])
        guess = "boot" if guess.startswith("magisk") else guess
        part = (ask_text(self, T("驗證分割區"), T("要比對哪個分割區？（例如 boot、init_boot，會自動加上目前槽位）"), guess) or "").strip()
        if not part:
            return

        def task():
            try:
                with self.busy():
                    self.tlog(T("\n=== 🔍 驗證分割區 {p} ===", p=part))
                    with open(path, "rb") as f:
                        if f.read(4) == b"\x3a\xff\x26\xed":
                            self.tlog(T("⚠️ 這是 sparse 格式的鏡像，內容跟分割區上的不會逐位元相同，無法用這個方式比對"))
                            return
                    if not self.has_root():
                        self.tlog(T("❌ 需要 Root：請在 Magisk／KernelSU 允許「Shell」的 Root 請求"))
                        return
                    dev = self._partition_path(part)
                    if not dev:
                        self.tlog(T("❌ 手機上找不到 {p} 分割區", p=part))
                        return
                    size = os.path.getsize(path)
                    self.tprogress(10, T("驗證分割區"))
                    local = file_sha256(path)
                    out = self.run_capture(self.adb("shell", f"su -c 'head -c {size} {dev} | sha256sum'"), timeout=600).stdout or ""
                    remote = (out.split() or [""])[0].lower()
                    self.tlog(T("電腦上的鏡像：{h}", h=local))
                    self.tlog(T("手機上 {d}：{h}", d=dev, h=remote or "?"))
                    if remote == local:
                        self.tprogress(100, T("✅ 驗證通過"))
                        self.tlog(T("✅ 完全相同：{p} 已正確寫入", p=os.path.basename(path)))
                    else:
                        self.tprogress(100, T("❌ 驗證失敗"))
                        self.tlog(T("❌ 不相同：手機上的 {d} 跟這個鏡像內容不一樣（可能刷到另一個槽位、刷入失敗，或手機已被修改）", d=dev))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 驗證失敗：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    # ---- App 資料備份／還原（需 Root）
    def backup_app_data(self, pkgs=None):
        pkgs = pkgs or self.selected_packages()
        if not pkgs:
            messagebox.showinfo(T("備份 App 資料"), T("請先在「App 管理」清單選取 App（可按住 Ctrl / Shift 多選）。"))
            return
        if not self.require_mode(("adb",), T("備份 App 資料")):
            return
        folder = os.path.join(get_exe_dir(), "app_data_backups")
        os.makedirs(folder, exist_ok=True)

        def task():
            with self.busy():
                if not self.has_root():
                    self.tlog(T("❌ 備份 App 資料需要 Root：請在 Magisk／KernelSU 允許「Shell」的 Root 請求"))
                    return
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                ok = 0
                for i, pkg in enumerate(pkgs):
                    self.tprogress(int(i * 100 / len(pkgs)), T("備份 App 資料"))
                    dest = os.path.join(folder, f"{pkg}_{stamp}.tar.gz")
                    self.run_capture(self.adb("shell", "am", "force-stop", pkg), timeout=20)
                    dirs = f"/data/data/{pkg} /data/user_de/0/{pkg} /sdcard/Android/data/{pkg}"
                    cmd = (f"cd / && L=; for d in {dirs}; do [ -d $d ] && L=\"$L ${{d#/}}\"; done; "
                           f"[ -n \"$L\" ] && tar -czf - --exclude=*/cache --exclude=*/code_cache $L 2>/dev/null")
                    try:
                        with open(dest, "wb") as out:
                            r = subprocess.run(self.adb("exec-out", f"su -c '{cmd}'"), stdout=out, stderr=subprocess.PIPE,
                                               timeout=1800, **self.popen_kwargs())
                        sz = os.path.getsize(dest)
                        if sz < 100:
                            os.remove(dest)
                            self.tlog(T("❌ {p}：沒有讀到資料（{e}）", p=self.app_display_name(pkg), e=(r.stderr or b"").decode("utf-8", "replace").strip()))
                            continue
                        ok += 1
                        self.tlog(T("✅ {p} → {f}（{s}）", p=self.app_display_name(pkg), f=os.path.basename(dest), s=human_size(sz)))
                    except Exception as e:
                        log_exc()
                        self.tlog(T("❌ {p}：{e}", p=self.app_display_name(pkg), e=e))
                self.tprogress(100, T("✅ 備份完成"))
                self.tlog(T("🗄 App 資料備份完成：成功 {o} / 共 {n}，資料夾：{f}", o=ok, n=len(pkgs), f=folder))
                self.tlog(T("💡 還原前要先裝好同一個 App（可用「💾 備份所選 APK」一起備份 APK）"))
                if ok:
                    open_path(folder)

        threading.Thread(target=task, daemon=True).start()

    def restore_app_data(self):
        if not self.require_mode(("adb",), T("還原 App 資料")):
            return
        files = filedialog.askopenfilenames(title=T("選擇 App 資料備份（.tar.gz）"),
                                            initialdir=os.path.join(get_exe_dir(), "app_data_backups"),
                                            filetypes=[(T("App 資料備份"), "*.tar.gz")])
        if not files:
            return
        items = []
        for f in files:
            m = re.match(r"(.+?)_\d{8}_\d{6}\.tar\.gz$", os.path.basename(f))
            if m:
                items.append((m.group(1), f))
        if not items:
            messagebox.showwarning(T("還原 App 資料"), T("檔名看不出是哪個 App（應該是 套件名稱_日期_時間.tar.gz）"))
            return
        names = "\n".join(f"  • {self.app_display_name(p)}" for p, _f in items)
        if not messagebox.askyesno(T("還原 App 資料"), T("即將用備份覆蓋以下 App 目前的資料：\n\n{n}\n\n確定要還原嗎？", n=names)):
            return

        def task():
            with self.busy():
                if not self.has_root():
                    self.tlog(T("❌ 還原 App 資料需要 Root：請在 Magisk／KernelSU 允許「Shell」的 Root 請求"))
                    return
                ok = 0
                for i, (pkg, f) in enumerate(items):
                    self.tprogress(int(i * 100 / len(items)), T("還原 App 資料"))
                    name = self.app_display_name(pkg)
                    if "package:" not in (self.run_capture(self.adb("shell", "pm", "path", pkg), timeout=20).stdout or ""):
                        self.tlog(T("⏭️ {p}：手機上沒有安裝這個 App，請先安裝再還原", p=name))
                        continue
                    remote = f"/data/local/tmp/flasher_restore_{pkg}.tar.gz"
                    r = self.run_capture(self.adb("push", f, remote), timeout=1800)
                    if r.returncode != 0:
                        self.tlog(T("❌ {p}：推送失敗 {e}", p=name, e=self.proc_output(r)))
                        continue
                    script = (f"am force-stop {pkg}; tar -xzf {remote} -C / && "
                              f"u=$(stat -c %u /data/data/{pkg}) && chown -R $u:$u /data/data/{pkg} && "
                              f"( [ -d /data/user_de/0/{pkg} ] && chown -R $u:$u /data/user_de/0/{pkg}; true ) && "
                              f"restorecon -RF /data/data/{pkg} /data/user_de/0/{pkg} 2>/dev/null; rm -f {remote}; echo FLASHER_OK")
                    out = self.run_capture(self.adb("shell", f"su -c '{script}'"), timeout=600).stdout or ""
                    if "FLASHER_OK" in out:
                        ok += 1
                        self.tlog(T("✅ 已還原 {p}", p=name))
                    else:
                        self.tlog(T("❌ 還原 {p} 失敗：{e}", p=name, e=out.strip()[-300:]))
                self.tprogress(100, T("✅ 還原完成"))
                self.tlog(T("♻️ App 資料還原完成：成功 {o} / 共 {n}", o=ok, n=len(items)))

        threading.Thread(target=task, daemon=True).start()

    # ---- 從 OTA（含增量包）提取鏡像
    def extract_ota(self):
        path = filedialog.askopenfilename(title=T("選擇 OTA 更新包（.zip）或 payload.bin"), initialdir=get_exe_dir(),
                                          filetypes=[("OTA / payload", "*.zip *.bin"), ("All", "*.*")])
        if not path:
            return
        try:
            f, base, length = open_payload(path)
            with f:
                pl = parse_payload(f, base, length)
        except Exception as e:
            log_exc()
            messagebox.showerror(T("從 OTA 提取鏡像"), str(e))
            return
        parts = pl["parts"]
        opts = []
        for p in parts:
            tag = T("增量") if p["incremental"] else T("完整")
            if p["unsupported"]:
                tag += " ⚠️ " + T("不支援：{k}", k="、".join(p["unsupported"]))
            opts.append((p["name"], f"{human_size(p['size'])} · {tag}"))
        idx = self._ask_choice(T("從 OTA 提取鏡像"), T("要提取哪個分割區？（增量包需要提供更新前的舊版鏡像）"), opts)
        if idx is None:
            return
        part = parts[idx]
        if part["unsupported"]:
            messagebox.showwarning(T("從 OTA 提取鏡像"), T("{p} 用到目前不支援的增量格式：{k}", p=part["name"], k="、".join(part["unsupported"])))
            return
        old = None
        if part["incremental"]:
            messagebox.showinfo(T("從 OTA 提取鏡像"), T("{p} 是增量更新：接下來請選擇「更新前」手機上的 {p}.img（例如之前備份的，或舊版完整包提取的）。", p=part["name"]))
            old = filedialog.askopenfilename(title=T("選擇更新前的 {p}.img", p=part["name"]), initialdir=os.path.join(get_exe_dir(), "backups"),
                                             filetypes=[("Image", "*.img"), ("All", "*.*")])
            if not old:
                return
        folder = os.path.join(get_exe_dir(), "extracted")
        os.makedirs(folder, exist_ok=True)
        out = os.path.join(folder, f"{part['name']}.img")

        def task():
            try:
                with self.busy():
                    self.tlog(T("\n=== 📤 從 OTA 提取 {p} ===", p=part["name"]))
                    tr = ProgressTracker(part["size"] or 1)

                    def prog(done, total):
                        tr.update(done)
                        self.tprogress(int(done * 100 / max(total, 1)), T("提取 {p}", p=part["name"]), tr)

                    payload_extract(path, part["name"], out, old, prog)
                    tr.finish()
                    self.tprogress(100, T("✅ 提取完成"), tr)
                    self.tlog(T("✅ {p}.img 已提取並通過 SHA-256 驗證：{f}", p=part["name"], f=out))
                    if part["name"] in ("boot", "init_boot") and part["name"] in self.img_paths:
                        self.ui(self.img_paths[part["name"]].set, out)
                        self.tlog(T("📌 已填入「{p}」欄位", p=part["name"]))
                    open_path(folder)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 提取失敗：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    # ---- 多支手機同時操作
    def open_multi_device(self):
        MultiDeviceWindow(self)

    def build_apps_tab(self, tab):
        tab.grid_rowconfigure(0, weight=0)
        tab.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=0, column=0, padx=8, pady=(4, 4), sticky="ew")
        bar.grid_columnconfigure(3, weight=1)
        ctk.CTkButton(bar, text=T("📥 安裝 APK"), width=110, command=self.choose_and_install_apks,
                      fg_color="#10B981", hover_color="#059669").grid(row=0, column=0, padx=(0, 4))
        ctk.CTkButton(bar, text=T("🔄 重新整理清單"), width=120, command=self.refresh_packages).grid(row=0, column=1, padx=4)
        ctk.CTkCheckBox(bar, text=T("顯示系統 App"), variable=self.show_system_apps,
                        command=self.apply_app_filter).grid(row=0, column=2, padx=8)
        # 不綁 textvariable，否則 CTkEntry 不會顯示提示文字
        ent = ctk.CTkEntry(bar, placeholder_text=T("🔎 搜尋 App 名稱或套件名稱..."))
        ent.grid(row=0, column=3, padx=4, sticky="ew")
        ent.bind("<KeyRelease>", lambda _e: self.app_filter.set(ent.get()))
        self.app_filter.trace_add("write", lambda *_: self.apply_app_filter())
        self.cat_menu = ctk.CTkOptionMenu(
            bar, values=[T("全部分類")], variable=self.cat_filter, width=110, dynamic_resizing=False,
            command=lambda _v: self.apply_app_filter(),
        )
        self.cat_menu.grid(row=0, column=4, padx=4)
        ctk.CTkButton(bar, text=T("🏷 分類"), width=76, command=self.show_category_menu,
                      fg_color="#7C3AED", hover_color="#6D28D9").grid(row=0, column=5, padx=(0, 0))
        self.refresh_cat_menu()

        lf = ctk.CTkFrame(tab)
        lf.grid(row=1, column=0, padx=8, pady=2, sticky="nsew")
        lf.grid_columnconfigure(0, weight=1)
        lf.grid_rowconfigure(0, weight=1)
        self.app_columns = [
            ("label", T("App 名稱"), 150, "w"),
            ("pkg", T("套件名稱"), 170, "w"),
            ("version", T("版本"), 112, "w"),
            ("size", T("APK 大小"), 100, "e"),
            ("installed", T("安裝日期"), 120, "center"),
            ("type", T("類型"), 84, "center"),
            ("cat", T("分類"), 90, "center"),
        ]
        self.app_tree = ttk.Treeview(
            lf, columns=[c[0] for c in self.app_columns], show="tree headings",
            selectmode="extended", style="Flasher.Treeview",
        )
        self.app_tree.column("#0", width=self.icon_px() + 18, minwidth=self.icon_px() + 18, stretch=False, anchor="center")
        for key, title, width, anchor in self.app_columns:
            self.app_tree.heading(key, text=title, command=lambda k=key: self.sort_apps_by(k))
            self.app_tree.column(key, width=width, minwidth=50, anchor=anchor, stretch=key in ("label", "pkg"))
        self.app_tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)
        sb = ctk.CTkScrollbar(lf, command=self.app_tree.yview)
        sb.grid(row=0, column=1, sticky="ns", pady=8)
        self.app_tree.configure(yscrollcommand=sb.set)
        self.app_tree.bind("<<TreeviewSelect>>", self.update_app_count)
        saved_w = self.settings.get("app_col_widths") or {}
        for key, _t, w0, _a in self.app_columns:  # 套用上次拖曳調整的欄寬
            if isinstance(saved_w.get(key), int) and saved_w[key] >= 40:
                # 字放大後，版本、大小、日期這類固定欄至少要有預設寬度，不然會被切掉
                self.app_tree.column(key, width=saved_w[key] if key in ("label", "pkg") else max(saved_w[key], w0))
        self.app_tree.bind("<ButtonRelease-1>", self.save_app_col_widths, add="+")
        self.app_tree.bind("<Button-3>", self.on_app_right_click)
        self.app_tree.bind("<Button-2>", self.on_app_right_click)
        self.app_tree.bind("<Control-c>", self.copy_selected_packages)
        self.app_tree.bind("<Control-a>", lambda _e: (self.app_tree.selection_set(self.app_tree.get_children()), "break")[1])
        self.apply_listbox_theme()

        bottom = ctk.CTkFrame(tab, fg_color="transparent")
        bottom.grid(row=2, column=0, padx=8, pady=(2, 4), sticky="ew")
        bottom.grid_columnconfigure(0, weight=1)
        self.app_count = ctk.CTkLabel(bottom, text=T("按「重新整理清單」載入手機上的 App"), text_color=C_MUTED, anchor="w")
        self.app_count.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(bottom, text=T("🧹 小米精簡"), width=110, command=self.show_debloat,
                      fg_color="#EA580C", hover_color="#C2410C").grid(row=0, column=1, padx=4)
        ctk.CTkButton(bottom, text=T("🗂 整理桌面"), width=110, command=self.arrange_home_screen,
                      fg_color="#7C3AED", hover_color="#6D28D9").grid(row=0, column=2, padx=4)
        ctk.CTkButton(bottom, text=T("💾 備份所選 APK"), width=130, command=self.backup_selected_apps,
                      fg_color="#0284C7", hover_color="#0369A1").grid(row=0, column=3, padx=4)
        ctk.CTkButton(bottom, text=T("🗑 移除所選"), width=110, command=self.uninstall_selected_apps,
                      fg_color="#DC2626", hover_color="#B91C1C").grid(row=0, column=4, padx=(22, 0))  # 跟其他按鈕拉開距離，避免誤按危險的「移除」

    def apply_listbox_theme(self):
        """App 表格 (ttk.Treeview) 跟著深淺色與縮放比例調整"""
        if not (self.__dict__.get("_built_apps") or self.__dict__.get("_built_files")):
            return  # 表格（App 管理、檔案）還沒建立：建立時會自己套用
        dark = ctk.get_appearance_mode() == "Dark"
        try:
            scale = ctk.ScalingTracker.get_widget_scaling(self)
        except Exception:
            log_exc()
            scale = 1.0
        bg, fg = ("#1F2937", "#E5E7EB") if dark else ("#F9FAFB", "#111827")
        head_bg, head_fg = ("#374151", "#F3F4F6") if dark else ("#E5E7EB", "#111827")
        family = "Microsoft JhengHei UI" if IS_WIN else "TkDefaultFont"
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            log_exc(logging.DEBUG)
        style.configure("Flasher.Treeview", background=bg, fieldbackground=bg, foreground=fg,
                        rowheight=int(30 * scale), borderwidth=0, font=(family, round(12 * FONT_SCALES[self.font_size])))
        style.map("Flasher.Treeview", background=[("selected", "#2563EB")], foreground=[("selected", "#FFFFFF")])
        style.configure("Flasher.Treeview.Heading", background=head_bg, foreground=head_fg, relief="flat",
                        font=(family, round(13 * FONT_SCALES[self.font_size]), "bold"), padding=(6, int(6 * scale)))
        style.map("Flasher.Treeview.Heading", background=[("active", "#4B5563" if dark else "#D1D5DB")])
        style.layout("Flasher.Treeview", [("Flasher.Treeview.treearea", {"sticky": "nswe"})])
        if self.__dict__.get("_built_apps"):
            self.app_tree.tag_configure("disabled", foreground="#6B7280" if dark else "#9CA3AF")
            palette = CAT_COLORS_DARK if dark else CAT_COLORS_LIGHT
            for i, col in enumerate(palette):  # 每個分類一種顏色，整列文字依分類上色
                self.app_tree.tag_configure(f"cat{i}", foreground=col)

    def setup_command_bar(self):
        bar = ctk.CTkFrame(self)
        bar.grid(row=6, column=0, padx=20, pady=(0, 12), sticky="ew")
        bar.grid_columnconfigure(1, weight=1)

        mono = ctk.CTkFont(family="Consolas", size=13)
        self.cmd_prompt = ctk.CTkLabel(
            bar, text="❯", width=22, font=ctk.CTkFont(family="Consolas", size=15, weight="bold"),
            text_color=C_ACCENT,
        )
        self.cmd_prompt.grid(row=0, column=0, padx=(10, 2), pady=8)

        self.cmd_entry = ctk.CTkEntry(bar, font=mono, placeholder_text=self._cmd_placeholder())
        self.cmd_entry.grid(row=0, column=1, padx=4, pady=8, sticky="ew")
        self.cmd_entry.bind("<Return>", self.on_cmd_enter)
        self.cmd_entry.bind("<KP_Enter>", self.on_cmd_enter)
        self.cmd_entry.bind("<Up>", self.history_prev)
        self.cmd_entry.bind("<Down>", self.history_next)
        self.cmd_entry.bind("<Tab>", self.on_cmd_tab)
        self.cmd_entry.bind("<Escape>", lambda e: self.cmd_entry.delete(0, "end"))
        self.cmd_entry.bind("<Control-l>", lambda e: (self.clear_log(), "break")[1])
        self.cmd_entry.bind("<Control-c>", self.on_ctrl_c)

        self.quick_menu = ctk.CTkOptionMenu(
            bar, values=QUICK_COMMANDS, command=self.fill_quick_command, width=130, dynamic_resizing=False,
        )
        self.quick_menu.set(T("⚡ 常用指令"))
        self.quick_menu.grid(row=0, column=2, padx=4, pady=8)

        self.btn_cmd_run = ctk.CTkButton(bar, text=T("▶ 執行"), width=70, command=self.on_cmd_enter)
        self.btn_cmd_run.grid(row=0, column=3, padx=4, pady=8)

        self.btn_cmd_stop = ctk.CTkButton(
            bar, text=T("■ 停止"), width=70, fg_color="#7F1D1D", hover_color="#991B1B",
            command=self.stop_processes, state="disabled",
        )
        self.btn_cmd_stop.grid(row=0, column=4, padx=(4, 10), pady=8)
        self.after(200, self.cmd_entry.focus_set)

    def _cmd_placeholder(self):
        if getattr(self, "_narrow", False):
            return T("輸入 adb / fastboot 指令…（Tab 補全）")
        return T("輸入指令，例如 adb devices、fastboot getvar all（help 查看說明，↑↓ 翻歷史，Tab 補全）")

    def update_progress_ui(self, pct, status_prefix=None, tracker=None):
        pct = max(0, min(100, int(pct)))
        self.progress_bar.set(pct / 100.0)
        self.progress_label.configure(text=f"{status_prefix or T('目前進度')}：{pct}%")
        self.active_tracker = tracker
        self._show_stats()

    def _show_stats(self):
        tr = self.active_tracker
        text = tr.line() if tr else ""
        if self.progress_stats.cget("text") != text:
            self.progress_stats.configure(text=text)

    def _tick_stats(self):
        """每秒更新一次已用時間 / 剩餘時間，即使傳輸暫時沒有新進度也會繼續走"""
        if self._closing:
            return
        try:
            tr = self.active_tracker
            if tr is not None and tr.t_end is None:
                self._show_stats()
        finally:
            self.after(1000, self._tick_stats)

    def browse_pt_dir(self):
        path = filedialog.askdirectory(initialdir=self.platform_tools_dir.get())
        if path:
            self.platform_tools_dir.set(path)
            self.auto_detect_files()

    def open_dir(self, sub):
        d = os.path.join(get_exe_dir(), sub)
        os.makedirs(d, exist_ok=True)
        open_path(d)

    # ------------------------------------------------------------------ 主題 / 語言
    # ------------------------------------------------------------------ 日誌區大小
    def _scale(self):
        try:
            return ctk.ScalingTracker.get_widget_scaling(self) or 1.0
        except Exception:
            log_exc()
            return 1.0

    def log_max_height(self):
        """日誌區能加大到多少：上方分頁至少留 TABS_MIN_H"""
        self.update_idletasks()
        tabs_h = self.tabs.winfo_height() / self._scale()
        cur = self.log_box.winfo_height() / self._scale()
        return max(LOG_MIN_H, int(cur + tabs_h - TABS_MIN_H))

    def set_log_height(self, h, save=True):
        if self.log_maximized:
            self.toggle_log_maximize()
        h = int(max(LOG_MIN_H, min(h, self.log_max_height())))
        self.log_height = h
        self.log_box.configure(height=h)
        if save:
            self.save_settings()

    def resize_log(self, delta):
        self.set_log_height(self.log_height + delta)

    def _sash_press(self, event):
        if self.log_maximized:
            self.toggle_log_maximize()
        self._sash_start = (event.y_root, self.log_box.winfo_height() / self._scale(), self.log_max_height())

    def _sash_drag(self, event):
        start = getattr(self, "_sash_start", None)
        if not start:
            return
        y0, h0, hmax = start
        h = int(max(LOG_MIN_H, min(h0 - (event.y_root - y0) / self._scale(), hmax)))
        if h != self.log_height:
            self.log_height = h
            self.log_box.configure(height=h)

    def toggle_log_maximize(self):
        """日誌區最大化：暫時收起上方的分頁，再按一次還原"""
        self.log_maximized = not self.log_maximized
        if self.log_maximized:
            self.tabs.grid_remove()
            self.grid_rowconfigure(2, weight=0)
            self.grid_rowconfigure(5, weight=1)
            self.btn_log_max.configure(text=T("🗗 還原"))
        else:
            self.tabs.grid()
            self.grid_rowconfigure(2, weight=1)
            self.grid_rowconfigure(5, weight=0)
            self.log_box.configure(height=self.log_height)
            self.btn_log_max.configure(text=T("⛶ 最大化"))
        self.log_box.see("end")
        self.settings["log_maximized"] = self.log_maximized
        self.save_settings()
        self.renarrow()

    # ------------------------------------------------------------------ 字體大小
    def change_font_size(self, choice):
        key = {T("小"): "s", T("中"): "m", T("大"): "l"}.get(choice, "m")
        self.font_size = key
        ctk.set_widget_scaling(FONT_SCALES[key])
        self.after(50, self.apply_listbox_theme)
        self.save_settings()

    THEME_ICONS = {"dark": "☀️", "light": "🌙", "system": "🖥"}

    def toggle_theme(self):
        """主題輪流切換：深色 → 淺色 → 跟隨 Windows → 深色"""
        cur = self.settings.get("theme", "dark")
        new = {"dark": "light", "light": "system"}.get(cur, "dark")
        self.settings["theme"] = new
        ctk.set_appearance_mode(new.capitalize())
        self.btn_theme.configure(text=self.THEME_ICONS[new])
        self.log({"dark": T("🎨 主題：深色"), "light": T("🎨 主題：淺色"), "system": T("🎨 主題：跟隨 Windows 設定")}[new])
        self.on_appearance_change()
        self.save_settings()

    def on_appearance_change(self, *_):
        """深淺色改變時（含 Windows 自己切換）更新清單、Logcat 等非 customtkinter 元件的顏色"""
        self.after(50, self.apply_listbox_theme)
        if self.logcat_win is not None:
            try:
                self.logcat_win.apply_theme()
            except Exception:
                log_exc()

    def change_language(self, choice):
        new = "en" if choice == "English" else "zh"
        if new == LANG:
            return
        self.settings["lang"] = new
        globals()["LANG"] = new
        self.save_settings()
        if messagebox.askyesno(T("切換語言"), T("語言設定已儲存，重新啟動後生效。\n要立即重新啟動嗎？")):
            self.restart_app()

    def restart_app(self):
        # 注意：這個類別裡只能有一個 restart_app。曾經後面又定義了一個沒清環境變數的，
        # 蓋掉這個，導致「檢查更新」換檔重啟後，新程序借用舊程序的暫存目錄，
        # 舊程序一結束暫存目錄被刪，就出現 No module named '_socket'。
        env = os.environ.copy()
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # 讓新程序使用自己的暫存目錄
        for k in list(env):
            if k.startswith("_PYI") or k == "_MEIPASS2":
                env.pop(k, None)
        if getattr(sys, "frozen", False):
            cmd = [sys.executable]
        else:
            cmd = [sys.executable, os.path.abspath(__file__)]
        try:
            subprocess.Popen(cmd, env=env, close_fds=True, cwd=get_exe_dir())
        except Exception as e:
            log_exc()
            messagebox.showwarning(T("重新啟動失敗"), T("請手動重新開啟程式。\n{e}", e=e))
        self.on_closing()

    # ------------------------------------------------------------------ 拖放
    def register_drop_targets(self, widget):
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self.on_drop)
        except Exception:
            log_exc()
        for child in widget.winfo_children():
            # 下拉選單 (tk.Menu) 註冊拖放會讓它在 Linux 上被顯示出來，略過
            if isinstance(child, (ctk.CTkToplevel, tk.Toplevel, tk.Menu)):
                continue
            self.register_drop_targets(child)

    def on_drop(self, event):
        try:
            paths = list(self.tk.splitlist(event.data))
        except Exception:
            log_exc()
            paths = [event.data]
        self.after(10, self.handle_dropped_files, paths)
        return getattr(event, "action", "copy")

    DROP_EXTS = (".img", ".zip", ".apk", ".bin", ".xapk", ".apks", ".apkm")

    def expand_dropped(self, paths):
        """資料夾展開成裡面的檔案 (往下最多兩層)；回傳 (檔案清單, 掃描過的資料夾數)"""
        files, folders = [], 0
        for p in paths:
            if os.path.isdir(p):
                folders += 1
                found = []
                for root, dirs, names in os.walk(p):
                    depth = os.path.relpath(root, p).count(os.sep) + (0 if root == p else 1)
                    if depth >= 2:
                        dirs[:] = []
                    for n in sorted(names):
                        if n.lower().endswith(self.DROP_EXTS):
                            found.append(os.path.join(root, n))
                self.log(T("📂 掃描資料夾 {d}：找到 {n} 個可用檔案", d=os.path.basename(p) or p, n=len(found)))
                files += found
            else:
                files.append(p)
        return files, folders

    def assign_image(self, path, results):
        """依檔名、再依檔案內容歸類 .img；回傳是否放進欄位"""
        name = os.path.basename(path)
        kind = classify_image(name)
        by = ""
        if kind is None:
            sniffed, _ = sniff_image(path)
            if sniffed in ("vbmeta",):
                results.append((name, T("vbmeta 不在前置鏡像清單，已略過"), False))
                return False
            if sniffed:
                kind, by = sniffed, T("（依檔案內容判斷）")
                if kind in ("boot", "init_boot") and self.img_paths[kind].get() not in ("", path):
                    results.append((name, T("{k} 欄位已有檔案，無法確定這個是哪一個，請手動放入", k=kind), False))
                    return False
        if kind == "patched":
            self.patched_boot_path.set(path)
            results.append((name, T("→ 修補後鏡像"), True))
            return True
        if kind:
            self.img_paths[kind].set(path)
            results.append((name, f"→ {kind}.img{by}", True))
            return True
        results.append((name, T("無法辨識這是哪個分割區（檔名與內容都看不出來），請手動選擇欄位"), False))
        return False

    def handle_dropped_files(self, paths):
        try:  # 在「📁 檔案」分頁拖進來：上傳到手機目前的資料夾
            if self.tabs.get() == T("📁 檔案") and self.__dict__.get("_built_files"):
                self.fm_upload(list(paths))
                return
        except Exception:
            log_exc()
        paths, folders = self.expand_dropped(paths)
        apks = []
        results = []  # (檔名, 結果說明, 成功與否)
        rom_candidates = []
        for p in paths:
            if not os.path.isfile(p):
                results.append((os.path.basename(p) or p, T("不是檔案，已略過"), False))
                continue
            name = os.path.basename(p)
            low = name.lower()
            ext = os.path.splitext(low)[1]
            is_root_pkg = any(k in low for k in ("magisk", "kernelsu", "ksu", "apatch"))
            if ext == ".img":
                self.assign_image(p, results)
            elif ext in (".zip", ".apk") and is_root_pkg:
                self.addon_path.set(p)
                results.append((name, T("→ Magisk / KSU"), True))
            elif ext == ".zip" and looks_like_rom_zip(p):
                rom_candidates.append(p)
            elif ext == ".bin":
                rom_candidates.append(p)
            elif ext == ".zip":
                members = zip_image_members(p)
                if members and self.ask_extract_images(name, members):
                    self.extract_zip_images(p, members, results)
                else:
                    self.addon_path.set(p)
                    results.append((name, T("→ 附加元件（不是 ROM 包，已放到 Magisk / KSU 欄位）"), True))
            elif ext in (".apk",) + SPLIT_APK_EXTS:
                if folders:
                    results.append((name, T("APK 已略過（資料夾掃描不安裝 APK）"), False))
                else:
                    apks.append(p)
            else:
                results.append((name, T("不支援的檔案類型"), False))
        if rom_candidates:
            rom_candidates.sort(key=lambda x: os.path.getsize(x), reverse=True)
            self.rom_path.set(rom_candidates[0])
            results.append((os.path.basename(rom_candidates[0]), T("→ ROM 刷機包"), True))
            for extra in rom_candidates[1:]:
                results.append((os.path.basename(extra), T("也像 ROM，但已選較大的那個，這個略過"), False))
        self.report_drop(results)
        if any(ok for _, _, ok in results):
            self.tabs.set(T("⚡ 刷機"))
        if apks:
            self.install_apks(apks)  # 加入批次安裝清單，由使用者按「開始安裝」

    def report_drop(self, results):
        """把這次拖入的辨識結果寫到日誌與拖放區"""
        if not results:
            return
        for name, text, ok in results:
            self.log(f"{'📥' if ok else '⚠️'} {name} {text}")
        okn = sum(1 for _, _, ok in results if ok)
        bad = [n for n, _, ok in results if not ok]
        msg = T("剛剛拖入 {t} 個檔案：{o} 個已歸類", t=len(results), o=okn)
        if bad:
            msg += T("；{b} 個沒辦法歸類（{n}）", b=len(bad), n="、".join(bad[:3]) + ("…" if len(bad) > 3 else ""))
        if hasattr(self, "drop_result"):
            self.drop_result.configure(text=msg)
        self.update_file_check()

    def ask_extract_images(self, zip_name, members):
        names = "、".join(f"{k}.img" for k in members)
        return messagebox.askyesno(
            T("壓縮檔內有鏡像"),
            T("{z} 不是 ROM，但裡面有這些鏡像：\n\n{n}\n\n要解壓出來並自動填入對應欄位嗎？\n（選「否」會把它當成 Magisk / KSU 附加元件）", z=zip_name, n=names),
        )

    def extract_zip_images(self, zip_path, members, results):
        out_dir = os.path.join(get_exe_dir(), "extracted_images", os.path.splitext(os.path.basename(zip_path))[0])
        os.makedirs(out_dir, exist_ok=True)
        try:
            with zipfile.ZipFile(zip_path) as zf:
                for kind, member in members.items():
                    dest = os.path.join(out_dir, os.path.basename(member))
                    with zf.open(member) as src, open(dest, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    self.img_paths[kind].set(dest)
                    results.append((os.path.basename(member), T("→ {k}.img（已從壓縮檔解出）", k=kind), True))
        except Exception as e:
            log_exc()
            results.append((os.path.basename(zip_path), T("解壓失敗：{e}", e=e), False))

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
                elif ext in (".zip", ".apk") and any(k in lower_f for k in ("magisk", "kernelsu", "ksu", "apatch")):
                    if not self.addon_path.get():
                        self.addon_path.set(full_path)
                elif ext == ".zip" or lower_f == "payload.bin":
                    rom_candidates.append(full_path)
        if not self.rom_path.get():
            for p in sorted(rom_candidates, key=os.path.getsize, reverse=True):
                if p.lower().endswith("payload.bin") or looks_like_rom_zip(p):
                    self.rom_path.set(p)
                    break

    # ------------------------------------------------------------------ 裝置偵測
    def mode_text(self, mode):
        return {
            "adb": T("🟢 系統 (ADB)"),
            "recovery": T("🟠 Recovery"),
            "sideload": T("🟣 Sideload 模式"),
            "fastboot": T("🔵 Fastboot"),
            "unauthorized": T("🟡 未授權：請在手機上允許 USB 偵錯"),
            "offline": T("🟡 離線：請重新插拔 USB"),
            None: T("⚪ 未偵測到裝置"),
        }.get(mode, str(mode))

    def pick_device(self, devs):
        """接了多支手機時：優先用使用者選的那一支，沒選過就用第一支"""
        for d in devs:
            if d[0] == self.preferred_serial:
                return d
        return devs[0]

    def detect_device(self):
        """回傳 (mode, serial)；在背景執行緒呼叫。偵測細節存在 self.detect_debug 供診斷"""
        dbg = []
        self._adb_devs, self._fb_devs = [], []
        adb_hit = None
        try:
            r = self.run_capture([self.get_tool_cmd("adb"), "devices"], timeout=15)
            out = (r.stdout or "") + (r.stderr or "")
            dbg.append("adb devices → " + (out.strip().replace("\n", " | ") or "(空)"))
            devs = parse_adb_devices(r.stdout or "")
            self._adb_devs = devs
            if devs:
                serial, state = self.pick_device(devs)
                mode = {"device": "adb", "host": "adb"}.get(state, state)
                if mode in ("adb", "recovery", "sideload", "unauthorized", "offline", "rescue"):
                    adb_hit = ((mode if mode != "rescue" else "recovery"), serial)
        except Exception as e:
            log_exc()
            dbg.append(f"adb devices 失敗：{e}")
        # adb 看到可用裝置就直接用；離線 / 未授權時 fastboot 可能才是真正的狀態，繼續檢查
        if adb_hit and adb_hit[0] in ("adb", "recovery", "sideload"):
            self.detect_debug = dbg
            return adb_hit
        try:
            r = self.run_capture([self.get_tool_cmd("fastboot"), "devices"], timeout=15)
            out = (r.stdout or "") + (r.stderr or "")
            dbg.append("fastboot devices → " + (out.strip().replace("\n", " | ") or "(空)"))
            devs = parse_fastboot_devices(out)
            self._fb_devs = devs
            if devs:
                self.detect_debug = dbg
                return "fastboot", self.pick_device(devs)[0]
        except Exception as e:
            log_exc()
            dbg.append(f"fastboot devices 失敗：{e}")
        self.detect_debug = dbg
        return adb_hit if adb_hit else (None, None)

    def wait_for_mode(self, modes, timeout=90, label=None, cancel=None):
        """背景執行緒中等待裝置進入指定模式；cancel（threading.Event）被設定時提早結束，回傳 None"""
        if label:
            self.tlog(label)
        start = time.time()
        end = start + timeout
        next_report = start + 12
        while time.time() < end and not self._closing and not (cancel is not None and cancel.is_set()):
            mode, serial = self.detect_device()
            if mode in modes:
                self.dev_mode, self.dev_serial = mode, serial
                self.ui(self.on_device_change, mode, serial, False)
                return mode
            if time.time() >= next_report:
                next_report += 12
                self.tlog(T("   …仍在等待（目前偵測：{m}）", m=self.mode_text(mode)))
                for line in getattr(self, "detect_debug", []):
                    self.tlog("   " + line)
                if IS_WIN and not getattr(self, "_driver_hinted", False):
                    self._driver_hinted = True
                    problems = self.find_driver_problems()
                    if problems:
                        self.tlog(self.driver_problem_text(problems))
            time.sleep(1.5)
        return None

    def start_device_monitor(self):
        try:  # 先單獨啟動 adb server，避免 adb devices 被背景服務卡住輸出
            subprocess.run(
                [self.get_tool_cmd("adb"), "start-server"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                timeout=15, creationflags=no_window_flag(),
            )
        except Exception:
            log_exc()

        self._dev_event = threading.Event()
        threading.Thread(target=self.track_devices_loop, daemon=True).start()

        def loop():
            last = ("init", None)
            none_count = 0
            next_check = 0.0
            while not self._closing:
                if not self.is_busy():
                    mode, serial = self.detect_device()
                    if (mode, serial) != last and not self.is_busy():
                        last = (mode, serial)
                        self.ui(self.on_device_change, mode, serial, True)
                    # 偵測不到裝置時，每隔一段時間檢查是不是 Windows 缺驅動。
                    # 以前每次斷線只查一次，「先開程式、再插手機」時就永遠不會提醒
                    if mode is None:
                        none_count += 1
                        if IS_WIN and none_count >= 3 and time.time() >= next_check and not self.is_busy():
                            next_check = time.time() + DRIVER_RECHECK_SEC
                            problems = self.find_driver_problems()
                            if problems:
                                self.ui(self.show_driver_problem, problems)
                    else:
                        none_count, next_check = 0, 0.0
                        self._driver_alerted = set()  # 連上了：之後再缺驅動要重新提醒
                # 平常每 2.5 秒輪詢；adb track-devices 一有變化就立刻喚醒（插上手機馬上反應）
                self._dev_event.wait(MONITOR_INTERVAL)
                self._dev_event.clear()

        threading.Thread(target=loop, daemon=True).start()

    def track_devices_loop(self):
        """常駐 adb track-devices：ADB 裝置一插拔就通知偵測迴圈，不用等下一輪輪詢"""
        while not self._closing:
            proc = None
            try:
                adb = self.get_tool_cmd("adb")
                if not (os.path.isfile(adb) or shutil.which(adb)):
                    time.sleep(5)
                    continue
                proc = subprocess.Popen([adb, "track-devices"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        stdin=subprocess.DEVNULL, creationflags=no_window_flag())
                self._track_proc = proc
                while not self._closing:
                    chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(1)
                    if not chunk:
                        break
                    self._dev_event.set()
            except Exception:
                log_exc()
            finally:
                if proc is not None:
                    try:
                        proc.kill()
                    except Exception:
                        log_exc()
            if not self._closing:
                time.sleep(3)  # adb server 重啟（例如更新 ADB）時稍等再重連

    def on_device_change(self, mode, serial, fetch=True):
        self.dev_mode, self.dev_serial = mode, serial
        seen = {}
        for sr, st in list(getattr(self, "_adb_devs", []) or []) + list(getattr(self, "_fb_devs", []) or []):
            seen.setdefault(sr, {"device": "adb"}.get(st, st))
        if serial and serial not in seen:
            seen[serial] = mode
        multi = len(seen) > 1
        if multi and len(self.device_choices) <= 1:
            self.log(T("📱 偵測到 {n} 支手機，目前操作：{s}。可按狀態列的「📱 切換手機」改選。", n=len(seen), s=serial))
        self.device_choices = list(seen.items())
        try:
            if mode is None:
                self.btn_no_dev.pack(side="left", padx=(0, 6), before=self.btn_wifi)
            else:
                self.btn_no_dev.pack_forget()
        except Exception:
            log_exc()
        try:
            if multi:
                self.btn_pick_dev.pack(side="left", padx=(0, 6), before=self.btn_wifi)
            else:
                self.btn_pick_dev.pack_forget()
        except Exception:
            log_exc()
        self.update_status_text()
        self.update_sideload_hint()
        if mode is None:
            self.set_info({})
        elif fetch:
            self.refresh_device_info()
        self.after(1500, self.maybe_load_apps)

    def update_status_text(self):
        """狀態列文字：模式 · 序號 · 電量（電量低於 30% 用紅字提醒）"""
        mode, serial = self.dev_mode, self.dev_serial
        text = self.mode_text(mode)
        if serial:
            text += (f"  ·  📶 {serial}" if is_wifi_serial(serial) else f"  ·  {serial}")
        lvl = self.battery.get(serial) if serial else None
        color = None
        if lvl is not None and mode is not None:
            text += f"  ·  🔋 {lvl}%"
            if lvl < LOW_BATTERY:
                text += T("（電量偏低）")
                color = ("#B91C1C", "#F87171")
        self._update_easy_steps()
        try:
            self.status_label.configure(text=text, **({"text_color": color} if color else {}))
            if color is None:
                self.status_label.configure(text_color=self._status_color_default)
        except Exception:
            log_exc()

    def _update_easy_steps(self):
        """新手首頁的步驟列：標出目前做到哪一步（Root 與刷 ROM 各自判斷）"""
        try:
            ok = self.dev_mode is not None and self.dev_mode not in ("unauthorized", "offline")
            if self._easy_is_rom():
                rom = self.rom_path.get().strip()
                zip_ok = os.path.isfile(rom) and rom.lower().endswith(".zip")
                cur = 1 if not ok else (3 if zip_ok and self.dev_mode == "sideload" else 2)
                if cur == 1:
                    hint = T("先用 USB 線接上手機，並在手機上允許 USB 偵錯。")
                elif not zip_ok:
                    hint = T("手機已連線。下一步：選要刷入的 ROM 刷機包（.zip）。")
                elif cur == 2:
                    hint = T("ROM 已選好。下一步：按「② 重啟到 Recovery」，在手機選「Apply update → Apply from ADB」。")
                else:
                    hint = T("手機已在 Sideload 畫面。最後一步：按「③ Sideload 刷入 ROM」。")
            else:
                # 只看這次開程式之後拿到的修補檔（設定檔記住的舊路徑不算），不然一打開就跳到第 ③ 步
                have = getattr(self, "_easy_patched", False) and bool(self.patched_boot_path.get().strip())
                cur = 1 if not ok else (3 if have else 2)
                hint = {1: T("先用 USB 線接上手機，並在手機上允許 USB 偵錯。"),
                        2: T("手機已連線。下一步：選 ROM 取出 boot，推到手機用 Magisk 修補。"),
                        3: T("修補完成。最後一步：把修補好的 boot 刷回手機。")}[cur]
                if cur == 2 and getattr(self, "_patch_waiting", False):
                    hint = T("已推送到手機。請在手機的 Magisk / KernelSU / APatch 修補 Download 裡的 {p}.img，修補好會自動拉回。",
                             p=self.root_partition.get())
            for i, (lab, name) in enumerate(self._easy_steps, 1):
                if i < cur:
                    lab.configure(text=f"✅ {name}", fg_color=("#16A34A", "#166534"), text_color="white")
                elif i == cur:
                    lab.configure(text=f"👉 {name}", fg_color=("#2563EB", "#1D4ED8"), text_color="white")
                else:
                    lab.configure(text=f"{i}. {name}", fg_color=("#D1D5DB", "#374151"), text_color=("#374151", "#D1D5DB"))
            self._easy_hint.configure(text=hint)
        except Exception:
            log_exc()

    def _on_patched_set(self):
        self._easy_patched = bool(self.patched_boot_path.get().strip())
        self._update_easy_steps()

    def easy_first_run(self):
        """第一次開啟：簡短導覽"""
        try:
            self.settings["easy_seen"] = True
            self.save_settings()
            messagebox.showinfo(T("歡迎使用"), T(
                "第一次使用？在「🚀 新手」首頁最上面先選要做什麼：\n\n"
                "🔓 我要 Root（系統不變）：① 連接手機 → ② 取出 boot 推到手機用 Magisk 修補 → ③ 刷入修補檔\n\n"
                "📦 我要刷 ROM（換系統）：① 連接手機 → ② 選 ROM、重啟到 Recovery → ③ Sideload 刷入\n\n"
                "顏色：藍＝安全、紅＝會寫入手機、橘＝救援。\n"
                "一直重開？按「🛟 一直重開？救援」。"))
        except Exception:
            log_exc()

    def easy_pick_rom(self):
        f = filedialog.askopenfilename(title=T("選擇 ROM"), initialdir=self.last_dir("rom"),
                                       filetypes=[(T("ROM / payload"), "*.zip *.bin"), (T("所有檔案"), "*.*")])
        if f:
            self.rom_path.set(f)
            try:
                self.remember_dir("rom", f)
            except Exception:
                log_exc()
            try:
                self.confirm_rom_matches(f)  # 機型不符或檔案損毀會直接警告
            except Exception:
                log_exc()

    def easy_extract_push(self):
        """② 一次做完：（沒選 ROM 先選）→ 取出 boot → 推到手機"""
        if not os.path.isfile(self.rom_path.get().strip()):
            self.easy_pick_rom()
            if not os.path.isfile(self.rom_path.get().strip()):
                return
        part = self.root_partition.get()
        self._easy_flow = True  # 提取完的提示改講新手頁的步驟（會自動推送），不叫人去按刷機頁的 6b
        before = self.img_paths[part].get().strip()
        self.img_paths[part].set("")
        self.extract_boot_from_rom()

        def poll(n=0):
            try:
                busy = str(self.btn_extract_boot.cget("state")) == "disabled"
            except Exception:
                log_exc()
                self._easy_flow = False
                return
            if busy and n < 1800:
                self.after(1000, lambda: poll(n + 1))
                return
            self._easy_flow = False
            got = self.img_paths[part].get().strip()
            if not os.path.isfile(got):
                if before and not got:
                    self.img_paths[part].set(before)
                self.log(T("⚠️ 沒有取出 {p}.img，所以沒有推送（原因見上面的訊息）。", p=part))
                return
            if self.dev_mode == "adb":
                self.push_boot_to_phone()
            else:
                self.log(T("💡 已取出 {p}.img，但手機現在不是開機進系統（{m}），所以還沒推送。手機開機並允許 USB 偵錯後，再按一次「②」。",
                           p=part, m=self.mode_text(self.dev_mode)))
        self.after(1500, poll)

    def goto_tab(self, name):
        try:
            self.tabs.set(T(name))
            self.on_tab_change()
        except Exception:
            log_exc()

    def build_easy_tab(self, tab):
        """新手首頁：先選「我要 Root」或「我要刷 ROM」，各自 3 步驟＋大按鈕；進階功能都在其他分頁"""
        top = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        top.grid(row=0, column=0, sticky="nsew")
        top.grid_columnconfigure((0, 1, 2), weight=1, uniform="e")
        self._easy_modes = {"root": T("🔓 我要 Root（系統不變）"), "rom": T("📦 我要刷 ROM（換系統）")}
        cur_mode = self.settings.get("easy_mode", "root")
        self.easy_mode = ctk.StringVar(value=self._easy_modes.get(cur_mode, self._easy_modes["root"]))
        ctk.CTkSegmentedButton(top, values=list(self._easy_modes.values()), variable=self.easy_mode, height=40,
                               font=ctk.CTkFont(size=16, weight="bold"),
                               command=lambda _v=None: self._switch_easy_mode()).grid(
            row=0, column=0, columnspan=3, padx=8, pady=(8, 4), sticky="ew")
        self._easy_title = ctk.CTkLabel(top, text="", font=ctk.CTkFont(size=14), anchor="w", justify="left",
                                        wraplength=820, text_color=C_MUTED)
        self._easy_title.grid(row=1, column=0, columnspan=3, padx=12, pady=(0, 4), sticky="ew")
        bar = ctk.CTkFrame(top, fg_color="transparent")
        bar.grid(row=2, column=0, columnspan=3, sticky="ew", padx=8, pady=(6, 2))
        bar.grid_columnconfigure((0, 1, 2), weight=1, uniform="s")
        self._easy_steps = []
        for i in range(3):
            lab = ctk.CTkLabel(bar, text="", height=34, corner_radius=8, font=ctk.CTkFont(size=15, weight="bold"))
            lab.grid(row=0, column=i, padx=4, sticky="ew")
            self._easy_steps.append([lab, ""])
        self._easy_hint = ctk.CTkLabel(top, text="", font=ctk.CTkFont(size=14), anchor="w", justify="left", wraplength=800)
        self._easy_hint.grid(row=3, column=0, columnspan=3, padx=12, pady=(4, 8), sticky="ew")
        big = ctk.CTkFont(size=17, weight="bold")

        def body():
            f = ctk.CTkFrame(top, fg_color="transparent")
            f.grid(row=4, column=0, columnspan=3, sticky="ew")
            f.grid_columnconfigure((0, 1, 2), weight=1, uniform="b")
            return f

        def card(parent, col, color, hover, title, desc, cmd, tip=None):
            f = ctk.CTkFrame(parent)
            f.grid(row=1, column=col, padx=6, pady=4, sticky="nsew")
            b = ctk.CTkButton(f, text=title, command=cmd, height=50, font=big, fg_color=color, hover_color=hover)
            b.pack(fill="x", padx=8, pady=(6, 2))
            ctk.CTkLabel(f, text=desc, justify="left", anchor="w", wraplength=220, text_color=C_MUTED).pack(
                fill="x", padx=10, pady=(0, 6))
            if tip:
                Tooltip(b, tip)
            return b

        def rom_row(parent, placeholder):
            rr = ctk.CTkFrame(parent)
            rr.grid(row=0, column=0, columnspan=3, padx=6, pady=(0, 6), sticky="ew")
            rr.grid_columnconfigure(1, weight=1)
            ctk.CTkLabel(rr, text=T("ROM 檔案："), font=ctk.CTkFont(size=14, weight="bold")).grid(row=0, column=0, padx=(12, 6), pady=8)
            ctk.CTkEntry(rr, textvariable=self.rom_path, placeholder_text=placeholder).grid(
                row=0, column=1, padx=4, pady=8, sticky="ew")
            ctk.CTkButton(rr, text=T("瀏覽..."), width=90, command=self.easy_pick_rom).grid(row=0, column=2, padx=4, pady=8)
            return rr

        # ---- 我要 Root：手機系統不變，只修補並刷入 boot
        self._easy_root_f = rf = body()
        rr = rom_row(rf, T("選擇手機目前裝的那版 ROM（.zip 或 payload.bin）"))
        ctk.CTkButton(rr, text=T("📥 從手機提取目前 boot"), width=170, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=self.extract_current_boot).grid(row=0, column=3, padx=(4, 12), pady=8)
        ctk.CTkLabel(rr, text=T("Root 分割區："), font=ctk.CTkFont(size=14, weight="bold")).grid(
            row=1, column=0, padx=(12, 6), pady=(0, 8), sticky="w")
        pf = ctk.CTkFrame(rr, fg_color="transparent")
        pf.grid(row=1, column=1, columnspan=3, padx=4, pady=(0, 8), sticky="ew")
        ctk.CTkSegmentedButton(pf, values=ROOT_PARTITIONS, variable=self.root_partition,
                               command=self.mark_root_part_manual).pack(side="left")
        self._easy_part_hint = ctk.CTkLabel(pf, text="", text_color=C_MUTED, anchor="w")
        self._easy_part_hint.pack(side="left", padx=10)
        Tooltip(self._easy_part_hint, T("Android 13 以後出廠的機型（例如 Pixel 7 之後）多半要修補 init_boot，選錯會沒有 Root 或一直重開"))
        card(rf, 0, "#2563EB", "#1D4ED8", T("① 連接手機"), T("偵測手機並讀取資訊。安全，不會改動手機。"), self.refresh_device_info)
        card(rf, 1, "#2563EB", "#1D4ED8", T("② 取出 boot 並推到手機"), T("從 ROM 取出 boot 推到手機，再用手機上的 Magisk 修補。安全，還沒有刷入。"),
             self.easy_extract_push)
        card(rf, 2, "#DC2626", "#B91C1C", T("③ 刷入修補檔"), T("⚠ 會寫入手機。刷入前會再確認。"), self.pull_and_flash_patched_boot)

        # ---- 我要刷 ROM：整包換系統（Recovery 的 ADB Sideload）
        self._easy_rom_f = mf = body()
        rom_row(mf, T("選擇要刷入的 ROM 刷機包（.zip）"))
        card(mf, 0, "#2563EB", "#1D4ED8", T("① 連接手機"), T("偵測手機並讀取資訊。安全，不會改動手機。"), self.refresh_device_info)
        card(mf, 1, "#2563EB", "#1D4ED8", T("② 重啟到 Recovery"), T("讓手機進 Recovery，再選「Apply update → Apply from ADB」停在 Sideload 畫面。不會改動資料。"),
             self.easy_rom_to_recovery)
        card(mf, 2, "#DC2626", "#B91C1C", T("③ Sideload 刷入 ROM"), T("⚠ 整包換系統，原本的 Root 會消失。刷入前會檢查機型與電量。"),
             self.sideload_rom)
        fr = ctk.CTkFrame(mf)
        fr.grid(row=2, column=0, columnspan=3, padx=6, pady=(4, 2), sticky="ew")
        fr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(fr, text=T("線刷包（小米 .tgz、Pixel 原廠映像）：在 Fastboot 直接刷，不用進 Recovery"),
                     anchor="w", justify="left", wraplength=600).grid(row=0, column=0, padx=12, pady=6, sticky="w")
        ctk.CTkButton(fr, text=T("🧰 刷入線刷包"), width=170, height=34, fg_color="#DC2626", hover_color="#B91C1C",
                      font=ctk.CTkFont(size=15, weight="bold"), command=self.flash_fastboot_rom).grid(row=0, column=1, padx=12, pady=(6, 3))
        ctk.CTkLabel(fr, text=T("只有 payload.bin 的完整 ROM（一加等），Recovery 刷不了時：在 fastbootd 直接刷"),
                     anchor="w", justify="left", wraplength=600).grid(row=1, column=0, padx=12, pady=(3, 6), sticky="w")
        ctk.CTkButton(fr, text=T("📦 Fastboot 刷 payload"), width=170, height=34, fg_color="#DC2626", hover_color="#B91C1C",
                      font=ctk.CTkFont(size=15, weight="bold"), command=self.flash_payload_fastboot).grid(row=1, column=1, padx=12, pady=(3, 6))

        # 底下一排小按鈕：救援、說明、備份、OTA、進階（擠在同一排，視窗不高也不用捲動）
        f = ctk.CTkFrame(top, fg_color="transparent")
        f.grid(row=5, column=0, columnspan=3, sticky="ew", padx=6, pady=(8, 4))
        f.grid_columnconfigure(tuple(range(5)), weight=1, uniform="x")
        small = ctk.CTkFont(size=14)
        for i, (txt, cmd, col, hov, tip) in enumerate((
                (T("🛟 一直重開？救援"), self.rescue_boot, "#B45309", "#92400E", T("手機開不了機：刷回原廠 boot")),
                (T("❓ 連不上？"), self.show_connect_help, C_GRAY_BTN, C_GRAY_HOVER, T("偵測不到手機時的檢查清單")),
                (T("🛡️ 備份 IMEI"), self.backup_imei, "#0369A1", "#075985",
                 T("刷機前建議：備份基頻與 IMEI 相關分割區（需 Root 或 Recovery）")),
                (T("🔁 更新後重新 Root"), self.show_ota_reroot, C_GRAY_BTN, C_GRAY_HOVER, T("系統更新（OTA）後 Root 不見了怎麼辦")),
                (T("🧰 進階功能"), lambda: self.goto_tab("⚡ 刷機"), C_GRAY_BTN, C_GRAY_HOVER, T("完整刷機、裝置工具、App 管理")))):
            bt = ctk.CTkButton(f, text=txt, height=38, fg_color=col, hover_color=hov, font=small, command=cmd)
            bt.grid(row=0, column=i, padx=3, sticky="ew")
            Tooltip(bt, tip)
        Tooltip(self._easy_steps[0][0], T("顏色說明：藍＝安全（只讀取、不改手機）　紅＝會寫入手機　橘＝救援　灰＝說明或進階"))
        self._switch_easy_mode(save=False)
        if not self.settings.get("easy_seen"):
            self.after(1200, self.easy_first_run)

    def _easy_is_rom(self):
        try:
            return self.easy_mode.get() == self._easy_modes["rom"]
        except Exception:
            return False

    def _switch_easy_mode(self, save=True):
        rom = self._easy_is_rom()
        (self._easy_rom_f if rom else self._easy_root_f).grid()
        (self._easy_root_f if rom else self._easy_rom_f).grid_remove()
        names = (T("連接手機"), T("選 ROM、進 Recovery"), T("Sideload 刷入")) if rom else \
                (T("連接手機"), T("取得並修補 boot"), T("刷入修補檔"))
        for item, name in zip(self._easy_steps, names):
            item[1] = name
        self._easy_title.configure(text=T("📦 整包換系統：原本的 Root 會消失，有些 ROM 要清資料；要連 Root 一起刷用「⚡ 刷機」的一鍵流程。") if rom else T("🔓 取得 Root：手機系統和資料都不變，只修補並刷入 boot。要換系統請選「📦 我要刷 ROM」。"))
        if save:
            self.settings["easy_mode"] = "rom" if rom else "root"
            self.save_settings()
        self._update_easy_steps()

    # ------------------------------------------------------------------ 基頻／IMEI 備份
    def backup_imei(self):
        if not self.require_mode(("adb", "recovery"), T("備份基頻／IMEI")):
            return

        def task():
            try:
                with self.busy():
                    self._last_backup_folder = None
                    self._do_backup(IMEI_PARTS, open_folder=True, tag="imei_")
                    folder = self._last_backup_folder
                    if folder and os.path.isdir(folder) and self.dev_serial:
                        self.settings.setdefault("imei_backup", {})[self.dev_serial] = folder
                        self.save_settings()
                        self.tlog(T("🛡️ 基頻／IMEI 已備份：{f}\n   請把這個資料夾另外存一份（雲端或隨身碟）。IMEI 消失時，到「裝置工具 → 從備份還原」選這個資料夾刷回。", f=folder))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 備份發生錯誤：{e}", e=e))
        threading.Thread(target=task, daemon=True).start()

    def imei_backup_note(self):
        """還沒備份過基頻／IMEI 時，在刷機確認視窗加一句提醒"""
        if self.dev_serial and self.dev_serial in (self.settings.get("imei_backup") or {}):
            return ""
        return "\n\n" + T("💡 這支手機還沒備份過基頻／IMEI。刷壞時 IMEI 可能消失，建議先取消，在系統（需 Root）或 Recovery 按「🛡️ 備份基頻／IMEI」。")

    # ------------------------------------------------------------------ 系統更新（OTA）後重新 Root
    def show_ota_reroot(self):
        win = ctk.CTkToplevel(self)
        win.title(T("系統更新後重新 Root"))
        win.transient(self)
        text = T(
            "系統更新（OTA）會換掉 boot，Root 就會消失。兩種做法：\n\n"
            "方法 A（還沒重開機時，A/B 機型最快）：\n"
            "1. 系統更新下載安裝完，先不要按「重新啟動」\n"
            "2. 打開 Magisk → 安裝 → 選「安裝到未使用的槽位（OTA 後）」\n"
            "3. 完成後在 Magisk 按重新啟動，更新完 Root 還在\n\n"
            "方法 B（已經重開機、Root 不見了）：\n"
            "1. 下載「更新後這一版」的完整 ROM（版本要和手機現在一樣）\n"
            "2. 回到新手首頁「🔓 我要 Root」，選這個 ROM\n"
            "3. 照 ① ② ③ 重新修補並刷入 boot\n\n"
            "⚠ 用舊版 ROM 的 boot 刷到新系統，很容易一直重開。"
        )
        ctk.CTkLabel(win, text=text, justify="left", anchor="w", wraplength=520).pack(padx=18, pady=(16, 10), fill="x")
        bar = ctk.CTkFrame(win, fg_color="transparent")
        bar.pack(fill="x", padx=18, pady=(0, 16))

        def go_b():
            win.destroy()
            try:
                self.easy_mode.set(self._easy_modes["root"])
                self._switch_easy_mode()
                self.goto_tab("🚀 新手")
                self.easy_pick_rom()
            except Exception:
                log_exc()
        ctk.CTkButton(bar, text=T("用方法 B：選新版 ROM"), width=180, command=go_b).pack(side="left")
        ctk.CTkButton(bar, text=T("關閉"), width=90, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=win.destroy).pack(side="left", padx=8)

    def check_ota_changed(self, build):
        """手機系統版本和上次刷 Root 時不同：提醒 Root 可能已消失（每次開程式每支手機只提醒一次）"""
        serial = self.dev_serial
        if not serial or not build:
            return
        self._sys_builds = getattr(self, "_sys_builds", {})
        self._sys_builds[serial] = build
        old = (self.settings.get("root_builds") or {}).get(serial)
        warned = getattr(self, "_ota_warned", set())
        if old and old != build and serial not in warned:
            warned.add(serial)
            self._ota_warned = warned
            self.log(T("🔁 這支手機的系統版本變了，上次刷的 Root 可能已經消失。要重新 Root，請按新手首頁的「🔁 系統更新後重新 Root」。\n   上次：{a}\n   現在：{b}",
                       a=old, b=build))

    def remember_root_build(self):
        serial = self.dev_serial
        build = (getattr(self, "_sys_builds", {}) or {}).get(serial)
        if serial and build:
            self.settings.setdefault("root_builds", {})[serial] = build
            self.save_settings()

    # ------------------------------------------------------------------ 線刷包（Fastboot ROM）
    def flash_fastboot_rom(self):
        if self.is_busy():
            messagebox.showinfo(T("刷入線刷包"), T("目前有程序在執行，請稍後再試。"))
            return
        f = filedialog.askopenfilename(
            title=T("選擇線刷包"), initialdir=self.last_dir("rom"),
            filetypes=[(T("線刷包"), "*.tgz *.gz *.tar *.zip *.bat *.sh"), (T("所有檔案"), "*.*")])
        if not f:
            return
        try:
            self.remember_dir("rom", f)
        except Exception:
            log_exc(logging.DEBUG)
        threading.Thread(target=self._fastboot_rom_task, args=(f,), daemon=True).start()

    def _extract_fastboot_rom(self, f):
        """解壓線刷包（已解壓過就直接用），回傳含有 flash_all 的資料夾"""
        if f.lower().endswith((".bat", ".sh")):
            return os.path.dirname(f)
        base = re.sub(r"(\.tar)?\.(tgz|gz|tar|zip)$", "", f, flags=re.I)
        dest = base + "_extracted"
        done_mark = os.path.join(dest, ".flasher_done")
        if os.path.isfile(done_mark):
            self.tlog(T("📦 使用已解壓的資料夾：{d}", d=dest))
            return find_fastboot_rom_root(dest)
        need = os.path.getsize(f) * 1.1
        try:
            free = shutil.disk_usage(os.path.dirname(f) or ".").free
            if free < need:
                self.tlog(T("❌ 磁碟空間不足：解壓約需 {n:.1f} GB，剩 {r:.1f} GB", n=need / 1024**3, r=free / 1024**3))
                return None
        except Exception:
            log_exc(logging.DEBUG)
        os.makedirs(dest, exist_ok=True)
        self.tlog(T("📦 解壓線刷包到：{d}（檔案很大，請稍候）", d=dest))
        dest_real = os.path.realpath(dest)

        def safe(name):
            target = os.path.realpath(os.path.join(dest, name))
            return target == dest_real or target.startswith(dest_real + os.sep)
        if f.lower().endswith(".zip"):
            with zipfile.ZipFile(f) as z:
                items = z.infolist()
                for i, it in enumerate(items):
                    if not safe(it.filename):
                        continue
                    z.extract(it, dest)
                    self.tprogress(int((i + 1) * 100 / max(1, len(items))), T("解壓線刷包"))
        else:
            total = os.path.getsize(f)
            with open(f, "rb") as raw, tarfile.open(fileobj=raw, mode="r|*") as t:
                last = -1
                for m in t:
                    if not (m.isfile() or m.isdir()) or not safe(m.name):
                        continue
                    t.extract(m, dest, set_attrs=False)
                    pct = int(raw.tell() * 100 / max(1, total))
                    if pct != last:
                        last = pct
                        self.tprogress(pct, T("解壓線刷包"))
        with open(done_mark, "w", encoding="utf-8") as m:
            m.write("ok")
        self.tprogress(100, T("解壓完成"))
        return find_fastboot_rom_root(dest)

    def _fastboot_rom_task(self, f):
        try:
            with self.busy():
                root = self._extract_fastboot_rom(f)
                if not root:
                    self.tlog(T("❌ 找不到 flash_all 腳本，這不是線刷包（Fastboot ROM）。卡刷包請用「③ Sideload 刷入 ROM」。"))
                    return
                files = {x.lower(): x for x in os.listdir(root)}
                pref = (".bat", ".sh") if IS_WIN else (".sh", ".bat")
                keep = next((files[n + e] for e in pref for n in ("flash_all_except_storage", "flash_all_except_data_storage")
                             if n + e in files), None)
                full = next((files[n + e] for e in pref for n in ("flash_all", "flash-all") if n + e in files), None)
                ans = self.ask_main(messagebox.askyesnocancel, T("刷入線刷包"), T(
                    "要保留手機資料嗎？\n\n是：保留資料（只換系統）\n否：清除全部資料（換成不同 ROM、降級或救磚時建議）\n取消：先不要刷"))
                if ans is None:
                    self.tlog(T("⏹ 已取消刷入線刷包"))
                    return
                script = keep if (ans and keep) else full
                if not script:
                    self.tlog(T("❌ 線刷包裡找不到可用的 flash_all 腳本"))
                    return
                cmds, product = parse_flash_script(os.path.join(root, script), root)
                if ans and not keep:  # 只有完整腳本：拿掉清資料的步驟
                    cmds = [c for c in cmds if not (fb_sub(c)[0] in ("erase", "flash") and fb_sub(c)[1] in ("userdata", "metadata"))]
                    cmds = [[a for a in c if a != "-w"] for c in cmds]
                    cmds = [c for c in cmds if c]
                flashes = [c for c in cmds if fb_sub(c)[0] in ("flash", "update")]
                if not flashes:
                    self.tlog(T("❌ 腳本裡沒有找到刷入指令：{s}", s=script))
                    return
                missing = [c[-1] for c in flashes if not os.path.isfile(c[-1])]
                if missing:
                    self.tlog(T("❌ 線刷包不完整，缺少檔案：\n{m}", m="\n".join(missing[:8])))
                    return
                if not self.dev_mode == "fastboot":
                    if self.dev_mode in ("adb", "recovery"):
                        self.tlog(T("🔄 手機尚未進入 Fastboot，正在發送 adb reboot bootloader..."))
                        self.run_capture(self.adb("reboot", "bootloader"), timeout=15)
                    if not self.wait_for_mode(("fastboot",), 60, T("⏳ 等待手機進入 Fastboot 模式 (最多 60 秒)...")):
                        self.tlog(T("❌ 沒有偵測到 Fastboot 裝置。請手動進入 Fastboot（關機後按住 電源＋音量下）再試一次。"))
                        return
                if product:
                    r = self.run_capture(self.fastboot("getvar", "product"), timeout=20)
                    m = re.search(r"product:\s*(\S+)", (r.stdout or "") + (r.stderr or ""))
                    dev_product = m.group(1) if m else ""
                    if dev_product and dev_product.lower() != product.lower():
                        self.ask_main(messagebox.showerror, T("機型不符"), T(
                            "這個線刷包是給「{a}」用的，但手機是「{b}」。\n刷錯機型很可能變磚，已停止。", a=product, b=dev_product))
                        self.tlog(T("❌ 機型不符（線刷包 {a}／手機 {b}），已停止", a=product, b=dev_product))
                        return
                rom_anti = parse_anti_ver(os.path.join(root, script))
                if rom_anti is not None:
                    r = self.run_capture(self.fastboot("getvar", "anti"), timeout=20)
                    m = re.search(r"anti:\s*(\d+)", (r.stdout or "") + (r.stderr or ""))
                    dev_anti = int(m.group(1)) if m else 0
                    self.tlog(T("🛡️ 防回滾版本：手機 {d}／線刷包 {r}", d=dev_anti, r=rom_anti))
                    if dev_anti > rom_anti:
                        self.ask_main(messagebox.showerror, T("防回滾保護"), T(
                            "這個線刷包的防回滾版本（{r}）比手機目前的（{d}）舊。\n\n"
                            "小米手機刷入防回滾版本較舊的 ROM 會直接變磚、只能送修，已停止。\n"
                            "請改用防回滾版本 ≥ {d} 的 ROM（通常是比較新的版本）。", r=rom_anti, d=dev_anti))
                        self.tlog(T("❌ 防回滾版本較舊（手機 {d}／線刷包 {r}），已停止，避免變磚", d=dev_anti, r=rom_anti))
                        return
                body = (T("即將用線刷包刷入：\n腳本：{s}\n機型：{p}\n步驟：刷入 {n} 個檔案，{d}",
                          s=script, p=product or T("（腳本沒有寫機型）"), n=len(flashes),
                          d=T("保留資料") if ans else T("⚠ 會清除全部資料"))
                        + self.device_desc() + self.imei_backup_note() + "\n\n"
                        + T("過程中不要拔線，也不要碰手機。上鎖 Bootloader 的指令會自動略過。確定要刷入嗎？"))
                if not self.ask_main(messagebox.askyesno, T("刷入線刷包前確認"), body, icon="warning"):
                    self.tlog(T("⏹ 已取消刷入線刷包"))
                    return
                self.hist_start(T("刷入線刷包"), [f])
                self.tlog(T("\n=== 開始刷入線刷包（{n} 個步驟）===", n=len(cmds)))
                for i, c in enumerate(cmds):
                    if self._closing:
                        return
                    self.tprogress(int(i * 100 / len(cmds)), T("刷入線刷包 {i}/{n}", i=i + 1, n=len(cmds)))
                    if c[0] == "__sleep__":
                        time.sleep(5)
                        continue
                    if c[0] == "__wait__":
                        time.sleep(3)
                        if not self.wait_for_mode(("fastboot",), 90, T("⏳ 等待手機重新進入 Fastboot...")):
                            self.tlog(T("❌ 手機沒有回到 Fastboot，已停止。重新進入 Fastboot 後可以再刷一次。"))
                            return
                        continue
                    rc, _ = self.run_stream(self.fastboot(*c))
                    if rc != 0:
                        if fb_sub(c)[0] == "erase":
                            self.tlog(T("⚠️ 清除 {p} 失敗，繼續下一步（有些機型沒有這個分割區）", p=fb_sub(c)[1] or "?"))
                            continue
                        self.tlog(T("❌ 這一步失敗，已停止：fastboot {c}\n   手機還在 Fastboot，可以排除問題後再刷一次。", c=" ".join(c)))
                        return
                self.tprogress(100, T("✅ 線刷包刷入完成"))
                if not any(c == ["reboot"] for c in cmds):
                    self.run_capture(self.fastboot("reboot"), timeout=15)
                self.tlog(T("🎉 線刷包刷入完成，手機正在重新開機。第一次開機比較久（5～10 分鐘）是正常的。"))
        except Exception as e:
            log_exc()
            self.tlog(T("❌ 刷入線刷包發生錯誤：{e}", e=e))

    # ------------------------------------------------------------------ payload.bin 用 Fastboot 刷（不用 Recovery）
    def flash_payload_fastboot(self):
        if self.is_busy():
            messagebox.showinfo(T("用 Fastboot 刷 payload.bin"), T("目前有程序在執行，請稍後再試。"))
            return
        cur = self.rom_path.get().strip()
        f = cur if os.path.isfile(cur) and cur.lower().endswith((".zip", ".bin")) else ""
        if not f or not messagebox.askyesno(T("用 Fastboot 刷 payload.bin"), T("要刷入目前選的 ROM 嗎？\n{f}\n\n選「否」可以改選其他檔案。", f=os.path.basename(f))):
            f = filedialog.askopenfilename(title=T("選擇完整 ROM（含 payload.bin）"), initialdir=self.last_dir("rom"),
                                           filetypes=[(T("ROM / payload"), "*.zip *.bin"), (T("所有檔案"), "*.*")])
        if not f:
            return
        threading.Thread(target=self._payload_fastboot_task, args=(f,), daemon=True).start()

    @staticmethod
    def _rom_pre_devices(path):
        """ROM zip 的 META-INF/com/android/metadata 裡寫的適用機型（pre-device），沒有就回傳空清單"""
        try:
            with zipfile.ZipFile(path) as z:
                meta = z.read("META-INF/com/android/metadata").decode("utf-8", "replace")
            m = re.search(r"^pre-device=(.+)$", meta, re.M)
            return [x.strip() for x in m.group(1).split(",") if x.strip()] if m else []
        except Exception:
            return []

    def _fb_var(self, name):
        r = self.run_capture(self.fastboot("getvar", name), timeout=20)
        m = re.search(rf"{re.escape(name)}:\s*(\S+)", (r.stdout or "") + (r.stderr or ""))
        return m.group(1) if m else ""

    def _payload_fastboot_task(self, f):
        try:
            with self.busy():
                self.tlog(T("\n📦 讀取 payload：{f}", f=os.path.basename(f)))
                fh, base, length = open_payload(f)
                try:
                    pl = parse_payload(fh, base, length)
                finally:
                    fh.close()
                parts = pl["parts"]
                if not parts:
                    self.tlog(T("❌ payload 裡沒有分割區"))
                    return
                if any(p["incremental"] for p in parts):
                    self.ask_main(messagebox.showerror, T("用 Fastboot 刷 payload.bin"), T(
                        "這是「增量更新包」（只有差異），不能整包刷入。\n請下載「完整 ROM」（通常檔案比較大，名稱有 full）。"))
                    self.tlog(T("❌ 增量更新包不能用 Fastboot 整包刷入"))
                    return
                bad = sorted({u for p in parts for u in p["unsupported"]})
                if bad:
                    self.tlog(T("❌ 這個 payload 用到目前不支援的格式：{k}", k="、".join(bad)))
                    return
                total = sum(p["size"] for p in parts)
                # 機型比對（ROM zip 有寫的話）
                pre = self._rom_pre_devices(f) if f.lower().endswith(".zip") else []
                dev_code = (getattr(self, "device_info", {}) or {}).get("codename", "")
                if self.dev_mode == "fastboot":
                    dev_code = self._fb_var("product") or dev_code
                if pre and dev_code and dev_code.lower() not in [x.lower() for x in pre]:
                    self.ask_main(messagebox.showerror, T("機型不符"), T(
                        "這個 ROM 是給「{a}」用的，但手機是「{b}」。\n刷錯機型很可能變磚，已停止。", a="、".join(pre), b=dev_code))
                    self.tlog(T("❌ 機型不符（ROM {a}／手機 {b}），已停止", a="、".join(pre), b=dev_code))
                    return
                ans = self.ask_main(messagebox.askyesnocancel, T("用 Fastboot 刷 payload.bin"), T(
                    "要保留手機資料嗎？\n\n是：保留資料（同一個 ROM 升級）\n否：清除全部資料（換成不同 ROM、降級或救磚時建議）\n取消：先不要刷"))
                if ans is None:
                    self.tlog(T("⏹ 已取消"))
                    return
                body = (T("即將用 Fastboot 刷入完整 ROM：\n檔案：{f}\n分割區：{n} 個，共 {s:.1f} GB\n資料：{d}",
                          f=os.path.basename(f), n=len(parts), s=total / 1024**3,
                          d=T("保留") if ans else T("⚠ 清除全部資料"))
                        + (T("\n機型：{m}", m="、".join(pre)) if pre else T("\n⚠ 這個檔案沒有寫適用機型，請自己確認 ROM 是給這支手機的"))
                        + self.device_desc() + self.imei_backup_note() + "\n\n"
                        + T("會先在電腦解出所有分割區（需要約 {s:.1f} GB 空間），再讓手機進 fastbootd 逐一刷入。過程中不要拔線。確定要開始嗎？",
                            s=total / 1024**3))
                if not self.ask_main(messagebox.askyesno, T("刷入前確認"), body, icon="warning"):
                    self.tlog(T("⏹ 已取消"))
                    return
                # 1) 解出所有分割區
                folder = re.sub(r"\.(zip|bin)$", "", f, flags=re.I) + "_payload_imgs"
                os.makedirs(folder, exist_ok=True)
                try:
                    free = shutil.disk_usage(folder).free
                    need = sum(p["size"] for p in parts
                               if not (os.path.isfile(os.path.join(folder, p["name"] + ".img"))
                                       and os.path.getsize(os.path.join(folder, p["name"] + ".img")) == p["size"]))
                    if free < need:
                        self.tlog(T("❌ 磁碟空間不足：需要 {n:.1f} GB，剩 {r:.1f} GB", n=need / 1024**3, r=free / 1024**3))
                        return
                except Exception:
                    log_exc(logging.DEBUG)
                done_bytes = 0
                for p in parts:
                    out = os.path.join(folder, p["name"] + ".img")
                    ok_mark = out + ".ok"
                    if os.path.isfile(ok_mark) and os.path.isfile(out) and os.path.getsize(out) == p["size"]:
                        done_bytes += p["size"]
                        continue
                    self.tlog(T("📤 解出 {p}（{s:.0f} MB）", p=p["name"], s=p["size"] / 1048576))
                    start = done_bytes

                    def prog(d, t, _s=start):
                        self.tprogress(int((_s + d) * 100 / max(1, total)), T("解出分割區"))
                    payload_extract(f, p["name"], out, progress=prog)
                    with open(ok_mark, "w", encoding="utf-8") as m:
                        m.write("ok")
                    done_bytes += p["size"]
                self.tlog(T("✅ 全部 {n} 個分割區已解出：{d}", n=len(parts), d=folder))
                # 2) 進 Fastboot，動態分割區機型再進 fastbootd
                if self.dev_mode != "fastboot":
                    if self.dev_mode in ("adb", "recovery"):
                        self.run_capture(self.adb("reboot", "bootloader"), timeout=15)
                    if not self.wait_for_mode(("fastboot",), 60, T("⏳ 等待手機進入 Fastboot 模式 (最多 60 秒)...")):
                        self.tlog(T("❌ 沒有偵測到 Fastboot 裝置。請手動進入 Fastboot（關機後按住 電源＋音量下）再試一次。"))
                        return
                dynamic = bool(self._fb_var("super-partition-name"))
                if dynamic and self._fb_var("is-userspace") != "yes":
                    self.tlog(T("🔄 這支手機使用動態分割區，切換到 fastbootd（使用者空間 Fastboot）..."))
                    self.run_capture(self.fastboot("reboot", "fastboot"), timeout=20)
                    time.sleep(5)
                    if not self.wait_for_mode(("fastboot",), 90, T("⏳ 等待手機進入 fastbootd...")):
                        self.tlog(T("❌ 手機沒有進入 fastbootd，已停止。"))
                        return
                # 3) 逐一刷入；fastbootd 刷不了的（部分韌體分割區）最後回 Bootloader 再刷一次
                self.hist_start(T("用 Fastboot 刷 payload.bin"), [f])
                failed = []
                for i, p in enumerate(parts):
                    if self._closing:
                        return
                    self.tprogress(int(i * 100 / len(parts)), T("刷入 {p}（{i}/{n}）", p=p["name"], i=i + 1, n=len(parts)))
                    rc, _ = self.run_stream(self.fastboot("flash", p["name"], os.path.join(folder, p["name"] + ".img")))
                    if rc != 0:
                        failed.append(p)
                if failed and dynamic:
                    self.tlog(T("🔄 有 {n} 個分割區在 fastbootd 刷不進去，改回 Bootloader 再試：{p}",
                                n=len(failed), p="、".join(p["name"] for p in failed)))
                    self.run_capture(self.fastboot("reboot", "bootloader"), timeout=20)
                    time.sleep(5)
                    if self.wait_for_mode(("fastboot",), 90, T("⏳ 等待手機回到 Bootloader...")):
                        retry, failed = failed, []
                        for p in retry:
                            rc, _ = self.run_stream(self.fastboot("flash", p["name"], os.path.join(folder, p["name"] + ".img")))
                            if rc != 0:
                                failed.append(p)
                if failed:
                    self.tlog(T("❌ 這些分割區刷入失敗：{p}\n   手機還在 Fastboot，先不要重開機。可以再刷一次，或改用 Recovery 的 Sideload。",
                                p="、".join(p["name"] for p in failed)))
                    return
                if not ans:
                    self.tlog(T("🧹 清除資料（fastboot -w）..."))
                    self.run_stream(self.fastboot("-w"))
                self.tprogress(100, T("✅ 刷入完成"))
                self.run_capture(self.fastboot("reboot"), timeout=20)
                self.tlog(T("🎉 完整 ROM 刷入完成，手機正在重新開機。第一次開機比較久（5～10 分鐘）是正常的。\n💡 解出的鏡像在 {d}，確認開機正常後可以刪除。", d=folder))
        except PayloadError as e:
            self.tlog(T("❌ {e}", e=e))
        except Exception as e:
            log_exc()
            self.tlog(T("❌ 刷入發生錯誤：{e}", e=e))

    # ------------------------------------------------------------------ 📁 手機檔案管理
    FM_QUICK = (("📱 內部儲存", "/sdcard"), ("⬇️ Download", "/sdcard/Download"), ("📷 DCIM", "/sdcard/DCIM"),
                ("🖼 Pictures", "/sdcard/Pictures"), ("🧪 /data/local/tmp", "/data/local/tmp"))

    def build_files_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(2, weight=1)
        self.fm_path = ctk.StringVar(value=self.settings.get("fm_path", "/sdcard"))
        self.fm_items = {}
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=6, pady=(6, 2))
        bar.grid_columnconfigure(2, weight=1)
        ctk.CTkButton(bar, text="⬆", width=40, command=self.fm_up).grid(row=0, column=0, padx=(0, 4))
        ctk.CTkButton(bar, text="🔄", width=40, command=self.fm_refresh).grid(row=0, column=1, padx=(0, 4))
        ent = ctk.CTkEntry(bar, textvariable=self.fm_path)
        ent.grid(row=0, column=2, sticky="ew")
        ent.bind("<Return>", lambda _e: self.fm_refresh())
        self.fm_filter = ctk.StringVar()
        ctk.CTkEntry(bar, textvariable=self.fm_filter, width=150, placeholder_text=T("🔍 搜尋這個資料夾")).grid(
            row=0, column=3, padx=(6, 0))
        self.fm_filter.trace_add("write", lambda *_: self._fm_render())
        self.fm_sort = ("name", False)
        self._fm_all = []
        q = ctk.CTkFrame(tab, fg_color="transparent")
        q.grid(row=1, column=0, sticky="ew", padx=6, pady=(2, 4))
        for i, (label, path) in enumerate(self.FM_QUICK):
            ctk.CTkButton(q, text=T(label), height=28, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                          command=lambda p=path: self.fm_go(p)).grid(row=0, column=i, padx=(0, 4))
        box = ctk.CTkFrame(tab)
        box.grid(row=2, column=0, sticky="nsew", padx=6, pady=2)
        box.grid_columnconfigure(0, weight=1)
        box.grid_rowconfigure(0, weight=1)
        self.fm_tree = ttk.Treeview(box, columns=("size", "date"), style="Flasher.Treeview", selectmode="extended")
        self.fm_tree.heading("#0", text=T("名稱"), anchor="w", command=lambda: self._fm_sort_by("name"))
        self.fm_tree.heading("size", text=T("大小"), anchor="e", command=lambda: self._fm_sort_by("size"))
        self.fm_tree.heading("date", text=T("修改時間"), anchor="w", command=lambda: self._fm_sort_by("date"))
        self.fm_tree.column("#0", width=380, anchor="w")
        self.fm_tree.column("size", width=100, anchor="e", stretch=False)
        self.fm_tree.column("date", width=165, anchor="w", stretch=False)
        self.fm_tree.grid(row=0, column=0, sticky="nsew")
        sb = ctk.CTkScrollbar(box, command=self.fm_tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.fm_tree.configure(yscrollcommand=sb.set)
        self.fm_tree.bind("<Double-1>", self.fm_open)
        self.fm_tree.bind("<Button-3>" if sys.platform != "darwin" else "<Button-2>", self.fm_menu)
        self.fm_tree.bind("<Delete>", lambda _e: self.fm_delete())
        self._fm_enable_drag_out()
        acts = ctk.CTkFrame(tab, fg_color="transparent")
        acts.grid(row=3, column=0, sticky="ew", padx=6, pady=(4, 6))
        acts.grid_columnconfigure(tuple(range(5)), weight=1, uniform="fm")
        for i, (txt, cmd, col, hov) in enumerate((
                (T("⬇️ 下載到電腦"), self.fm_download, "#2563EB", "#1D4ED8"),
                (T("⬆️ 上傳檔案"), self.fm_upload, "#16A085", "#12876F"),
                (T("📁 新資料夾"), self.fm_mkdir, C_GRAY_BTN, C_GRAY_HOVER),
                (T("✏️ 重新命名"), self.fm_rename, C_GRAY_BTN, C_GRAY_HOVER),
                (T("🗑️ 刪除"), self.fm_delete, "#DC2626", "#B91C1C"))):
            ctk.CTkButton(acts, text=txt, height=34, fg_color=col, hover_color=hov, command=cmd).grid(
                row=0, column=i, padx=3, sticky="ew")
        self.fm_status = ctk.CTkLabel(tab, text=T("💡 雙擊資料夾進入；雙擊檔案會下載並打開；也可以把電腦的檔案直接拖進來上傳"),
                                      text_color=C_MUTED, anchor="w")
        self.fm_status.grid(row=4, column=0, sticky="ew", padx=10, pady=(0, 4))
        self.apply_listbox_theme()
        self.after(100, self.fm_refresh)

    def _fm_enable_drag_out(self):
        """從清單拖到桌面／檔案總管：先把檔案下載到暫存資料夾，再交給系統（只限 200 MB 以內的檔案）"""
        if not self.dnd_ok:
            return
        try:
            from tkinterdnd2 import DND_FILES, COPY
            self.fm_tree.drag_source_register(1, DND_FILES)
            self.fm_tree.dnd_bind("<<DragInitCmd>>", lambda e: self._fm_drag_init(e, DND_FILES, COPY))
        except Exception:
            log_exc(logging.DEBUG)

    def _fm_drag_init(self, _event, dnd_files, copy):
        sel = [it for it in self._fm_selected() if it["kind"] == "file"]
        if not sel or not self._fm_ready():
            return None
        if sum(it["size"] for it in sel) > 200 * 1048576:
            self.fm_status.configure(text=T("⚠️ 檔案超過 200 MB，請用「⬇️ 下載到電腦」"))
            return None
        cache = os.path.join(tempfile.gettempdir(), "flasher_drag", uuid.uuid4().hex[:8])
        os.makedirs(cache, exist_ok=True)
        paths = []
        self.fm_status.configure(text=T("⏳ 準備拖出的檔案..."))
        self.update_idletasks()
        for it in sel:
            remote = self._fm_join(self.fm_path.get(), it["name"])
            local = os.path.join(cache, it["name"])
            if remote.isascii():
                r = self.run_capture(self.adb("pull", remote, local), timeout=300)
                ok = r.returncode == 0 or os.path.isfile(local)
            else:
                tmp = self._fm_join(self.fm_path.get(), ".flasher_dl_" + uuid.uuid4().hex[:8])
                ok = False
                if self.adb_shell_script("mv " + shlex.quote(remote) + " " + shlex.quote(tmp), timeout=30)[0] == 0:
                    try:
                        if tmp.isascii():
                            self.run_capture(self.adb("pull", tmp, local), timeout=300)
                            ok = os.path.isfile(local)
                    finally:
                        self.adb_shell_script("mv " + shlex.quote(tmp) + " " + shlex.quote(remote), timeout=30)
            if ok:
                paths.append(local)
        self.fm_status.configure(text=T("📂 拖到想放的地方就會複製過去"))
        if not paths:
            return None
        return (copy, dnd_files, tuple(paths))

    def _fm_ready(self):
        if self.dev_mode not in ("adb", "recovery"):
            self.fm_status.configure(text=T("⚠️ 手機要開機進系統（或在 Recovery）才能管理檔案"))
            return False
        return True

    @staticmethod
    def _fm_join(base, name):
        return (base.rstrip("/") + "/" + name) if base != "/" else "/" + name

    def fm_go(self, path):
        self.fm_path.set(path)
        self.fm_refresh()

    def fm_up(self):
        p = self.fm_path.get().rstrip("/")
        self.fm_go(p.rsplit("/", 1)[0] or "/")

    def fm_refresh(self):
        if not self._fm_ready():
            return
        path = self.fm_path.get().strip() or "/sdcard"
        self.settings["fm_path"] = path

        def task():
            _rc, out = self.adb_shell_script("ls -lA " + shlex.quote(path.rstrip("/") + "/"), timeout=30)
            items, errs = parse_ls_la(out)
            self.ui(lambda: self._fm_fill(path, items, errs))
        threading.Thread(target=task, daemon=True).start()

    def _fm_fill(self, path, items, errs):
        self._fm_all = items
        self._fm_errs = errs
        self._fm_shown_path = path
        self._fm_render()

    def _fm_sort_by(self, key):
        cur, desc = self.fm_sort
        self.fm_sort = (key, not desc if cur == key else key != "name")  # 大小、時間第一次點是由大到小／由新到舊
        self._fm_render()

    def _fm_render(self):
        if not self.__dict__.get("fm_tree"):
            return
        items = list(getattr(self, "_fm_all", []))
        q = self.fm_filter.get().strip().lower()
        if q:
            items = [it for it in items if q in it["name"].lower()]
        key, desc = self.fm_sort
        keyf = {"name": lambda x: x["name"].lower(), "size": lambda x: x["size"], "date": lambda x: x["date"]}[key]
        items.sort(key=keyf, reverse=desc)
        items.sort(key=lambda x: x["kind"] == "file")  # 資料夾永遠排在前面（穩定排序，保留上面的順序）
        arrow = " ▼" if desc else " ▲"
        for col, k, label in (("#0", "name", "名稱"), ("size", "size", "大小"), ("date", "date", "修改時間")):
            self.fm_tree.heading(col, text=T(label) + (arrow if k == key else ""))
        self.fm_tree.delete(*self.fm_tree.get_children())
        self.fm_items = {}
        path = getattr(self, "_fm_shown_path", self.fm_path.get())
        errs = getattr(self, "_fm_errs", [])
        for it in items:
            icon = "📁 " if it["kind"] == "dir" else ("🔗 " if it["kind"] == "link" else "📄 ")
            size = "" if it["kind"] != "file" else human_size(it["size"])
            iid = self.fm_tree.insert("", "end", text=icon + it["name"], values=(size, it["date"]))
            self.fm_items[iid] = it
        msg = T("📂 {p}：{n} 個項目", p=path, n=len(items)) + (T("（搜尋「{q}」，共 {t} 個）", q=q, t=len(self._fm_all)) if q else "")
        if errs and not self._fm_all:
            msg = T("⚠️ 讀不到這個資料夾：{e}", e=errs[0])
        self.fm_status.configure(text=msg)

    def _fm_selected(self):
        return [self.fm_items[i] for i in self.fm_tree.selection() if i in self.fm_items]

    def fm_open(self, _e=None):
        sel = self._fm_selected()
        if not sel:
            return
        it = sel[0]
        path = self._fm_join(self.fm_path.get(), it["name"])
        if it["kind"] in ("dir", "link"):
            self.fm_go(path)
            return
        dest = os.path.join(get_exe_dir(), "phone_files")
        os.makedirs(dest, exist_ok=True)
        self._fm_pull([path], dest, open_after=os.path.join(dest, it["name"]))

    def fm_download(self):
        sel = self._fm_selected()
        if not sel:
            messagebox.showinfo(T("下載到電腦"), T("請先在清單選擇要下載的檔案或資料夾（可以按住 Ctrl 多選）。"))
            return
        dest = filedialog.askdirectory(title=T("存到電腦的哪個資料夾？"), initialdir=self.last_dir("fm_dl"))
        if not dest:
            return
        try:
            self.remember_dir("fm_dl", os.path.join(dest, "x"))
        except Exception:
            log_exc(logging.DEBUG)
        self._fm_pull([self._fm_join(self.fm_path.get(), it["name"]) for it in sel], dest)

    def _fm_pull(self, remotes, dest, open_after=None):
        if not self._fm_ready():
            return

        def task():
            try:
                with self.busy():
                    bad = []
                    for r in remotes:
                        self.tlog(T("⬇️ 下載 {p}", p=r))
                        name = r.rstrip("/").rsplit("/", 1)[-1]
                        local = os.path.join(dest, name)
                        if r.isascii():
                            total = self._fm_remote_size(r)
                            rc, _ = self._fm_with_progress(lambda: self.run_stream(self.adb("pull", r, dest)),
                                                           local, lambda: self._local_size(local), T("下載"), total=total)
                        else:
                            # 中文等路徑：在手機上暫時改成英文名字（同一個資料夾，瞬間完成），下載完再改回來
                            parent = r.rstrip("/").rsplit("/", 1)[0] or "/"
                            tmp_name = ".flasher_dl_" + uuid.uuid4().hex[:8]
                            tmp = self._fm_join(parent, tmp_name)
                            mrc, err = self.adb_shell_script("mv " + shlex.quote(r) + " " + shlex.quote(tmp), timeout=60)
                            if mrc != 0:
                                self.tlog(T("❌ 下載失敗：{p}（{e}）", p=r, e=err or mrc))
                                bad.append(r)
                                continue
                            try:
                                if tmp.isascii():
                                    rc, _ = self.run_stream(self.adb("pull", tmp, os.path.join(dest, tmp_name)))
                                else:  # 上層資料夾也是中文：一樣先搬到英文的暫存位置
                                    tmp2 = "/sdcard/" + tmp_name
                                    self.adb_shell_script("mv " + shlex.quote(tmp) + " " + shlex.quote(tmp2), timeout=60)
                                    try:
                                        rc, _ = self.run_stream(self.adb("pull", tmp2, os.path.join(dest, tmp_name)))
                                    finally:
                                        self.adb_shell_script("mv " + shlex.quote(tmp2) + " " + shlex.quote(tmp), timeout=60)
                            finally:
                                brc, err = self.adb_shell_script("mv " + shlex.quote(tmp) + " " + shlex.quote(r), timeout=60)
                                if brc != 0:
                                    self.tlog(T("⚠️ 沒能把手機上的檔名改回來，請手動改回：{a} → {b}", a=tmp, b=name))
                            got = os.path.join(dest, tmp_name)
                            if os.path.exists(got):
                                if os.path.exists(local):
                                    local = os.path.join(dest, f"{os.path.splitext(name)[0]}_{timestamp()}{os.path.splitext(name)[1]}")
                                os.replace(got, local)
                        if rc != 0 and not os.path.exists(local):
                            self.tlog(T("❌ 下載失敗：{p}", p=r))
                            bad.append(r)
                        elif rc != 0:
                            self.tlog(T("💡 adb 回報了錯誤碼，但檔案已經在電腦上：{f}", f=local))
                    if bad and len(bad) == len(remotes):
                        return
                    self.tlog(T("✅ 已下載到：{d}", d=dest) if not bad else
                              T("⚠️ 部分下載完成（{n} 個失敗），存在：{d}", n=len(bad), d=dest))
                if open_after and os.path.exists(open_after):
                    open_path(open_after)
                elif not open_after:
                    open_path(dest)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 下載發生錯誤：{e}", e=e))
        threading.Thread(target=task, daemon=True).start()

    def fm_upload(self, files=None):
        if not self._fm_ready():
            return
        files = files or list(filedialog.askopenfilenames(title=T("選擇要上傳到手機的檔案"), initialdir=self.last_dir("fm_up")))
        if not files:
            return
        try:
            self.remember_dir("fm_up", files[0])
        except Exception:
            log_exc(logging.DEBUG)
        target = self.fm_path.get().rstrip("/") + "/"

        def task():
            try:
                with self.busy():
                    ok, bad = 0, []
                    for f in files:
                        name = os.path.basename(f.rstrip("/\\"))
                        self.tlog(T("⬆️ 上傳 {f} → {t}", f=name, t=target))
                        if name.isascii():
                            rc, _ = self._fm_with_progress(lambda: self.run_stream(self.adb("push", f, target)),
                                                           f, lambda: self._fm_remote_size(target + name), T("上傳"))
                        else:
                            # 中文等檔名：先用英文暫存名傳上去，再在手機上改回原本的名字
                            tmp = target + ".flasher_up_" + uuid.uuid4().hex[:8]
                            rc, _ = self._fm_with_progress(lambda: self.run_stream(self.adb("push", f, tmp)),
                                                           f, lambda: self._fm_remote_size(tmp), T("上傳"))
                            if rc == 0 or self._fm_remote_size(tmp) == self._local_size(f):
                                mrc, err = self.adb_shell_script(
                                    "mv -f " + shlex.quote(tmp) + " " + shlex.quote(target + name), timeout=60)
                                if mrc != 0:
                                    self.tlog(T("❌ 檔案已傳到手機，但改名失敗：{e}", e=err or mrc))
                                    self.adb_shell_script("rm -rf " + shlex.quote(tmp), timeout=60)
                                rc = mrc
                            else:
                                self.adb_shell_script("rm -rf " + shlex.quote(tmp), timeout=60)
                        if rc != 0 and self._fm_remote_size(target + name) == self._local_size(f):
                            # Windows 上的 adb 有時檔案已經傳完（例如中文檔名）卻回傳錯誤碼：核對手機上的大小，一樣就算成功
                            self.tlog(T("💡 adb 回報了錯誤碼，但手機上的檔案大小核對正確，視為成功"))
                            rc = 0
                        if rc != 0:
                            self.tlog(T("❌ 上傳失敗：{f}", f=f))
                            bad.append(f)
                        else:
                            ok += 1
                    if bad:
                        self.tlog(T("⚠️ 上傳完成 {ok} 個，失敗 {n} 個", ok=ok, n=len(bad)))
                    else:
                        self.tlog(T("✅ 上傳完成（{n} 個）", n=len(files)))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 上傳發生錯誤：{e}", e=e))
            self.ui(self.fm_refresh)
        threading.Thread(target=task, daemon=True).start()

    def _fm_with_progress(self, run, local, get_size, label, total=None):
        """一邊執行 adb push/pull，一邊每秒查已傳的大小，顯示進度、速度與剩餘時間（資料夾不顯示百分比）"""
        total = total if total is not None else self._local_size(local)
        if not total:
            return run()
        stop = threading.Event()
        name = os.path.basename(str(local).rstrip("/\\"))
        t0 = time.time()

        def poll():
            while not stop.wait(1.0):
                try:
                    done = get_size() or 0
                except Exception:
                    done = 0
                el = max(0.1, time.time() - t0)
                speed = done / el
                left = (total - done) / speed if speed > 0 else 0
                self.tprogress(min(99, int(done * 100 / total)),
                               T("{l} {n}：{d:.1f}/{t:.1f} MB · {s:.1f} MB/s · 剩 {r:.0f} 秒", l=label, n=name,
                                 d=done / 1048576, t=total / 1048576, s=speed / 1048576, r=left))
        th = threading.Thread(target=poll, daemon=True)
        th.start()
        try:
            return run()
        finally:
            stop.set()
            self.tprogress(100, T("{l}完成", l=label))

    @staticmethod
    def _local_size(path):
        try:
            return os.path.getsize(path) if os.path.isfile(path) else None
        except OSError:
            return None

    def adb_shell_script(self, script, timeout=60):
        """用標準輸入把指令（UTF-8）送給手機的 sh 執行，回傳 (返回碼, 輸出文字)。
        中文等非英文的路徑不經過 adb 的命令列參數，Windows 上不會變成亂碼或找不到檔案。"""
        marker = "__FLASHER_RC__"
        proc = subprocess.Popen(self.adb("shell"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, **self.popen_kwargs())
        try:
            data = (script + f"\necho {marker}$?\nexit\n").encode("utf-8")
            out, _ = proc.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill_proc(proc)
            return -1, T("逾時")
        text = out.decode("utf-8", "replace").replace("\r\n", "\n")
        m = re.search(marker + r"(\d+)\s*$", text)
        rc = int(m.group(1)) if m else (proc.returncode or 1)
        if m:
            text = text[:m.start()]
        return rc, text.strip()

    def _fm_remote_size(self, remote):
        """手機上檔案的大小（位元組）；讀不到回傳 None"""
        try:
            rc, out = self.adb_shell_script("stat -c %s " + shlex.quote(remote), timeout=20)
            out = out.strip()
            return int(out) if rc == 0 and out.isdigit() else None
        except Exception:
            log_exc(logging.DEBUG)
            return None

    def _fm_shell(self, cmd, done_msg):
        def task():
            rc, err = self.adb_shell_script(cmd, timeout=120)
            if rc != 0 or err:
                self.tlog(T("❌ 失敗：{e}", e=err or rc))
            else:
                self.tlog(done_msg)
            self.ui(self.fm_refresh)
        threading.Thread(target=task, daemon=True).start()

    def fm_mkdir(self):
        if not self._fm_ready():
            return
        name = ctk.CTkInputDialog(title=T("新資料夾"), text=T("資料夾名稱：")).get_input()
        if not name or "/" in name:
            return
        p = self._fm_join(self.fm_path.get(), name.strip())
        self._fm_shell("mkdir -p " + shlex.quote(p), T("📁 已建立：{p}", p=p))

    def fm_rename(self):
        sel = self._fm_selected()
        if len(sel) != 1 or not self._fm_ready():
            messagebox.showinfo(T("重新命名"), T("請選擇一個要重新命名的項目。"))
            return
        old = sel[0]["name"]
        dlg = ctk.CTkInputDialog(title=T("重新命名"), text=T("新名稱（原本：{n}）：", n=old))
        new = (dlg.get_input() or "").strip()
        if not new or new == old or "/" in new:
            return
        base = self.fm_path.get()
        self._fm_shell("mv " + shlex.quote(self._fm_join(base, old)) + " " + shlex.quote(self._fm_join(base, new)),
                       T("✏️ 已重新命名：{a} → {b}", a=old, b=new))

    def fm_delete(self):
        sel = self._fm_selected()
        if not sel or not self._fm_ready():
            return
        names = "\n".join("• " + it["name"] for it in sel[:12]) + ("\n…" if len(sel) > 12 else "")
        if not messagebox.askyesno(T("刪除"), T("確定要從手機刪除這 {n} 個項目嗎？資料夾會連同裡面的檔案一起刪除，刪了救不回來。\n\n{l}",
                                                n=len(sel), l=names), icon="warning"):
            return
        base = self.fm_path.get()
        cmd = "rm -rf " + " ".join(shlex.quote(self._fm_join(base, it["name"])) for it in sel)
        self._fm_shell(cmd, T("🗑️ 已刪除 {n} 個項目", n=len(sel)))

    def fm_menu(self, event):
        row = self.fm_tree.identify_row(event.y)
        if row and row not in self.fm_tree.selection():
            self.fm_tree.selection_set(row)
        one = len(self.fm_tree.selection()) == 1
        some = bool(self.fm_tree.selection())
        self._popup(event, [
            (T("開啟"), self.fm_open, one),
            (T("⬇️ 下載到電腦"), self.fm_download, some),
            (T("⬆️ 上傳檔案"), self.fm_upload, True),
            None,
            (T("📁 新資料夾"), self.fm_mkdir, True),
            (T("✏️ 重新命名"), self.fm_rename, one),
            (T("🗑️ 刪除"), self.fm_delete, some),
            None,
            (T("複製路徑"), lambda: (self.clipboard_clear(), self.clipboard_append(
                "\n".join(self._fm_join(self.fm_path.get(), it["name"]) for it in self._fm_selected()))), some),
            (T("🔄 重新整理"), self.fm_refresh, True),
        ])

    # ------------------------------------------------------------------ 🖥️ 螢幕投影與控制（scrcpy）
    SCRCPY_MODES = (
        ("一般：看畫面＋用滑鼠鍵盤操作", []),
        ("只看不操作", ["--no-control"]),
        ("關掉手機螢幕操作（省電、手機螢幕壞掉時）", ["--turn-screen-off", "--stay-awake"]),
        ("錄影存檔（同時顯示畫面）", None),
    )

    def _scrcpy_options(self):
        """投影設定視窗：方式、聲音、畫面大小、畫質；選擇會記住。回傳 (方式索引, 額外參數) 或 None"""
        saved = self.settings.get("scrcpy_opts") or {}
        win = ctk.CTkToplevel(self)
        win.title(T("螢幕投影"))
        win.transient(self)
        win.grab_set()
        modes = [T(n) for n, _a in self.SCRCPY_MODES]
        sizes = [T("原始大小"), "1920", "1280", "1024", "800"]
        rates = [T("自動"), "16M", "8M", "4M", "2M"]
        v_mode = ctk.StringVar(value=modes[min(saved.get("mode", 0), len(modes) - 1)])
        v_audio = ctk.BooleanVar(value=saved.get("audio", True))
        v_size = ctk.StringVar(value=saved.get("size", sizes[0]) if saved.get("size", sizes[0]) in sizes else sizes[0])
        v_rate = ctk.StringVar(value=saved.get("rate", rates[0]) if saved.get("rate", rates[0]) in rates else rates[0])
        v_awake = ctk.BooleanVar(value=saved.get("awake", True))
        v_top = ctk.BooleanVar(value=saved.get("top", False))
        frm = ctk.CTkFrame(win, fg_color="transparent")
        frm.pack(padx=18, pady=14, fill="both")
        rows = ((T("方式"), ctk.CTkOptionMenu(frm, values=modes, variable=v_mode, width=330)),
                (T("畫面大小（長邊）"), ctk.CTkOptionMenu(frm, values=sizes, variable=v_size, width=140)),
                (T("畫質（位元率）"), ctk.CTkOptionMenu(frm, values=rates, variable=v_rate, width=140)))
        for i, (lab, w) in enumerate(rows):
            ctk.CTkLabel(frm, text=lab, anchor="w").grid(row=i, column=0, sticky="w", pady=4, padx=(0, 10))
            w.grid(row=i, column=1, sticky="w", pady=4)
        ctk.CTkCheckBox(frm, text=T("把手機的聲音也傳到電腦（Android 11 以上）"), variable=v_audio).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(8, 2))
        ctk.CTkCheckBox(frm, text=T("投影時手機不休眠"), variable=v_awake).grid(row=4, column=0, columnspan=2, sticky="w", pady=2)
        ctk.CTkCheckBox(frm, text=T("視窗保持在最上層"), variable=v_top).grid(row=5, column=0, columnspan=2, sticky="w", pady=2)
        ctk.CTkLabel(frm, text=T("💡 畫面卡頓時，把畫面大小調小、畫質調低。"), text_color=C_MUTED).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))
        result = {}

        def ok():
            result["v"] = True
            win.destroy()
        bar = ctk.CTkFrame(win, fg_color="transparent")
        bar.pack(fill="x", padx=18, pady=(0, 14))
        ctk.CTkButton(bar, text=T("🖥️ 開始投影"), command=ok).pack(side="left")
        ctk.CTkButton(bar, text=T("取消"), width=80, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=win.destroy).pack(side="left", padx=8)
        self.wait_window(win)
        if not result:
            return None
        idx = modes.index(v_mode.get())
        self.settings["scrcpy_opts"] = {"mode": idx, "audio": v_audio.get(), "size": v_size.get(), "rate": v_rate.get(),
                                        "awake": v_awake.get(), "top": v_top.get()}
        self.save_settings()
        extra = []
        if not v_audio.get():
            extra.append("--no-audio")
        if v_size.get().isdigit():
            extra += ["--max-size", v_size.get()]
        if v_rate.get() != rates[0]:
            extra += ["--video-bit-rate", v_rate.get()]
        if v_awake.get() and "--stay-awake" not in (self.SCRCPY_MODES[idx][1] or []):
            extra.append("--stay-awake")
        if v_top.get():
            extra.append("--always-on-top")
        return idx, extra

    def find_scrcpy(self):
        folder = os.path.join(get_exe_dir(), "scrcpy")
        if IS_WIN and os.path.isdir(folder):
            for dirpath, _d, files in os.walk(folder):
                if "scrcpy.exe" in files:
                    return os.path.join(dirpath, "scrcpy.exe")
        return shutil.which("scrcpy")

    def start_scrcpy(self):
        if not self.require_mode(("adb",), T("螢幕投影")):
            return
        exe = self.find_scrcpy()
        if not exe:
            if not IS_WIN:
                messagebox.showinfo(T("螢幕投影"), T("請先安裝 scrcpy（例如 sudo apt install scrcpy 或 brew install scrcpy），再按一次。"))
                return
            if not messagebox.askyesno(T("螢幕投影"), T("第一次使用要下載 scrcpy（開源投影工具，約 10 MB，從 GitHub 官方 Releases 下載）。要下載嗎？")):
                return
            threading.Thread(target=self._download_scrcpy, daemon=True).start()
            return
        opts = self._scrcpy_options()
        if opts is None:
            return
        idx, extra_opts = opts
        extra = self.SCRCPY_MODES[idx][1]
        if extra is not None:
            extra = list(extra) + extra_opts
        if extra is None:
            out = filedialog.asksaveasfilename(title=T("錄影存到哪裡？"), defaultextension=".mp4",
                                               initialfile=f"screen_{timestamp()}.mp4", filetypes=[("MP4", "*.mp4")])
            if not out:
                return
            extra = ["--record", out] + extra_opts
        args = [exe, "--window-title", T("手機畫面 - 刷機小幫手")] + extra
        if self.dev_serial:
            args[1:1] = ["-s", self.dev_serial]
        env = self._clean_env()
        adb = self.get_tool_cmd("adb")
        if os.path.isfile(adb):
            env["ADB"] = adb  # 跟本程式用同一個 adb，避免兩個版本互相搶連線
        try:
            proc = subprocess.Popen(args, cwd=os.path.dirname(exe) or None, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                    **self.popen_kwargs())
        except Exception as e:
            log_exc()
            self.log(T("❌ 無法啟動 scrcpy：{e}", e=e))
            return
        self.log(T("🖥️ 已開啟手機畫面視窗（關掉視窗就結束）"))

        def watch():
            out = proc.communicate()[0] or ""
            if proc.returncode not in (0, None):
                tail = "\n".join(out.strip().splitlines()[-6:])
                self.tlog(T("❌ scrcpy 結束（返回碼 {rc}）：\n{t}", rc=proc.returncode, t=tail))
        threading.Thread(target=watch, daemon=True).start()

    def _download_scrcpy(self):
        try:
            with self.busy():
                req = urllib.request.Request("https://api.github.com/repos/Genymobile/scrcpy/releases/latest",
                                             headers={"Accept": "application/vnd.github+json", "User-Agent": "FlasherTool"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = json.load(resp)
                asset = next((a for a in data.get("assets", [])
                              if a["name"].startswith("scrcpy-win64-") and a["name"].endswith(".zip")), None)
                if not asset:
                    self.tlog(T("❌ 找不到 Windows 版 scrcpy，請到 {u} 手動下載。", u=data.get("html_url", "GitHub")))
                    return
                folder = os.path.join(get_exe_dir(), "scrcpy")
                os.makedirs(folder, exist_ok=True)
                zpath = os.path.join(folder, asset["name"])
                self.tlog(T("🌐 下載 {n}（{s:.1f} MB）", n=asset["name"], s=asset.get("size", 0) / 1048576))
                urllib.request.urlretrieve(asset["browser_download_url"], zpath,
                                           reporthook=self._make_reporthook(T("下載 scrcpy")))
                expected = (asset.get("digest") or "").removeprefix("sha256:").lower()
                if expected and file_sha256(zpath) != expected:
                    os.remove(zpath)
                    self.tlog(T("❌ SHA-256 校驗不符，檔案可能損毀，已刪除，請重新下載"))
                    return
                with zipfile.ZipFile(zpath) as z:
                    real = os.path.realpath(folder)
                    for it in z.infolist():
                        t = os.path.realpath(os.path.join(folder, it.filename))
                        if t.startswith(real + os.sep):
                            z.extract(it, folder)
                os.remove(zpath)
                self.tprogress(100, T("✅ 下載完成"))
                self.tlog(T("✅ scrcpy 已安裝：{d}", d=folder))
            self.ui(self.start_scrcpy)
        except Exception as e:
            log_exc()
            self.tlog(T("❌ 下載 scrcpy 失敗：{e}", e=e))

    # ------------------------------------------------------------------ 🧹 小米／HyperOS 一鍵精簡（不用 Root，可以恢復）
    def show_debloat(self):
        if not self.require_mode(("adb",), T("小米／HyperOS 精簡")):
            return

        def task():
            rc, out = self.adb_shell_script("pm list packages", timeout=60)
            installed = {ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.startswith("package:")}
            rc2, out2 = self.adb_shell_script("pm list packages -u", timeout=60)
            all_pkgs = {ln.split(":", 1)[1].strip() for ln in out2.splitlines() if ln.startswith("package:")}
            self.ui(lambda: self._debloat_dialog(installed, all_pkgs))
        threading.Thread(target=task, daemon=True).start()

    def _debloat_dialog(self, installed, all_pkgs):
        removed_before = set((self.settings.get("debloated") or {}).get(self.dev_serial or "", []))
        present = [d for d in XIAOMI_DEBLOAT if d[0] in installed]
        restorable = sorted((removed_before | {d[0] for d in XIAOMI_DEBLOAT}) & (all_pkgs - installed))
        win = ctk.CTkToplevel(self)
        win.title(T("小米／HyperOS 精簡"))
        win.transient(self)
        win.geometry("620x620")
        ctk.CTkLabel(win, text=T("勾選要移除的預載 App（只移除這個使用者，不用 Root；系統檔案還在，隨時可以一鍵恢復）。\n「建議」是廣告、分析、回饋這類；「可選」是你可能還在用的 App，確認不用再勾。"),
                     justify="left", anchor="w", wraplength=580).pack(fill="x", padx=14, pady=(12, 6))
        box = ctk.CTkScrollableFrame(win)
        box.pack(fill="both", expand=True, padx=14, pady=4)
        vars_ = []
        if not present:
            ctk.CTkLabel(box, text=T("這支手機上沒有清單裡的預載 App（可能已經精簡過，或不是小米／HyperOS）。"),
                         text_color=C_MUTED, wraplength=540, justify="left").pack(anchor="w", pady=8)
        for pkg, name, desc, level in present:
            v = ctk.BooleanVar(value=(level == "rec"))
            tag = T("建議") if level == "rec" else T("可選")
            cb = ctk.CTkCheckBox(box, text=f"[{tag}] {T(name)} — {T(desc)}", variable=v)
            cb.pack(anchor="w", pady=(4, 0))
            ctk.CTkLabel(box, text=pkg, text_color=C_MUTED, font=ctk.CTkFont(size=11)).pack(anchor="w", padx=(28, 0))
            vars_.append((pkg, name, v))
        bar = ctk.CTkFrame(win, fg_color="transparent")
        bar.pack(fill="x", padx=14, pady=(6, 12))

        def do_remove():
            pkgs = [(p, n) for p, n, v in vars_ if v.get()]
            if not pkgs:
                return
            names = "\n".join("• " + T(n) for _p, n in pkgs[:15]) + ("\n…" if len(pkgs) > 15 else "")
            if not messagebox.askyesno(T("小米／HyperOS 精簡"), T("要移除這 {n} 個預載 App 嗎？之後可以在這裡按「恢復」裝回來。\n\n{l}", n=len(pkgs), l=names), parent=win):
                return
            win.destroy()
            self._debloat_run([p for p, _n in pkgs], remove=True)

        def do_restore():
            if not restorable:
                messagebox.showinfo(T("小米／HyperOS 精簡"), T("沒有需要恢復的 App。"), parent=win)
                return
            if not messagebox.askyesno(T("小米／HyperOS 精簡"), T("要把這 {n} 個被移除的預載 App 裝回來嗎？\n\n{l}",
                                                               n=len(restorable), l="\n".join("• " + p for p in restorable[:15])), parent=win):
                return
            win.destroy()
            self._debloat_run(restorable, remove=False)
        ctk.CTkButton(bar, text=T("🧹 移除勾選的"), fg_color="#DC2626", hover_color="#B91C1C", command=do_remove).pack(side="left")
        ctk.CTkButton(bar, text=T("↩ 恢復（{n}）", n=len(restorable)), fg_color="#2563EB", hover_color="#1D4ED8",
                      command=do_restore).pack(side="left", padx=8)
        ctk.CTkButton(bar, text=T("關閉"), width=80, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=win.destroy).pack(side="right")

    def _debloat_run(self, pkgs, remove=True):
        serial = self.dev_serial or ""

        def task():
            ok, bad = [], []
            try:
                with self.busy():
                    for i, p in enumerate(pkgs):
                        self.tprogress(int(i * 100 / len(pkgs)), T("精簡中") if remove else T("恢復中"))
                        cmd = ("pm uninstall -k --user 0 " if remove else "cmd package install-existing ") + shlex.quote(p)
                        rc, out = self.adb_shell_script(cmd, timeout=60)
                        if rc == 0 and ("Success" in out or "installed for user" in out or not remove):
                            ok.append(p)
                            self.tlog(("🧹 " if remove else "↩ ") + p)
                        else:
                            bad.append(p)
                            self.tlog(T("⚠️ {p}：{e}", p=p, e=out or rc))
                    self.tprogress(100, T("✅ 完成"))
                rec = set((self.settings.get("debloated") or {}).get(serial, []))
                rec = (rec | set(ok)) if remove else (rec - set(ok))
                self.settings.setdefault("debloated", {})[serial] = sorted(rec)
                self.save_settings()
                self.tlog(T("✅ 已移除 {n} 個預載 App；有問題隨時可以在「🧹 小米精簡」按「恢復」。", n=len(ok)) if remove
                          else T("✅ 已恢復 {n} 個 App。", n=len(ok)))
                if bad:
                    self.tlog(T("⚠️ {n} 個沒有成功（有些系統 App 不允許移除）：{l}", n=len(bad), l="、".join(bad)))
                if self.__dict__.get("_built_apps"):
                    self.ui(self.refresh_packages)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 發生錯誤：{e}", e=e))
        threading.Thread(target=task, daemon=True).start()

    # ------------------------------------------------------------------ 🧾 一鍵產生問題回報
    def quick_report(self):
        """不用選位置：直接存到程式資料夾的 reports，打開資料夾，並把摘要複製到剪貼簿"""
        folder = os.path.join(get_exe_dir(), "reports")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"flasher_report_{timestamp()}.zip")
        di = self.device_info or {}
        summary = "\n".join([
            f"{APP_TITLE} v{APP_VERSION}",
            f"Windows/OS: {platform.platform()}",
            f"手機: {di.get('model', '-')} ({di.get('codename', '-')}) Android {di.get('android', '-')}  模式: {self.dev_mode}",
            "最近的日誌：",
            *self.log_box.get("1.0", "end").rstrip().splitlines()[-25:],
        ])
        self._write_diag_zip(path, extra={"summary.txt": summary})
        try:
            self.clipboard_clear()
            self.clipboard_append(summary)
        except Exception:
            log_exc(logging.DEBUG)
        self.log(T("🧾 問題回報已產生：{p}\n   摘要（版本、手機、最近 25 行日誌）已複製，可以直接貼給我；需要完整資料再附上這個 zip。", p=path))
        open_path(folder)

    def easy_rom_to_recovery(self):
        """刷 ROM 的 ②：重啟到 Recovery 並說明怎麼進 Sideload 畫面"""
        if self.dev_mode == "sideload":
            messagebox.showinfo(T("重啟到 Recovery"), T("手機已經在 Sideload 畫面，可以直接按「③ Sideload 刷入 ROM」。"))
            return
        if self.dev_mode in ("adb", "recovery", "fastboot"):
            if self.dev_mode != "recovery":
                self.reboot_to("recovery")
            self.show_sideload_guide()
        else:
            messagebox.showwarning(T("重啟到 Recovery"), T("未偵測到裝置，請先連接手機。"))

    def show_connect_help(self):
        """偵測不到手機時的檢查清單，附上常用的修復按鈕"""
        win = ctk.CTkToplevel(self)
        win.title(T("偵測不到手機？"))
        win.transient(self)
        text = T(
            "請依序檢查：\n\n"
            "1. 手機在系統畫面時：設定 → 關於手機 → 連點「版本號碼」7 次開啟開發人員選項，"
            "再到開發人員選項開啟「USB 偵錯」。\n"
            "2. 接上電腦後，手機會跳出「允許 USB 偵錯嗎？」，請勾選「一律允許」再按允許。\n"
            "3. 下拉通知列，把 USB 用途改成「檔案傳輸」，不要用「僅充電」。\n"
            "4. 換一條傳輸線（很多線只能充電），並改插電腦背面的 USB 孔，避開 USB Hub。\n"
            "5. 手機在 Fastboot／Recovery 模式卻偵測不到：多半是 Windows 缺驅動，按下面「檢查 USB 驅動」。\n"
            "6. 還是不行：按「匯出診斷報告」，把檔案傳給開發者。"
        )
        ctk.CTkLabel(win, text=text, justify="left", anchor="w", wraplength=520).pack(padx=18, pady=(16, 10), fill="x")
        bar = ctk.CTkFrame(win, fg_color="transparent")
        bar.pack(fill="x", padx=18, pady=(0, 16))
        ctk.CTkButton(bar, text=T("🔌 檢查 USB 驅動"), width=140,
                      command=lambda: (win.destroy(), self.check_usb_driver())).pack(side="left")
        ctk.CTkButton(bar, text=T("🔄 重新偵測"), width=110, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=lambda: (win.destroy(), self.refresh_device_info())).pack(side="left", padx=6)
        ctk.CTkButton(bar, text=T("🧾 匯出診斷報告"), width=140, fg_color="#475569", hover_color="#334155",
                      command=lambda: (win.destroy(), self.export_diagnostics())).pack(side="left")
        win.after(150, win.lift)

    def open_error_log(self):
        """開啟錯誤日誌檔（還沒有任何紀錄時開啟資料夾）"""
        path = error_log_file()
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            self.log(T("📂 錯誤日誌：{p}", p=path))
            open_path(path)
        else:
            folder = os.path.dirname(path)
            os.makedirs(folder, exist_ok=True)
            self.log(T("📂 目前沒有錯誤紀錄，日誌會寫在：{p}", p=path))
            open_path(folder)

    def report_callback_exception(self, etype, exc, tb):
        """按鈕、計時器等介面事件裡沒被抓到的錯誤：以前只印到看不到的主控台，現在記到錯誤日誌並在畫面上提示"""
        _errlog.error("介面事件沒被抓到的錯誤 %s: %s", etype.__name__, exc, exc_info=(etype, exc, tb))
        try:
            self.log(T("❌ 程式內部錯誤：{e}（詳細內容已記到錯誤日誌）", e=f"{etype.__name__}: {exc}"))
        except Exception:
            pass

    def export_diagnostics(self):
        """把版本、系統、裝置資訊、偵測紀錄、刷機紀錄與日誌打包成一個 zip，回報問題用"""
        path = filedialog.asksaveasfilename(
            initialdir=self.last_dir("diag"), initialfile=f"flasher_diag_{timestamp()}.zip",
            defaultextension=".zip", filetypes=[("ZIP", "*.zip")], title=T("匯出診斷報告"),
        )
        if not path:
            return
        self.remember_dir("diag", path)
        try:
            adb_ver = (self.run_capture([self.get_tool_cmd("adb"), "version"], timeout=10).stdout or "").strip()
        except Exception as e:
            log_exc()
            adb_ver = f"error: {e}"
        try:
            sc = ctk.ScalingTracker.get_window_scaling(self)
        except Exception:
            log_exc()
            sc = None
        info = [
            f"{APP_TITLE} v{APP_VERSION}",
            f"time: {datetime.now():%Y-%m-%d %H:%M:%S}",
            f"os: {platform.platform()}  python: {platform.python_version()}  frozen: {getattr(sys, 'frozen', False)}",
            f"exe_dir: {get_exe_dir()}",
            f"window: {self.wm_geometry()}  screen: {self.winfo_screenwidth()}x{self.winfo_screenheight()}  scaling: {sc}",
            f"mode: {self.dev_mode}  serial: {self.dev_serial}  devices: {self.device_choices}",
            f"device_info: {json.dumps(self.device_info or {}, ensure_ascii=False)}",
            "", "== adb version ==", adb_ver,
            "", "== detect debug ==", *[str(x) for x in (getattr(self, "detect_debug", None) or [])],
        ]
        # 設定檔只放跟問題有關的部分（不含檔案路徑以外的個人資料）
        self._write_diag_zip(path, info=info)

    def _write_diag_zip(self, path, info=None, extra=None):
        if info is None:
            info = [f"{APP_TITLE} v{APP_VERSION}", f"time: {datetime.now():%Y-%m-%d %H:%M:%S}",
                    f"os: {platform.platform()}  python: {platform.python_version()}  frozen: {getattr(sys, 'frozen', False)}",
                    f"window: {self.wm_geometry()}",
                    f"mode: {self.dev_mode}  serial: {self.dev_serial}",
                    f"device_info: {json.dumps(self.device_info or {}, ensure_ascii=False)}",
                    "", "== detect debug ==", *[str(x) for x in (getattr(self, "detect_debug", None) or [])]]
            try:
                info += ["", "== adb version ==",
                         (self.run_capture([self.get_tool_cmd("adb"), "version"], timeout=10).stdout or "").strip()]
            except Exception as e:
                info += ["", f"adb version error: {e}"]
        keep = ("theme", "lang", "font_size", "geometry", "pos", "maximized", "log_height", "platform_tools_dir", "paths")
        cfg = {k: self.settings.get(k) for k in keep if k in self.settings}
        try:
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("info.txt", "\n".join(info) + "\n")
                for name, text in (extra or {}).items():
                    zf.writestr(name, text)
                zf.writestr("settings.json", json.dumps(cfg, ensure_ascii=False, indent=2))
                zf.writestr("log.txt", self.log_box.get("1.0", "end"))
                if os.path.isfile(self.history_path()):
                    zf.write(self.history_path(), "flash_history.jsonl")
                err = error_log_file()  # 錯誤日誌（含滾動出來的舊檔 .1、.2）
                for i, name in enumerate([err] + [f"{err}.{n}" for n in range(1, ERROR_LOG_BACKUPS + 1)]):
                    if os.path.isfile(name):
                        zf.write(name, ERROR_LOG_NAME + (f".{i}" if i else ""))
            if not extra:
                self.log(T("🧾 診斷報告已匯出：{p}", p=path))
                open_path(os.path.dirname(path))
        except Exception as e:
            log_exc()
            self.log(T("❌ 匯出失敗：{e}", e=e))

    def show_device_picker(self):
        """接了多支手機時，選要操作哪一支"""
        menu = tk.Menu(self, tearoff=0, font=self.menu_font(), activeborderwidth=6)
        for serial, mode in self.device_choices:
            mark = "✔ " if serial == self.dev_serial else "    "
            menu.add_command(label=f"  {mark}{serial}  ·  {self.mode_text(mode)}  ",
                             command=lambda s=serial: self.choose_device(s))
        try:
            menu.tk_popup(self.btn_pick_dev.winfo_rootx(), self.btn_pick_dev.winfo_rooty() + self.btn_pick_dev.winfo_height())
        finally:
            menu.grab_release()

    def choose_device(self, serial):
        self.preferred_serial = serial
        self.log(T("📱 改為操作：{s}", s=serial))

        def task():
            mode, sr = self.detect_device()
            self.ui(self.on_device_change, mode, sr, True)
        threading.Thread(target=task, daemon=True).start()

    def device_desc(self):
        """確認視窗裡顯示的「目標裝置」：型號／代號＋序號"""
        info = self.device_info or {}
        name = info.get("model") or info.get("codename") or T("未知機型")
        if info.get("codename") and info.get("codename") != name:
            name += f"（{info['codename']}）"
        return "\n\n📱 " + T("目標裝置：{n}　序號：{s}", n=name, s=self.dev_serial or "—")

    def battery_ok(self, action):
        """刷機等長時間操作前檢查電量：低於 30% 先警告（讀不到電量就不擋）"""
        lvl = self.battery.get(self.dev_serial) if self.dev_serial else None
        if lvl is None or lvl >= LOW_BATTERY:
            return True
        return messagebox.askyesno(
            T("電量偏低"),
            T("手機電量只剩 {p}%。\n{a}途中沒電可能讓手機無法開機（變磚），建議先充到 50% 以上。\n\n仍要繼續嗎？", p=lvl, a=action),
            icon="warning",
        )

    def set_info(self, info):
        if info.get("sys_build"):
            try:
                self.check_ota_changed(info["sys_build"])
            except Exception:
                log_exc()
        if info.get("bl_src") == "fastboot" and info.get("bootloader") is not None and self.dev_serial:
            try:
                self.settings.setdefault("bl_state", {})[self.dev_serial] = bool(info["bootloader"])
                self.save_settings()
            except Exception:
                log_exc()
        self.device_info = info
        if info.get("battery") is not None and self.dev_serial:
            self.battery[self.dev_serial] = info["battery"]
        self.update_status_text()
        for key, lbl in self.info_labels.items():
            val = info.get(key)
            if key == "bootloader":
                src = info.get("bl_src")
                base = {True: T("🔓 已解鎖"), False: T("🔒 已上鎖")}.get(val)
                if base is None:
                    val = T("❔ 未知（進 Fastboot 確認）") if src == "unverified" else "—"
                elif src == "saved":
                    val = base + T("（Fastboot 記錄）")
                else:
                    val = base
            elif key == "slot" and val:
                val = val.upper()
            text = val or "—"
            if self.compact:
                text = f"{self.info_titles[key]} {text}"
            lbl.configure(text=text)
        self.auto_root_partition()
        self._slot_now = info.get("slot")
        self.update_slot_title()
        self.update_rom_hint()

    def update_slot_title(self):
        """裝置工具的槽位標題；那一頁還沒建立就等建立時再更新"""
        if not self.__dict__.get("_built_tools"):
            return
        slot = getattr(self, "_slot_now", None)
        try:
            self.slot_title.configure(
                text=T("🔀 槽位管理（需 Fastboot 模式）") + (T("　目前：{s} 槽", s=slot.upper()) if slot else ""))
        except Exception:
            log_exc()

    def refresh_device_info(self):
        mode, serial = self.dev_mode, self.dev_serial

        def task():
            info = {}
            try:
                if mode in ("adb", "recovery"):
                    out = self.run_capture(self.adb("shell", "getprop"), timeout=15).stdout or ""
                    p = parse_getprop(out)
                    info["model"] = p.get("ro.product.model") or p.get("ro.product.vendor.model")
                    info["manufacturer"] = " ".join(
                        p.get(k) or "" for k in ("ro.product.manufacturer", "ro.product.brand", "ro.soc.manufacturer")
                    ).strip()
                    info["codename"] = (
                        p.get("ro.product.device") or p.get("ro.product.vendor.device") or p.get("ro.build.product")
                    )
                    info["android"] = p.get("ro.build.version.release")
                    info["first_api"] = p.get("ro.product.first_api_level") or p.get("ro.board.first_api_level")
                    info["slot"] = (p.get("ro.boot.slot_suffix") or "").lstrip("_") or None
                    # ro.boot.flash.locked 在不少機型（小米等）、自訂 Recovery 或 Root 後會固定回報 1，
                    # 不可靠；以 vbmeta 裝置狀態與驗證開機狀態為優先，其餘只在沒有更好資訊時才參考
                    state = (p.get("ro.boot.vbmeta.device_state") or "").lower()
                    vbs = (p.get("ro.boot.verifiedbootstate") or "").lower()
                    locked = p.get("ro.boot.flash.locked")
                    saved = (self.settings.get("bl_state") or {}).get(serial)
                    if vbs == "orange" or locked == "0" or state == "unlocked":
                        info["bootloader"] = True  # 系統回報「已解鎖」基本可信（偽裝只會往「已上鎖」偽裝）
                    elif saved is not None:
                        info["bootloader"], info["bl_src"] = saved, "saved"
                    elif vbs or state or locked:
                        # 系統回報上鎖／驗證正常，但自訂 ROM 或隱藏 Root 模組會偽裝這些值，不能當作確定結果
                        info["bl_src"] = "unverified"
                    self.tlog(T("🔎 Bootloader 判斷依據：vbmeta.device_state={a} · verifiedbootstate={b} · flash.locked={c}",
                                a=state or "—", b=vbs or "—", c=locked or "—"))
                    info["build"] = p.get("ro.build.id") or p.get("ro.build.display.id")
                    info["sys_build"] = p.get("ro.build.fingerprint") or info["build"]
                    info["battery"] = read_battery(self.run_capture(self.adb(
                        "shell", "cat /sys/class/power_supply/battery/capacity 2>/dev/null; dumpsys battery 2>/dev/null"
                    ), timeout=10).stdout or "")
                elif mode == "fastboot":
                    r = self.run_capture(self.fastboot("getvar", "all"), timeout=20)
                    v = parse_getvar_all((r.stdout or "") + "\n" + (r.stderr or ""))
                    info["codename"] = v.get("product")
                    info["model"] = v.get("product")
                    info["slot"] = v.get("current-slot") or None
                    if v.get("unlocked") in ("yes", "no"):
                        info["bootloader"] = v.get("unlocked") == "yes"
                    elif v.get("securestate"):
                        info["bootloader"] = v.get("securestate").lower() not in ("secure", "locked")
                    if info.get("bootloader") is not None:
                        info["bl_src"] = "fastboot"
                    self.tlog(T("🔎 Bootloader 判斷依據：unlocked={a} · securestate={b}",
                                a=v.get("unlocked") or "—", b=v.get("securestate") or "—"))
                    info["build"] = v.get("version-bootloader")
                    info["battery"] = read_battery(v.get("battery-level") or "")
                    if v.get("is-userspace") == "yes":
                        info["android"] = "fastbootd"
            except Exception as e:
                log_exc()
                self.tlog(T("⚠️ 讀取裝置資訊失敗：{e}", e=e))
            if mode == self.dev_mode:
                self.ui(self.set_info, info)

        if mode in ("adb", "recovery", "fastboot"):
            threading.Thread(target=task, daemon=True).start()
        else:
            self.set_info({})

    # ------------------------------------------------------------------ 機型比對
    def mark_root_part_manual(self, _value=None):
        """使用者自己按了 boot／init_boot：這次開程式期間就不再自動改"""
        self._root_part_manual = True
        self._show_root_part_reason(T("你自己選的"))

    def detect_rom_root_partition(self):
        """（背景）ROM 換了就讀 ROM 裡有沒有 init_boot，決定 Root 分割區"""
        rom = self.rom_path.get().strip()
        if not rom or not os.path.isfile(rom) or self._root_part_rom[0] == rom:
            if not rom:
                self._root_part_rom = (None, None)
                self.auto_root_partition()
            return

        def task():
            part = rom_root_partition(rom)
            self.ui(self._apply_rom_root_partition, rom, part)
        threading.Thread(target=task, daemon=True).start()

    def _apply_rom_root_partition(self, rom, part):
        if self.rom_path.get().strip() != rom:
            return  # 讀的時候 ROM 又換了
        self._root_part_rom = (rom, part)
        self.auto_root_partition()

    def auto_root_partition(self):
        """自動選 boot／init_boot：先看 ROM 裡有哪個，沒有 ROM 再用手機出廠的 Android 版本推測；使用者自己選過就不動"""
        if not hasattr(self, "_root_part_manual"):
            return
        if self._root_part_manual:
            return
        rom = self.rom_path.get().strip()
        part, why = None, ""
        if self._root_part_rom[0] == rom and self._root_part_rom[1]:
            part = self._root_part_rom[1]
            why = T("ROM 裡有 init_boot") if part == "init_boot" else T("ROM 裡只有 boot、沒有 init_boot")
        else:
            api = (self.device_info or {}).get("first_api")
            part = device_root_partition(api)
            if part:
                why = T("推測：手機出廠時是 API {a}（Android 13 = API 33）", a=api)
        if not part:
            self._show_root_part_reason("")
            return
        self._show_root_part_reason(T("自動選擇，依據：{w}", w=why))
        if self.root_partition.get() != part:
            self.root_partition.set(part)
            self.log(T("🔎 Root 分割區自動改成 {p}（{w}）。不對的話可以在新手頁或刷機頁自己改。", p=part, w=why))

    def _show_root_part_reason(self, text):
        lab = getattr(self, "_easy_part_hint", None)
        if lab is not None:
            try:
                lab.configure(text=text)
            except Exception:
                log_exc(logging.DEBUG)

    def update_rom_hint(self):
        if not hasattr(self, "rom_hint"):
            return
        self.update_sideload_hint()
        self.update_file_check()
        rom = self.rom_path.get().strip()
        if not rom or not os.path.isfile(rom) or not rom.lower().endswith(".zip"):
            self.rom_hint.configure(text="")
            return
        ri = rom_info(rom)
        if not ri.get("ok"):
            self.rom_hint.configure(
                text=T("❌ ROM 檔案損毀或下載不完整（不是有效的 zip），請重新下載") if ri.get("error") in ("badzip", "truncated")
                else T("❌ 無法讀取 ROM：{e}", e=ri.get("error")),
                text_color=("#B91C1C", "#F87171"),
            )
            return
        extra = []
        if ri.get("android"):
            extra.append(f"Android {ri['android']}")
        if ri.get("patch"):
            extra.append(T("修補 {p}", p=ri["patch"]))
        if ri.get("kind"):
            extra.append(ri["kind"])
        try:
            with zipfile.ZipFile(rom) as _z:
                if "payload.bin" not in _z.namelist():
                    extra.append(T("非 A/B（沒有 payload.bin，提取時直接從 zip 取 .img）"))
        except Exception:
            log_exc()
        extra = ("　·　" + " · ".join(extra)) if extra else ""
        targets = rom_target_devices(rom)
        codename = (self.device_info.get("codename") or "").lower()
        if not targets:
            self.rom_hint.configure(text=T("ℹ️ 無法從 ROM 判斷適用機型") + extra, text_color=C_MUTED)
            return
        elif not codename:
            self.rom_hint.configure(text=T("適用機型：{t}", t=", ".join(targets)) + extra, text_color=C_MUTED)
        elif codename in [t.lower() for t in targets]:
            self.rom_hint.configure(
                text=T("✅ 適用機型：{t}（符合目前裝置）", t=", ".join(targets)) + extra, text_color=("#047857", "#34D399")
            )
        else:
            self.rom_hint.configure(
                text=T("⚠️ 適用機型：{t}，目前裝置是 {c}！", t=", ".join(targets), c=codename),
                text_color=("#B91C1C", "#F87171"),
            )

    def show_sideload_guide(self):
        if getattr(self, "_guide_win", None) is not None:
            try:
                if self._guide_win.winfo_exists():
                    self._guide_win.lift()
                    return
            except Exception:
                log_exc()
        self._guide_win = SideloadGuide(self)

    def update_sideload_hint(self):
        """步驟 2 按鈕下方的白話提示：依目前手機模式與選的 ROM 告訴使用者下一步"""
        if not hasattr(self, "sideload_hint"):
            return
        mode = self.dev_mode
        ok = ("#047857", "#34D399")
        warn = ("#B45309", "#FBBF24")
        if mode == "sideload":
            text, color = T("✅ 手機已在 Sideload 模式（Apply from ADB），可以按下按鈕開始傳送。"), ok
        elif mode == "recovery":
            text, color = T("👉 手機在 Recovery：請選「Apply update → Apply from ADB」，畫面出現後這裡會變成可以開始。"), warn
        elif mode == "adb":
            text, color = T("👉 手機在系統中：先按「4a. 重啟至 Recovery」，再選「Apply update → Apply from ADB」。"), warn
        elif mode == "fastboot":
            text, color = T("👉 手機在 Fastboot：先按「2. Fastboot 重啟進 Recovery」，再選「Apply update → Apply from ADB」。"), warn
        else:
            text, color = T("⚪ 尚未偵測到手機：請接上 USB，手機進入 Recovery 的「Apply from ADB」畫面。不確定怎麼做可按「❓ Sideload 說明」。"), C_MUTED
        rom = self.rom_path.get().strip()
        if rom and os.path.isfile(rom):
            kind = rom_kind(rom)
            note = {
                "payload": T("ROM 類型：A/B 更新包 (payload.bin)。刷完會自動切到另一個槽位，要刷 Root 請先按 4a 重啟 Recovery。"),
                "script": T("ROM 類型：傳統 Recovery 刷機包 (update-binary)。刷完可直接重啟。"),
                "bin": T("⚠️ 這是單獨的 payload.bin，無法直接 Sideload，請改選整個 ROM 的 .zip。"),
            }.get(kind)
            if note:
                text += "\n" + note
        else:
            text += "\n" + T("還沒選 ROM 刷機包 (.zip)：請在上方「ROM 刷機包」欄位選擇，或把檔案拖進視窗。")
        self.sideload_hint.configure(text=text, text_color=color)

    def bootloader_ok(self, action):
        """Bootloader 確定是鎖定狀態時，刷入一定失敗：先說明，讓使用者決定要不要硬刷"""
        if self.device_info.get("bootloader") is not False:
            return True
        return messagebox.askyesno(
            T("Bootloader 已鎖定"),
            T("偵測到這支手機的 Bootloader 是「已鎖定」，{a}一定會失敗（fastboot 會回報 Flashing is not allowed in Lock State）。\n\n"
              "請先到「裝置工具 → 🔓 Bootloader 解鎖」解鎖（會清除所有資料）。\n\n"
              "如果你確定已經解鎖（有些機型會回報錯誤的狀態），可以按「是」繼續。", a=action),
            icon="warning",
        )

    def confirm_rom_matches(self, rom):
        """不符合目前裝置時跳出警告；回傳是否繼續"""
        if not rom.lower().endswith(".zip"):
            return True
        ri = rom_info(rom)
        if not ri.get("ok"):
            messagebox.showerror(T("ROM 檔案有問題"), T("這個 ROM 檔案損毀或下載不完整，刷入一定會失敗，請重新下載：\n\n{f}", f=rom))
            return False
        targets = rom_target_devices(rom)
        codename = (self.device_info.get("codename") or "").lower()
        if targets and codename and codename not in [t.lower() for t in targets]:
            return messagebox.askyesno(
                T("⚠️ 機型不符"),
                T(
                    "這個 ROM 的適用機型是：{t}\n目前連線的裝置是：{c}\n\n刷入不符合機型的 ROM 可能導致無法開機！\n確定還要繼續嗎？",
                    t=", ".join(targets), c=codename,
                ),
                icon="warning",
            )
        return True

    # ------------------------------------------------------------------ 槽位與重啟
    def set_slot(self, target):
        if not self.require_mode(("fastboot",), T("槽位管理"), then=lambda: self.set_slot(target)):
            return
        label = {"a": "A", "b": "B", "other": T("另一槽")}[target]
        if not messagebox.askyesno(T("切換槽位"), T("確定要把開機槽位切換到 {l} 嗎？", l=label) + self.device_desc()):
            return
        cmd = self.fastboot("set_active", target)
        self.hist_start(T("切換槽位 → {l}", l=label))

        def done():
            self.after(500, self.refresh_device_info)

        self.run_command_async(cmd, T("已切換開機槽位"), on_done=done)

    XIAOMI_UNLOCK_URL = "http://en.miui.com/unlock/"

    def is_xiaomi_device(self):
        info = self.device_info or {}
        text = " ".join(str(info.get(k) or "") for k in ("model", "codename", "manufacturer")).lower()
        return any(k in text for k in ("xiaomi", "redmi", "poco"))

    def unlock_guide_text(self):
        return T(
            "【解鎖前請先確認】\n"
            "1. 解鎖會「清除手機所有資料」並讓原廠保固失效，請先備份。\n"
            "2. 手機要先開機進系統：設定 → 關於手機 → 連點「版本號碼」開啟開發人員選項，再到開發人員選項開啟「OEM 解鎖」與「USB 偵錯」。\n"
            "   （「OEM 解鎖」是灰色的，代表廠商或電信商不允許解鎖，本程式無法處理。）\n"
            "3. 一般機型（Pixel 等）：程式會重啟到 Bootloader，執行 fastboot flashing unlock，再請你在手機上用音量鍵選「Unlock」、電源鍵確認。\n"
            "4. 小米 / Redmi / POCO：必須使用小米官方的 Mi Unlock 工具、綁定小米帳號並等待小米規定的時間，無法由本程式代為解鎖。\n"
            "5. 解鎖完成後第一次開機會重置資料，需要 5~10 分鐘。"
        )

    def show_xiaomi_assistant(self):
        win = getattr(self, "_mi_win", None)
        try:
            alive = win is not None and win.winfo_exists()
        except Exception:
            log_exc()
            alive = False
        if alive:
            win.lift()
            return
        self._mi_win = XiaomiUnlockAssistant(self)

    def show_unlock_guide(self):
        messagebox.showinfo(T("解鎖 Bootloader 須知"), self.unlock_guide_text())

    def unlock_bootloader(self):
        if self.dev_mode not in ("adb", "fastboot"):
            messagebox.showwarning(
                T("解鎖 Bootloader"),
                T("請先讓手機開機進系統（已開啟 USB 偵錯與 OEM 解鎖），或進入 Fastboot 模式。\n目前狀態：{now}", now=self.mode_text(self.dev_mode)),
            )
            return
        if self.is_xiaomi_device():
            self.show_xiaomi_assistant()
            return
        if self.device_info.get("bootloader") is True and self.dev_mode == "adb":
            if not messagebox.askyesno(T("解鎖 Bootloader"), T("目前回報 Bootloader 已經解鎖了，仍要繼續嗎？")):
                return
        if not messagebox.askyesno(
            T("⚠️ 解鎖 Bootloader"),
            self.unlock_guide_text() + "\n\n" + T("解鎖會清除手機所有資料，確定要繼續嗎？"),
        ):
            return
        if not self.battery_ok(T("解鎖 Bootloader")):
            return
        if not messagebox.askyesno(T("最後確認"), T("你已經備份好資料，並且了解解鎖後無法復原（會清除資料、保固失效）？\n\n按「是」開始解鎖。") + self.device_desc()):
            return
        self.btn_unlock_bl.configure(state="disabled")
        self.hist_start(T("解鎖 Bootloader"))

        def task():
            try:
                with self.busy():
                    self.tlog(T("\n🔓 === 開始解鎖 Bootloader ==="))
                    if self.dev_mode == "adb":
                        self.tlog(T("🔄 重啟到 Bootloader..."))
                        self.run_capture(self.adb("reboot", "bootloader"), timeout=20)
                        if not self.wait_for_mode(("fastboot",), 60, T("⏳ 等待手機進入 Fastboot 模式...")):
                            self.tlog(T("❌ 手機沒有進入 Fastboot 模式，已中止。"))
                            return
                    r = self.run_capture(self.fastboot("getvar", "unlocked"), timeout=20)
                    if re.search(r"unlocked:\s*yes", self.proc_output(r) or "", re.I):
                        self.tlog(T("✅ Bootloader 已經是解鎖狀態，不需要再解鎖。"))
                        return
                    self.tlog(T("▶ fastboot flashing unlock"))
                    self.tlog(T("👉 請看手機畫面：用音量鍵選「Unlock the bootloader」，按電源鍵確認。"))
                    r = self.run_capture(self.fastboot("flashing", "unlock"), timeout=300)
                    out = self.proc_output(r) or ""
                    self.tlog(out)
                    if r.returncode != 0 and re.search(r"unknown|not supported|invalid|unrecognized", out, re.I):
                        self.tlog(T("↪ 這個機型不支援 flashing unlock，改試 fastboot oem unlock"))
                        r = self.run_capture(self.fastboot("oem", "unlock"), timeout=300)
                        out = self.proc_output(r) or ""
                        self.tlog(out)
                    if re.search(r"not allowed|locked|oem unlock", out, re.I) and r.returncode != 0:
                        self.tlog(T("⚠️ 手機拒絕解鎖：請回系統到「開發人員選項」開啟「OEM 解鎖」後再試（灰色代表廠商不允許）。"))
                        return
                    time.sleep(3)
                    chk = self.run_capture(self.fastboot("getvar", "unlocked"), timeout=20)
                    if re.search(r"unlocked:\s*yes", self.proc_output(chk) or "", re.I):
                        self.tlog(T("🎉 Bootloader 已解鎖！手機會清除資料，可按「重啟進系統」開機（首次開機約需 5~10 分鐘）。"))
                    else:
                        self.tlog(T("ℹ️ 還沒確認到解鎖成功。若手機仍在等你確認，請在手機上完成；之後按「🔄 重新整理」查看 Bootloader 狀態。"))
                    self.ui(self.refresh_device_info)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 解鎖失敗：{e}", e=e))
            finally:
                self.ui(lambda: self.btn_unlock_bl.configure(state="normal"))

        threading.Thread(target=task, daemon=True).start()

    def reboot_to(self, target):
        mode = self.dev_mode
        if mode in ("adb", "recovery", "sideload"):
            args = [] if target == "system" else [target]
            cmd = self.adb("reboot", *args)
        elif mode == "fastboot":
            args = [] if target == "system" else [target]
            cmd = self.fastboot("reboot", *args)
        else:
            messagebox.showwarning(T("重新啟動"), T("未偵測到裝置，請先連接手機。"))
            return
        self.run_command_async(cmd, T("已送出重新啟動指令"))

    # ------------------------------------------------------------------ 執行程序與串流輸出
    def pump_output(self, raw_stream, track_sideload=False, encoding="utf-8", state=None):
        """逐字讀取輸出，支援 \\r 進度列覆寫與 sideload 百分比
        (以二進位讀取再自行解碼，避免 text 模式把 \\r 轉成換行)"""
        stream = io.TextIOWrapper(raw_stream, encoding=encoding, errors="replace", newline="")
        buffer = []
        last_was_cr = [False]
        state = state if state is not None else {}

        def handle_segment(seg_text, is_cr):
            cleaned = seg_text.strip()
            if not cleaned:
                return
            tr = state.get("tracker")
            if track_sideload:
                m = re.search(r"\(~?(\d+)%\)", cleaned)
                if m:
                    pct = int(m.group(1))
                    if tr:
                        tr.update(tr.total * pct / 100.0)
                    self.tprogress(pct, T("🚀 ADB Sideload 傳輸進度"), tr)
                elif "Total xfer" in cleaned:
                    state["total_xfer"] = True
                    if tr:
                        tr.finish()
                    self.tprogress(100, T("✅ ADB Sideload 傳輸完成"), tr)
            if state.get("on_line"):
                try:
                    state["on_line"](cleaned)
                except Exception:
                    log_exc()
            overwrite = last_was_cr[0]  # 上一段以 \r 結尾 → 這段覆寫它
            self.ui(lambda c=cleaned, ow=overwrite: self.log(c, overwrite_last=ow))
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
                elif ch == "\n":
                    # \r\n 是一般換行（Windows 版 adb shell 的輸出都是這樣），不是進度列覆寫：
                    # 不清掉這個旗標的話，下一行會蓋掉上一行，多行輸出只剩最後一行
                    last_was_cr[0] = False
            else:
                buffer.append(ch)
        return state

    def _track(self, proc, add=True):
        if add:
            self.running_procs.add(proc)
        else:
            self.running_procs.discard(proc)
        self.ui(self._refresh_stop_btn)

    def _refresh_stop_btn(self):
        alive = any(p.poll() is None for p in list(self.running_procs))
        self.btn_cmd_stop.configure(state="normal" if alive else "disabled")

    def run_stream(self, cmd_list, track_sideload=False, on_line=None):
        """同步執行並即時輸出；回傳 (返回碼, 是否看到 Total xfer)。在背景執行緒呼叫
        track_sideload 時會依檔案大小算出已用 / 剩餘時間與速度；on_line 可收到每一行輸出"""
        self.tlog(T("\n> 執行指令: {c}", c=" ".join(cmd_list)))
        process = subprocess.Popen(
            cmd_list, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            bufsize=0, **self.popen_kwargs(),
        )
        self._track(process)
        try:
            state = {"on_line": on_line}
            if track_sideload and os.path.isfile(cmd_list[-1]):
                state["tracker"] = self.sideload_tracker = ProgressTracker(os.path.getsize(cmd_list[-1]))
            self.pump_output(process.stdout, track_sideload, state=state)
            rc = process.wait()
            tr = state.get("tracker")
            if tr and tr.t_end is None:
                if rc == 0 or state.get("total_xfer"):
                    tr.finish()
                else:
                    tr.abort()
                self.tprogress(int(tr.done * 100 / tr.total) if tr.total else 0,
                               T("ADB Sideload 中斷") if tr.failed else T("✅ ADB Sideload 傳輸完成"), tr)
        finally:
            self._track(process, add=False)
        return rc, state.get("total_xfer", False)

    def run_command_async(self, cmd_list, finish_msg=None, track_sideload=False, cleanup_file=None, on_done=None):
        def task():
            if track_sideload:
                self.ui(lambda: self.btn_sideload.configure(state="disabled"))
                self.ui(lambda: self.btn_sideload_addon.configure(state="disabled"))
                self.tprogress(0, T("ADB Sideload 準備載入檔案"))
            try:
                rc, total = self.run_stream(cmd_list, track_sideload)
                if rc == 0 or (track_sideload and total):
                    if track_sideload:
                        self.tprogress(100, T("✅ ADB Sideload 刷入完成"), self.sideload_tracker)
                    if finish_msg:
                        self.tlog(f"✅ {finish_msg}")
                else:
                    self.tlog(T("⚠️ 指令結束，返回碼: {rc}", rc=rc))
            except FileNotFoundError:
                log_exc(logging.DEBUG)
                self.tlog(T("❌ 錯誤：找不到 adb 或 fastboot！請點擊「⬇️ ADB」按鈕下載。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 發生例外錯誤: {e}", e=e))
            finally:
                if cleanup_file and os.path.exists(cleanup_file):
                    try:
                        os.remove(cleanup_file)
                    except Exception:
                        log_exc()
                if track_sideload:
                    self.ui(lambda: self.btn_sideload.configure(state="normal"))
                    self.ui(lambda: self.btn_sideload_addon.configure(state="normal"))
                if on_done:
                    self.ui(on_done)

        threading.Thread(target=task, daemon=True).start()

    # ------------------------------------------------------------------ 工具下載
    def check_tools_on_startup(self):
        adb_exe = self.get_tool_cmd("adb")
        if not os.path.isfile(adb_exe) and shutil.which("adb") is None:
            self.log(T("⚠️ 尚未偵測到 adb / fastboot。"))
            if messagebox.askyesno(
                T("未偵測到 ADB 工具"),
                T("目前資料夾中找不到 adb 與 fastboot！\n\n是否要立即從 Google 官方自動下載並部署最新 Platform-Tools？"),
            ):
                self.download_latest_platform_tools()

    def get_target_bin_dir(self):
        target_dir = self.platform_tools_dir.get().strip() or get_exe_dir()
        if hasattr(sys, "_MEIPASS") and target_dir.startswith(sys._MEIPASS):
            target_dir = os.path.join(get_exe_dir(), "bin")
        os.makedirs(target_dir, exist_ok=True)
        return target_dir

    def _make_reporthook(self, prefix):
        """下載進度：百分比＋速度（MB/s）＋剩餘時間（沿用 ProgressTracker）"""
        last = [-1]
        tr = [None]

        def hook(block_num, block_size, total_size):
            if total_size > 0:
                if tr[0] is None:
                    tr[0] = ProgressTracker(total_size)
                done = min(total_size, block_num * block_size)
                tr[0].update(done)
                if done >= total_size:
                    tr[0].finish()
                pct = min(100, int(done * 100 / total_size))
                if pct != last[0]:
                    last[0] = pct
                    self.tprogress(pct, prefix, tr[0])

        return hook

    def download_latest_platform_tools(self):
        target_dir = self.get_target_bin_dir()
        self.btn_update_pt.configure(state="disabled")
        self.update_progress_ui(0, T("下載 Platform-Tools"))

        def update_task():
            zip_path = os.path.join(target_dir, "pt_latest_temp.zip")
            extract_dir = os.path.join(target_dir, "pt_extract_temp")
            try:
                with self.busy():
                    self.tlog(T("\n=== 開始下載並更新 Google 官方 Platform-Tools ==="))
                    try:
                        if IS_WIN:
                            subprocess.run(
                                ["taskkill", "/F", "/IM", "adb.exe", "/T"],
                                capture_output=True, creationflags=no_window_flag(),
                            )
                        else:
                            subprocess.run([self.get_tool_cmd("adb"), "kill-server"], capture_output=True, timeout=10)
                    except Exception:
                        log_exc()
                    self.tlog(T("🌐 正在從 Google 伺服器下載: {u}", u=PLATFORM_TOOLS_URL))
                    urllib.request.urlretrieve(
                        PLATFORM_TOOLS_URL, zip_path, reporthook=self._make_reporthook(T("下載 Platform-Tools"))
                    )
                    self.tlog(T("📦 下載完成！正在解壓縮並覆蓋檔案..."))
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
                    self.tprogress(100, T("✅ Platform-Tools 更新完成"))
                    self.tlog(
                        T("✅ 更新成功！已部署最新版 Platform-Tools 至: {d}", d=target_dir)
                        + f"\n{(ver.stdout or '').strip()}\n" + "-" * 72
                    )
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 更新 Platform-Tools 失敗: {e}", e=e))
            finally:
                try:
                    if os.path.exists(zip_path):
                        os.remove(zip_path)
                except Exception:
                    log_exc()
                shutil.rmtree(extract_dir, ignore_errors=True)
                self.ui(lambda: self.btn_update_pt.configure(state="normal"))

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
        self.tlog(T("\n🌐 首次使用提取功能，正在自動下載 payload-dumper-go..."))
        tar_path = os.path.join(target_bin_dir, "pd_temp.tar.gz")
        try:
            urllib.request.urlretrieve(
                PAYLOAD_DUMPER_URL, tar_path, reporthook=self._make_reporthook(T("下載 payload-dumper-go"))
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
            raise RuntimeError(T("壓縮檔中找不到 payload-dumper-go 執行檔"))
        if not IS_WIN:
            os.chmod(pd_exe, 0o755)
        self.tlog(T("✅ payload-dumper-go 部署完成！"))
        return pd_exe

    # ------------------------------------------------------------------ 刷入
    def selected_images(self):
        """回傳 [(分割區, 路徑)]；路徑不存在時丟出 ValueError"""
        out = []
        for part in FLASH_ORDER:
            path = self.img_paths[part].get().strip()
            if path:
                if not os.path.isfile(path):
                    raise ValueError(T("{p}.img 的路徑找不到檔案：\n{f}", p=part, f=path))
                out.append((part, path))
        return out

    def flash_list(self, items, prefix=None):
        """同步依序 fastboot flash；在背景執行緒呼叫。回傳是否全部成功。
        依檔案大小算整體進度，並從 fastboot 輸出讀出實際的傳送 / 寫入速度"""
        sizes = [os.path.getsize(path) for _, path in items]
        tr = self.flash_tracker = ProgressTracker(sum(sizes))
        prefix = prefix or T("刷入鏡像")
        base = 0
        total_n = len(items)
        for idx, (part, path) in enumerate(items):
            size = sizes[idx]
            label = f"{prefix} ({idx + 1}/{total_n}) {part}"
            self.tprogress(int(base * 100 / tr.total) if tr.total else 0, label, tr)
            cmd = self.fastboot("flash", part, path)
            speeds = {}

            def on_line(line, base=base, size=size, label=label, speeds=speeds):
                m = re.search(r"Sending.*?\((\d+)\s*KB\).*?\[\s*([\d.]+)s\]", line)
                if m and float(m.group(2)) > 0:
                    speeds["send"] = int(m.group(1)) * 1024 / float(m.group(2))
                    tr.update(base + size * 0.8)  # 傳完約佔八成，剩下是寫入
                else:
                    m = re.search(r"Writing.*?\[\s*([\d.]+)s\]", line)
                    if m and float(m.group(1)) > 0:
                        speeds["write"] = size / float(m.group(1))
                        tr.update(base + size)
                if speeds:
                    tr.extra = "  ".join(
                        [T("傳送 {s}", s=fmt_speed(speeds["send"]))] * ("send" in speeds)
                        + [T("寫入 {s}", s=fmt_speed(speeds["write"]))] * ("write" in speeds)
                    )
                self.tprogress(int(tr.done * 100 / tr.total) if tr.total else 0, label, tr)

            rc, _ = self.run_stream(cmd, on_line=on_line)
            if rc != 0:
                tr.abort()
                self.tprogress(int(tr.done * 100 / tr.total) if tr.total else 0, label, tr)
                self.tlog(T("❌ 刷入 {p} 時發生錯誤，已中止後續步驟！", p=part))
                return False
            base += size
            tr.update(base)
            self.tlog(T("✅ {p}.img 刷入完成", p=part))
        tr.finish()
        self.tprogress(100, prefix, tr)
        return True

    def flash_images(self):
        try:
            selected = self.selected_images()
        except ValueError as e:
            messagebox.showwarning(T("檔案不存在"), str(e))
            return
        if not selected:
            messagebox.showwarning(
                T("缺少檔案"), T("請至少選擇一個要刷入的鏡像 (boot / init_boot / vendor_boot / dtbo / recovery)！")
            )
            return
        summary = "\n".join(f"  • {p}  ←  {os.path.basename(f)}" for p, f in selected)
        if not self.bootloader_ok(T("刷入鏡像")):
            return
        if not self.battery_ok(T("刷入鏡像")):
            return
        if not messagebox.askyesno(T("確認刷入"), T("即將以 fastboot 刷入以下分割區：\n\n{s}\n\n確定要繼續嗎？", s=summary) + self.device_desc()):
            return
        self.btn_flash_img.configure(state="disabled")
        self.hist_start(T("刷入鏡像"), [f for _p, f in selected])

        def flash_sequence():
            try:
                with self.busy():
                    self.tlog(T("\n=== 開始刷入前置鏡像 ==="))
                    if any(p in BACKUP_PARTS for p, _f in selected):
                        self.tlog(T("💡 Fastboot 模式讀不到分割區，無法自動備份；想先備份請改用「一鍵完整流程」從系統開始，或先到「裝置工具 → 分割區備份」。"))
                    if self.flash_list(selected, T("刷入前置鏡像")):
                        self.tprogress(100, T("✅ 前置鏡像刷入完成"), self.flash_tracker)
                        self.tlog(T("🎉 前置鏡像全部刷入成功！現在請點擊「2. Fastboot 重啟進 Recovery」。"))
            except FileNotFoundError:
                log_exc(logging.DEBUG)
                self.tlog(T("❌ 找不到 fastboot，請先點擊「⬇️ ADB」按鈕下載。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 發生例外錯誤: {e}", e=e))
            finally:
                self.ui(lambda: self.btn_flash_img.configure(state="normal"))

        threading.Thread(target=flash_sequence, daemon=True).start()

    def reboot_recovery(self):
        self.run_command_async(
            self.fastboot("reboot", "recovery"),
            T("已發送 Fastboot 重啟指令！進入 Recovery 後請依 ROM 說明決定是否 Format Data。"),
        )

    def fastboot_reboot_system(self):
        self.run_command_async(self.fastboot("reboot"), T("已發送 Fastboot 重啟系統指令！"))

    def sideload_rom(self):
        rom = self.rom_path.get().strip()
        if not os.path.isfile(rom) or not rom.lower().endswith(".zip"):
            messagebox.showwarning(T("缺少檔案"), T("請先選擇 ROM 刷機包 (.zip)！"))
            return
        if not self.confirm_rom_matches(rom):
            return
        if not self.battery_ok(T("Sideload 刷入 ROM")):
            return
        if self.dev_mode != "sideload":
            ans = messagebox.askyesnocancel(
                T("手機還沒進入 Sideload 模式"),
                T(
                    "目前偵測到：{m}\n\nSideload 需要手機停在 Recovery 的「Apply update → Apply from ADB」畫面，"
                    "否則 adb 會回報找不到裝置。\n\n是：看操作說明\n否：仍然嘗試傳送\n取消：先不要",
                    m=self.mode_text(self.dev_mode),
                ),
            )
            if ans is None:
                return
            if ans:
                self.show_sideload_guide()
                return
        size_gb = os.path.getsize(rom) / (1024**3)
        self.hist_start(T("Sideload 刷入 ROM"), [rom])
        self.log(T("\n⏳ 準備進行主系統 ADB Sideload (檔案大小: {s:.2f} GB)，請耐心等候...", s=size_gb))
        self.log(
            T("💡 進度停在 47% 或 94% 很久是正常的（手機在驗證 / 安裝），看到 Total xfer: 1.00x 才是傳輸完成。") + "\n"
            + T("👉 若接下來要刷入 Magisk / KernelSU，請先點擊「4a. 重啟至 Recovery」後再刷！")
        )
        self.run_command_async(
            self.adb("sideload", rom),
            T("主系統 Sideload 結束！若不刷 Root 可直接點「5. 重啟進入系統」；若要刷請先重啟至 Recovery。"),
            track_sideload=True,
        )

    def prepare_addon(self, addon):
        """.apk 需要複製成 .zip 才能 sideload；回傳 (要刷的檔案, 暫存檔或 None)"""
        if addon.lower().endswith(".apk"):
            temp_zip = addon[:-4] + "_sideload_temp.zip"
            try:
                shutil.copy2(addon, temp_zip)
                self.tlog(T("\n🔄 偵測到 .apk 格式，已自動建立暫存副本: {n}", n=os.path.basename(temp_zip)))
                return temp_zip, temp_zip
            except Exception as e:
                log_exc()
                self.tlog(T("⚠️ 無法建立暫存 .zip，將直接嘗試刷入原檔: {e}", e=e))
        return addon, None

    def download_root_tool(self):
        """4b「Magisk / KSU」欄位旁的「⬇️ 自動下載」按鈕：只列出可以刷機的 Magisk 官方 zip（Sideload／Recovery 刷入用），
        下載後放進「Magisk / KSU」欄位。可直接安裝的 App 走狀態列的「⬇️ Root」。"""
        src = self.choose_root_source(has_file=bool(self.addon_path.get().strip()))
        if src:
            self.auto_download_root(src)

    def download_root_apk(self):
        """狀態列的「⬇️ Root」按鈕：只列出可直接安裝的 App（Magisk / KernelSU / KernelSU Next / APatch），
        不含刷機用的 Magisk zip；手機需已開機在系統（ADB）模式，下載後推送到手機直接安裝，不動「Magisk / KSU」欄位。"""
        if not self.require_mode(("adb",), T("下載 Root 工具 APK 並安裝")):
            return
        sources = [s for s in ROOT_SOURCES if s["mode"] == "system"]
        idx = self._ask_choice(
            T("下載 Root 工具 APK 並安裝"),
            T("選擇要下載並直接安裝到目前這支手機的 App（從 GitHub 官方 Releases 取得最新版）："),
            [(T(r["name"]), T(r["desc"])) for r in sources],
        )
        if idx is None:
            return
        self.auto_download_root(sources[idx])

    def choose_root_source(self, has_file=False):
        sources = [s for s in ROOT_SOURCES if s["mode"] == "recovery"]
        idx = self._ask_choice(
            T("自動下載 Root 工具"),
            (T("要自動下載哪一個？（從 GitHub 官方 Releases 取得最新版；下載後會取代欄位目前的檔案）") if has_file
             else T("「Magisk / KSU」欄位是空的。要自動下載哪一個？（從 GitHub 官方 Releases 取得最新版）"))
            + "\n\n" + T("💡 這裡只有 Magisk 能在 Recovery 直接 Sideload 刷入。KernelSU／KernelSU Next／APatch 沒有 Recovery 刷入包：請按上方狀態列的「⬇️ Root」把 Manager 裝到手機，再用「6a–6c」修補 boot 後刷入。"),
            [(T(r["name"]), T(r["desc"])) for r in sources],
        )
        return None if idx is None else sources[idx]

    def auto_download_root(self, src):
        def task():
            try:
                with self.busy():
                    self.tlog(T("\n⬇️ 查詢 {n} 最新版本...", n=T(src["name"])))
                    req = urllib.request.Request(
                        f"https://api.github.com/repos/{src['repo']}/releases/latest",
                        headers={"Accept": "application/vnd.github+json", "User-Agent": "FlasherTool"},
                    )
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        data = json.load(resp)
                    cands = pick_release_apks(data.get("assets", []))
                    if not cands:
                        self.tlog(T("❌ 這個版本沒有找到 APK 檔案，請到 {u} 手動下載。", u=data.get("html_url", "GitHub")))
                        return
                    asset = cands[0]
                    if len(cands) > 1:
                        idx = self.ask_main(
                            self._ask_choice, T("選擇下載的 APK"), T("這個版本有多個 APK，要下載哪一個？"),
                            [(a["name"], f"{a.get('size', 0) / 1048576:.1f} MB") for a in cands],
                        )
                        if idx is None:
                            self.tlog(T("⏹ 已取消下載"))
                            return
                        asset = cands[idx]
                    folder = os.path.join(get_exe_dir(), "root_downloads")
                    os.makedirs(folder, exist_ok=True)
                    path = os.path.join(folder, asset["name"])
                    self.tlog(T("🌐 下載 {n}（{t}，{s:.1f} MB）", n=asset["name"], t=data.get("tag_name", ""),
                                s=asset.get("size", 0) / 1048576))
                    if not (os.path.isfile(path) and os.path.getsize(path) == asset.get("size")):
                        urllib.request.urlretrieve(
                            asset["browser_download_url"], path, reporthook=self._make_reporthook(T("下載 Root 工具"))
                        )
                    expected = (asset.get("digest") or "").removeprefix("sha256:").lower()
                    if expected:  # GitHub 有提供 SHA-256 就驗證，避免下載到損毀的檔案
                        if file_sha256(path) != expected:
                            os.remove(path)
                            self.tlog(T("❌ SHA-256 校驗不符，檔案可能損毀，已刪除，請重新下載"))
                            return
                        self.tlog(T("🔒 SHA-256 校驗通過"))
                    self.tprogress(100, T("✅ 下載完成"))
                    self.tlog(T("📦 已存到：{p}", p=path))
                if src["mode"] == "recovery":
                    self.ui(self.addon_path.set, path)
                    mode, _ = self.detect_device()
                    self.dev_mode = mode or self.dev_mode
                    if self.dev_mode == "sideload":
                        self.ui(self.sideload_addon)
                    else:
                        now = self.mode_text(self.dev_mode)
                        self.tlog(T("📦 已下載並填入「Magisk / KSU」欄位，但手機目前不在 Sideload 模式（目前狀態：{n}）。", n=now))
                        if self.dev_mode == "adb" and self.ask_main(
                            messagebox.askyesno, T("自動下載 Root 工具"),
                            T("已下載並填入「Magisk / KSU」欄位。\n\n手機目前在系統中，要先幫你重啟到 Recovery 嗎？\n進入 Recovery 後請手動選「Apply update → Apply from ADB」，再按「4b」刷入。"),
                        ):
                            self.ui(self.adb_reboot_recovery)
                        elif self.dev_mode != "adb":
                            self.tlog(T("👉 請在手機 Recovery 選「Apply update → Apply from ADB」後，再按「4b」。"))
                else:
                    self.install_downloaded_apk(path)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 自動下載失敗：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def install_downloaded_apk(self, path):
        """下載好的 Manager APK：確認手機在系統中，直接用 ADB 安裝（背景執行緒呼叫）"""
        mode, _ = self.detect_device()
        self.dev_mode = mode or self.dev_mode
        if self.dev_mode != "adb":
            self.tlog(T("⚠️ 手機目前不在系統（ADB）模式，沒辦法安裝。APK 已存在：{p}", p=path))
            self.tlog(T("   開機進系統並開啟 USB 偵錯後，到「App 管理 → 安裝 APK」加入它即可。"))
            return
        self.tlog(T("\n📥 安裝 {n} 到手機 ...", n=os.path.basename(path)))
        t0 = time.time()
        r = self.run_capture(self.adb("install", "-r", path), timeout=900)
        out = self.proc_output(r)
        self.tlog(out)
        dt = time.time() - t0
        if r.returncode == 0 and "Success" in out:
            self.tprogress(100, T("✅ 安裝完成"))
            self.tlog(T("✅ 安裝完成（用時 {t}）。請在手機桌面或 App 清單找到它並開啟。", t=fmt_duration(dt)))
            self.ui(self.refresh_packages)
        else:
            for k, hint in ApkQueueWindow.INSTALL_HINTS.items():
                if k in (out or ""):
                    self.tlog("💡 " + T(hint))
                    break

    def _ask_choice(self, title, text, options):
        dlg = ChoiceDialog(self, title, text, options)
        self.wait_window(dlg)
        return dlg.result

    def sideload_addon(self):
        addon = self.addon_path.get().strip()
        if not addon:
            src = self.choose_root_source()
            if src:
                self.auto_download_root(src)
            return
        if not os.path.isfile(addon):
            messagebox.showwarning(T("缺少檔案"), T("請先在「Magisk / KSU」欄位選擇要刷入的 .zip 或 .apk 檔案！"))
            return
        if not self.require_mode(("sideload",), T("Sideload 刷入 Magisk / KSU")):
            return
        target_zip, temp_zip = self.prepare_addon(addon)
        size_mb = os.path.getsize(target_zip) / (1024**2)
        self.hist_start(T("刷入 Root / 附加元件"), [addon])
        self.log(T("\n🧩 準備刷入附加元件: {n} ({s:.1f} MB)", n=os.path.basename(addon), s=size_mb))
        self.log(T("💡 請確認手機已在 Recovery 的「Apply Update → Apply from ADB」模式（出現簽名警告請在手機點 Yes）。"))
        self.run_command_async(
            self.adb("sideload", target_zip),
            T("附加元件刷入完成！現在可以點擊「5. 重啟進入系統 (Reboot System)」開機。"),
            track_sideload=True,
            cleanup_file=temp_zip,
        )

    def adb_reboot_recovery(self):
        self.log(T("\n🔄 正在透過 ADB 將手機重啟至 Recovery (切換系統槽位)..."))
        self.run_command_async(
            self.adb("reboot", "recovery"),
            T("已發送重啟至 Recovery 指令！進入後請再選 Apply Update → Apply from ADB，即可點 4b 刷入 Root。"),
        )

    def adb_reboot_system(self):
        self.log(T("\n🎉 正在透過 ADB 將手機重啟進入系統..."))
        self.run_command_async(
            self.adb("reboot"), T("已發送重啟系統指令！刷新 ROM 後首次開機約需 5~10 分鐘，請耐心等候。")
        )

    def check_fastboot(self):
        self.run_command_async([self.get_tool_cmd("fastboot"), "devices"], T("Fastboot 連線檢查完畢"))

    # ------------------------------------------------------------------ Windows USB 驅動
    def find_driver_problems(self):
        """Windows：找出已插上、但沒有驅動的手機 USB 裝置；其他系統回傳 []"""
        if not IS_WIN:
            return []
        ps = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            "$d = @(Get-CimInstance Win32_PnPEntity | Where-Object { $_.PNPDeviceID -like 'USB\\VID_*' "
            "-and $_.ConfigManagerErrorCode -ne 0 } | Select-Object Name,PNPDeviceID,ConfigManagerErrorCode); "
            "if ($d.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject $d -Compress }"
        )
        try:
            r = self.run_capture(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
                timeout=40,
            )
            return parse_usb_problem_devices(r.stdout)
        except Exception:
            log_exc()
            return []

    def driver_problem_text(self, problems):
        names = "、".join(f"{p['name']} (VID {p['vid']}:{p['pid']})" for p in problems)
        return T("⚠️ 偵測到手機的 USB 裝置，但 Windows 沒有它的驅動：{n}\n   → 請到「🧰 裝置工具」按「🔌 檢查 / 安裝 USB 驅動」", n=names)

    def show_driver_problem(self, problems):
        """偵測到插著手機卻缺驅動：寫日誌、狀態列提示；同一組裝置第一次發現時跳出視窗，可以直接修"""
        self.status_label.configure(text=self.mode_text(None) + T("  ·  ⚠️ 缺少 USB 驅動"))
        key = frozenset(f"{p['vid']}:{p['pid']}" for p in problems)
        seen = getattr(self, "_driver_alerted", set())
        if key in seen:
            return
        self._driver_alerted = seen | {key}
        self.log(self.driver_problem_text(problems))
        if self.is_busy() or self.dev_mode is not None:
            return
        xiaomi = any(p["vid"] == "2717" for p in problems)
        names = "\n".join(f"• {p['name']}  (VID {p['vid']} / PID {p['pid']})" for p in problems[:4])
        if xiaomi:
            msg = T("偵測到插著小米手機，但 Windows 沒有它的驅動，所以程式看不到手機：\n\n{n}\n\n"
                    "要現在安裝小米驅動嗎？（會跳出 Windows「是否允許變更」視窗，請按「是」）", n=names)
        else:
            msg = T("偵測到插著手機，但 Windows 沒有它的驅動，所以程式看不到手機：\n\n{n}\n\n"
                    "要現在檢查並安裝 USB 驅動嗎？（會跳出 Windows「是否允許變更」視窗，請按「是」）", n=names)
        if messagebox.askyesno(T("缺少 USB 驅動"), msg, icon="warning"):
            if xiaomi:
                self.install_driver_folder()
            else:
                self.check_usb_driver()
        else:
            self.log(T("ℹ️ 之後可以到「🧰 裝置工具」按「🔌 檢查 / 安裝 USB 驅動」。"))

    def check_usb_driver(self):
        if not IS_WIN:
            messagebox.showinfo(T("USB 驅動"), T("USB 驅動只有 Windows 需要處理。\nLinux / macOS 通常免驅動，Linux 若偵測不到請設定 udev 規則。"))
            return
        if self.is_busy():
            messagebox.showinfo(T("USB 驅動"), T("目前有程序在執行，請稍後再試。"))
            return

        want_xiaomi = False

        def task():
            nonlocal want_xiaomi
            try:
                check()
            finally:
                if want_xiaomi:  # busy 結束後才能開始裝（安裝函式遇到忙碌會拒絕）
                    self.ui(self.install_driver_folder)

        def check():
            nonlocal want_xiaomi
            with self.busy():
                self.tlog(T("\n=== 檢查手機 USB 驅動 ==="))
                problems = self.find_driver_problems()
                if not problems:
                    self.tlog(T("✅ 沒有發現缺少驅動的手機 USB 裝置。"))
                    self.tlog(T("   若手機仍偵測不到：換一條能傳資料的 USB 線、改接電腦後方 USB 2.0 孔、不要經過集線器。"))
                    mode, _ = self.detect_device()
                    self.tlog(T("   目前偵測結果：{m}", m=self.mode_text(mode)))
                    return
                for p in problems:
                    self.tlog(f"⚠️ {p['name']}  (VID {p['vid']} / PID {p['pid']}, {T('錯誤代碼')} {p['code']})")
                if all(p["vid"] == "2717" for p in problems):
                    # 小米的 USB 識別碼不在 Google 驅動的配對名單裡，裝了也綁不上：直接走小米驅動
                    if self.ask_main(messagebox.askyesno, T("安裝小米驅動"),
                                     T("這是小米手機，Google USB 驅動通常綁不上。\n\n要直接安裝小米驅動嗎？\n（選「否」改走 Google 驅動）")):
                        want_xiaomi = True
                        return
                brand = next((USB_VENDORS[p["vid"]][0] for p in problems if p["vid"] in USB_VENDORS), None)
                msg = T("偵測到 {n} 個缺少驅動的手機 USB 裝置：\n\n{l}\n\n要下載 Google USB 驅動並安裝嗎？\n（會跳出 Windows 的「是否允許變更」視窗，請按「是」）",
                        n=len(problems), l="\n".join(f"• {p['name']}  (VID {p['vid']})" for p in problems[:6]))
                if not self.ask_main(messagebox.askyesno, T("安裝 USB 驅動"), msg):
                    self.tlog(T("ℹ️ 已取消。"))
                    return
                if not self.install_google_driver():
                    return  # 下載失敗或你在 Windows 視窗按了「否」：不再追問
                time.sleep(3)
                left = self.find_driver_problems()
                if not left:
                    self.tlog(T("🎉 驅動安裝成功，已偵測到手機！請重新按一次要執行的功能。"))
                    return
                self.tlog(T("⚠️ 驅動已放進 Windows，但這支手機還沒綁上驅動：{d}", d="；".join(f"{p['name']} (VID {p['vid']} / PID {p['pid']})" for p in left)))
                if left[0]["vid"] == "18D1":
                    self.tlog(T("   先試試重新插拔手機（或重新開機）；還是不行就照下面的步驟手動綁定。"))
                else:
                    self.tlog(T("   這支手機的 USB 識別碼不在 Google 驅動的自動配對名單內，需要手動綁定，或改用原廠驅動。"))
                if self.ask_main(messagebox.askyesno, T("自動綁定驅動"),
                                 T("要讓程式自動把驅動綁到這支手機嗎？\n（等同在裝置管理員手動「從磁片安裝」，會跳出 Windows「是否允許變更」視窗）")):
                    if self.auto_bind_driver(left):
                        mode, _ = self.detect_device()
                        self.tlog(T("🎉 驅動已綁定！目前偵測結果：{m}", m=self.mode_text(mode)))
                        return
                    self.tlog(T("⚠️ 自動綁定沒有成功，改用手動步驟。"))
                self.manual_bind_guide(left)
                if left[0]["vid"] != "18D1":
                    self.offer_oem_driver(brand, left)

        threading.Thread(target=task, daemon=True).start()

    XIAOMI_TIP = (
        "小米手機的驅動提示：\n"
        "• Fastboot 畫面通常可用 Google 驅動的「Android Bootloader Interface」綁定（見上方手動綁定）\n"
        "• 小米有些驅動由 Windows Update 提供：按「🔄 重新掃描裝置 / 從 Windows Update 找驅動」，並確認 Windows 允許下載裝置驅動\n"
        "• 還是不行：安裝官方 Mi Flash 工具（附小米的 ADB / Fastboot 驅動），或直接按「📦 安裝小米驅動」（會從刷機小幫手的 GitHub 下載 xiaomi_usb_driver.rar）"
    )

    def run_elevated(self, command, name="elevated"):
        """用 UAC 以系統管理員執行一行 cmd 指令；回傳 (返回碼, 輸出文字)。使用者按「否」時返回碼非 0 且沒有輸出"""
        drv_dir = os.path.join(get_exe_dir(), "drivers")
        os.makedirs(drv_dir, exist_ok=True)
        log = os.path.join(drv_dir, f"{name}_log.txt")
        bat = os.path.join(drv_dir, f"{name}.bat")
        if os.path.exists(log):
            os.remove(log)
        with open(bat, "w", encoding=SHELL_ENCODING, newline="\r\n") as f:
            f.write(f'@echo off\n{command} > "{log}" 2>&1\nexit /b %errorlevel%\n')
        r = self.run_capture(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
             f"$p = Start-Process -FilePath '{bat}' -Verb RunAs -Wait -PassThru -WindowStyle Hidden; exit $p.ExitCode"],
            timeout=180,
        )
        text = ""
        try:
            with open(log, encoding=SHELL_ENCODING, errors="replace") as f:
                text = f.read().strip()
        except Exception:
            log_exc()
        return r.returncode, text

    MIFLASH_DRIVER_DIRS = (
        r"C:\XiaoMi\MiFlash\Driver",
        r"C:\Program Files (x86)\Xiaomi\MiFlash\Driver",
        r"C:\Program Files\Xiaomi\MiFlash\Driver",
        r"C:\Program Files (x86)\XiaoMiFlash\Driver",
    )

    XIAOMI_DRIVER_ARCHIVES = ("xiaomi_usb_driver.rar", "xiaomi_usb_driver.zip", "xiaomi_usb_driver.7z")

    def find_xiaomi_archive(self):
        """程式資料夾（或 drivers 子資料夾，下載的放這裡）裡有沒有小米驅動壓縮檔 (xiaomi_usb_driver.rar)"""
        for folder in (get_exe_dir(), os.path.join(get_exe_dir(), "drivers")):
            for name in self.XIAOMI_DRIVER_ARCHIVES:
                path = os.path.join(folder, name)
                if os.path.isfile(path):
                    return path
        return ""

    def _install_xiaomi_archive_task(self, archive=None):
        """背景執行：沒有 archive 就先從 GitHub Release 下載（核對 SHA-256），再解壓縮並安裝"""
        with self.busy():
            self.tlog(T("\n=== 安裝小米 USB 驅動 ==="))
            if not archive:
                dest = os.path.join(get_exe_dir(), "drivers", XIAOMI_DRIVER_NAME)
                self.tlog(T("🌐 正在從刷機小幫手的 GitHub 下載小米驅動：{u}", u=XIAOMI_DRIVER_URL))
                self.tprogress(0, T("下載小米驅動"))
                try:
                    archive = download_verified(XIAOMI_DRIVER_URL, dest, XIAOMI_DRIVER_SHA256,
                                                self._make_reporthook(T("下載小米驅動")))
                except Exception as e:
                    log_exc()
                    self.tlog(T("❌ 下載小米驅動失敗：{e}", e=e))
                    self.tlog(T("   可以改用 Mi Flash 的驅動資料夾，或把 xiaomi_usb_driver.rar 放在程式資料夾後再按一次。"))
                    return
                self.tlog(T("✅ 下載完成，SHA-256 核對正確：{p}", p=archive))
            dest = os.path.join(get_exe_dir(), "drivers", "xiaomi_usb_driver")
            self.tlog(T("📦 解壓縮 {a}", a=archive))
            ok, info = self.extract_archive(archive, dest)
            if not ok:
                self.tlog(T("❌ 解壓縮失敗：{e}", e=info))
                self.tlog(T("   rar 需要安裝 7-Zip 或 WinRAR（Windows 內建的 tar 有時也能解）。也可以自己解壓縮後，再按這顆按鈕選那個資料夾。"))
                return
            self.tlog(T("✅ 已解壓縮到 {d}（使用 {t}）", d=dest, t=info))
            self._install_folder_task(dest)

    def extract_archive(self, archive, dest):
        """解壓縮 zip / rar / 7z 到 dest；回傳 (是否成功, 說明)。rar 需要 7-Zip、WinRAR 或 Windows 內建 tar"""
        shutil.rmtree(dest, ignore_errors=True)
        os.makedirs(dest, exist_ok=True)
        if archive.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(archive) as zf:
                    zf.extractall(dest)
                return True, "zipfile"
            except Exception as e:
                log_exc()
                return False, str(e)
        pf = [os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
        candidates = []
        for exe in ("7z", "7za", "7zr"):
            w = shutil.which(exe)
            if w:
                candidates.append(("7z", [w, "x", "-y", f"-o{dest}", archive]))
        for base in pf:
            candidates.append(("7-Zip", [os.path.join(base, "7-Zip", "7z.exe"), "x", "-y", f"-o{dest}", archive]))
        for base in pf:
            candidates.append(("UnRAR", [os.path.join(base, "WinRAR", "UnRAR.exe"), "x", "-y", archive, dest + os.sep]))
            candidates.append(("WinRAR", [os.path.join(base, "WinRAR", "WinRAR.exe"), "x", "-y", "-ibck", archive, dest + os.sep]))
        w = shutil.which("unrar")
        if w:
            candidates.append(("unrar", [w, "x", "-y", archive, dest + os.sep]))
        w = shutil.which("tar") or shutil.which("bsdtar")
        if w:
            candidates.append(("tar", [w, "-xf", archive, "-C", dest]))
        last = T("找不到可以解壓縮的工具")
        for name, cmd in candidates:
            if os.path.isabs(cmd[0]) and not os.path.isfile(cmd[0]):
                continue
            try:
                r = self.run_capture(cmd, timeout=180)
            except Exception as e:
                log_exc()
                last = f"{name}: {e}"
                continue
            has_inf = any(n.lower().endswith(".inf") for _r, _d, fs in os.walk(dest) for n in fs)
            if r.returncode == 0 and has_inf:
                return True, name
            last = f"{name}: {(r.stderr or r.stdout or '').strip()[:200] or r.returncode}"
        return False, last

    def install_driver_folder(self):
        """安裝原廠驅動：優先用程式資料夾的 xiaomi_usb_driver.rar；其次 Mi Flash 的 Driver 資料夾；最後讓使用者自己選資料夾"""
        if not IS_WIN:
            messagebox.showinfo(T("USB 驅動"), T("USB 驅動只有 Windows 需要處理。\nLinux / macOS 通常免驅動，Linux 若偵測不到請設定 udev 規則。"))
            return
        if self.is_busy():
            messagebox.showinfo(T("USB 驅動"), T("目前有程序在執行，請稍後再試。"))
            return
        archive = self.find_xiaomi_archive()
        if archive:
            threading.Thread(target=lambda: self._install_xiaomi_archive_task(archive), daemon=True).start()
            return
        if messagebox.askyesno(
                T("安裝小米驅動"),
                T("程式資料夾裡沒有 xiaomi_usb_driver.rar。\n\n要從刷機小幫手的 GitHub 下載小米驅動嗎？（約 {s}，下載後會核對 SHA-256，內容不符就不安裝）\n\n選「否」可改用 Mi Flash 的驅動資料夾，或自己選資料夾。",
                  s=human_size(XIAOMI_DRIVER_SIZE))):
            threading.Thread(target=self._install_xiaomi_archive_task, daemon=True).start()
            return
        folder = next((d for d in self.MIFLASH_DRIVER_DIRS if os.path.isdir(d)), "")
        if folder:
            if not messagebox.askyesno(T("安裝原廠驅動"), T("找到 Mi Flash 的驅動資料夾：\n{d}\n\n要安裝這個資料夾裡的驅動嗎？\n（選「否」可改選別的資料夾）", d=folder)):
                folder = ""
        if not folder:
            if not messagebox.askokcancel(
                T("選擇驅動資料夾"),
                T("請選擇放有原廠驅動 (.inf) 的資料夾（小米 Mi Flash 的 Driver 資料夾也可以）。\n\n也可以把 xiaomi_usb_driver.rar 放在程式（FlasherTool）的同一個資料夾，再按一次這顆按鈕。")):
                return
            folder = filedialog.askdirectory(title=T("選擇驅動資料夾"))
            if not folder:
                return
        if not any(n.lower().endswith(".inf") for _r, _d, fs in os.walk(folder) for n in fs):
            messagebox.showinfo(T("安裝原廠驅動"), T("這個資料夾裡找不到 .inf 驅動檔：\n{d}", d=folder))
            return
        threading.Thread(target=lambda: self._install_folder_task_busy(folder), daemon=True).start()

    def _install_folder_task_busy(self, folder):
        with self.busy():
            self.tlog(T("\n=== 安裝原廠驅動 ==="))
            self._install_folder_task(folder)

    def _install_folder_task(self, folder):
        """把資料夾裡所有 .inf 用 pnputil 裝進系統，再確認手機是否綁上驅動（在背景執行緒、busy 狀態下呼叫）"""
        infs = [os.path.join(r, n) for r, _d, fs in os.walk(folder) for n in fs if n.lower().endswith(".inf")]
        self.tlog(T("📁 {d}（{n} 個 .inf）", d=folder, n=len(infs)))
        self.tlog(T("🔐 即將安裝驅動，請在 Windows 跳出的視窗按「是」..."))
        try:
            rc, text = self.run_elevated(f'pnputil /add-driver "{os.path.join(folder, "*.inf")}" /subdirs /install', "install_folder")
        except Exception as e:
            log_exc()
            self.tlog(T("❌ 安裝驅動失敗: {e}", e=e))
            return
        if text:
            self.tlog(text[-1500:])
        if rc not in (0, 3010):
            if not text:
                self.tlog(T("❌ 沒有完成安裝（可能在 Windows 視窗按了「否」）。返回碼 {rc}", rc=rc))
                return
            self.tlog(T("⚠️ 部分驅動沒有安裝成功（返回碼 {rc}）；其他品牌的驅動不適用於這台電腦是正常的，繼續檢查手機。", rc=rc))
        self.tlog(T("⏳ 等待 Windows 套用驅動（最多約 20 秒）..."))
        left = self.find_driver_problems()
        for _ in range(10):
            if not left:
                break
            time.sleep(2)
            left = self.find_driver_problems()
        if not left:
            mode, _ = self.detect_device()
            self.tlog(T("🎉 Windows 已經替手機配好驅動！目前偵測結果：{m}", m=self.mode_text(mode)))
            return
        self.tlog(T("⚠️ 驅動已裝進系統，但手機還沒綁上：{d}", d="；".join(f"{p['name']} (VID {p['vid']} / PID {p['pid']})" for p in left)))
        self.tlog(T("   請重新插拔手機；還是不行，按「🔄 重新掃描裝置」，或在裝置管理員對「Android」→ 更新驅動程式 →「讓我從清單中挑選」手動選這個品牌的驅動。"))

    def rescan_usb_devices(self):
        """請 Windows 重新掃描硬體並重新配對驅動 (pnputil /scan-devices)，Windows 會自己去 Windows Update 找驅動"""
        if not IS_WIN:
            messagebox.showinfo(T("USB 驅動"), T("USB 驅動只有 Windows 需要處理。\nLinux / macOS 通常免驅動，Linux 若偵測不到請設定 udev 規則。"))
            return
        if self.is_busy():
            messagebox.showinfo(T("USB 驅動"), T("目前有程序在執行，請稍後再試。"))
            return

        def task():
            with self.busy():
                self.tlog(T("\n=== 重新掃描裝置並讓 Windows 找驅動 ==="))
                before = self.find_driver_problems()
                for p in before:
                    self.tlog(f"⚠️ {p['name']}  (VID {p['vid']} / PID {p['pid']}, {T('錯誤代碼')} {p['code']})")
                if any(p["vid"] == "2717" for p in before):
                    self.tlog(T(self.XIAOMI_TIP))
                self.tlog(T("🔐 即將請 Windows 重新掃描硬體，請在跳出的視窗按「是」..."))
                try:
                    rc, text = self.run_elevated("pnputil /scan-devices", "rescan")
                except Exception as e:
                    log_exc()
                    self.tlog(T("❌ 重新掃描失敗: {e}", e=e))
                    return
                if text:
                    self.tlog(text)
                if rc != 0 and not text:
                    self.tlog(T("❌ 沒有完成掃描（可能在 Windows 視窗按了「否」）。返回碼 {rc}", rc=rc))
                    return
                self.tlog(T("⏳ 等待 Windows 套用驅動（最多約 20 秒）..."))
                left = before
                for _ in range(10):
                    time.sleep(2)
                    left = self.find_driver_problems()
                    if not left:
                        break
                if not left:
                    mode, _ = self.detect_device()
                    self.tlog(T("🎉 Windows 已經替手機配好驅動！目前偵測結果：{m}", m=self.mode_text(mode)))
                    return
                self.tlog(T("⚠️ 掃描完了，但手機仍缺驅動。可以到 Windows Update 的「進階選項 → 選用更新」看有沒有驅動程式更新，或用「🔌 檢查 / 安裝 USB 驅動」手動綁定。"))
                if self.ask_main(messagebox.askyesno, T("到 Windows Update 找驅動"),
                                 T("Windows 還沒替手機找到驅動。\n\n要開啟 Windows Update 的「選用更新」頁面嗎？\n（若有「驅動程式更新」，勾選並安裝；之後重新插拔手機）")):
                    try:
                        os.startfile("ms-settings:windowsupdate-optionalupdates")
                    except Exception as e:
                        log_exc()
                        self.tlog(T("❌ 無法開啟設定：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def auto_bind_driver(self, problems):
        """用 SetupAPI 強制把 Google INF 綁到缺驅動的手機 (等同裝置管理員「從磁片安裝」)；回傳是否已解決。在背景執行緒呼叫"""
        inf = getattr(self, "google_inf", "") or ""
        if not inf:
            for root, _d, files in os.walk(os.path.join(get_exe_dir(), "drivers")):
                if "android_winusb.inf" in files:
                    inf = os.path.join(root, "android_winusb.inf")
                    break
        if not inf:
            self.tlog(T("❌ 找不到 android_winusb.inf，請先按「🔌 檢查 / 安裝 USB 驅動」下載驅動。"))
            return False
        fastboot = self.ask_main(
            messagebox.askyesno, T("手機目前的模式"),
            T("手機現在是停在 Fastboot (Bootloader) 畫面嗎？\n\n是：綁定 Android Bootloader Interface\n否：綁定 Android ADB Interface（系統或 Recovery）"))
        want = "Bootloader" if fastboot else "ADB Interface"
        drv_dir = os.path.join(get_exe_dir(), "drivers")
        os.makedirs(drv_dir, exist_ok=True)
        ps1 = os.path.join(drv_dir, "auto_bind.ps1")
        with open(ps1, "w", encoding="utf-8-sig") as f:
            f.write(AUTO_BIND_PS)
        ids = "|".join(p["id"] for p in problems)
        self.tlog(T("🪄 自動綁定驅動：{w}", w=want))
        self.tlog(T("🔐 即將綁定驅動，請在 Windows 跳出的視窗按「是」..."))
        try:
            rc, text = self.run_elevated(
                f'powershell -NoProfile -ExecutionPolicy Bypass -File "{ps1}" -Inf "{inf}" -Ids "{ids}" -Want "{want}"', "auto_bind")
        except Exception as e:
            log_exc()
            self.tlog(T("❌ 自動綁定失敗: {e}", e=e))
            return False
        if text:
            self.tlog(text[-2500:])
        elif rc != 0:
            self.tlog(T("❌ 沒有完成綁定（可能在 Windows 視窗按了「否」）。返回碼 {rc}", rc=rc))
            return False
        self.tlog(T("⏳ 等待 Windows 套用驅動（最多約 20 秒）..."))
        left = self.find_driver_problems()
        for _ in range(10):
            if not left:
                break
            time.sleep(2)
            left = self.find_driver_problems()
        return not left

    def manual_bind_guide(self, problems):
        """驅動已在系統裡但沒自動配對時，帶使用者在裝置管理員用「從磁片安裝」手動綁定"""
        inf = getattr(self, "google_inf", "") or ""
        if not inf:  # 之前已經下載過
            for root, _d, files in os.walk(os.path.join(get_exe_dir(), "drivers")):
                if "android_winusb.inf" in files:
                    inf = os.path.join(root, "android_winusb.inf")
                    break
        steps = T(
            "在「裝置管理員」找到帶黃色驚嘆號的「Android」，依序操作：\n"
            "1. 按右鍵 →「更新驅動程式」→「瀏覽我的電腦以尋找驅動程式」→「讓我從清單中挑選」\n"
            "2. 選「Android Device」（沒有就選「顯示所有裝置」），按「從磁片安裝」\n"
            "3. 瀏覽並選這個檔案（路徑已複製，可直接貼上）：\n   {inf}\n"
            "4. 型號選「Android Bootloader Interface」（Fastboot 用）；系統裡用 ADB 則選「Android ADB Interface」\n"
            "5. 出現警告按「是」，完成後輸入 fastboot devices 確認", inf=inf)
        self.tlog(T("🧭 手動綁定步驟：") + "\n" + steps)
        if any(p["vid"] == "2717" for p in problems):
            self.tlog(T(self.XIAOMI_TIP))
        if not self.ask_main(messagebox.askyesno, T("手動綁定驅動"), steps + "\n\n" + T("要幫你開啟「裝置管理員」和驅動資料夾嗎？")):
            return
        if inf:
            self.ui(lambda: (self.clipboard_clear(), self.clipboard_append(inf)))
            try:
                os.startfile(os.path.dirname(inf))
            except Exception:
                log_exc()
        try:
            subprocess.Popen(["mmc.exe", "devmgmt.msc"])
        except Exception as e:
            log_exc()
            self.tlog(T("❌ 無法開啟裝置管理員：{e}", e=e))

    def offer_oem_driver(self, brand, problems):
        vid = problems[0]["vid"] if problems else ""
        name, page = USB_VENDORS.get(vid, (brand, None))
        if page is None:
            from urllib.parse import quote_plus
            q = quote_plus(f"{name or T('手機品牌')} USB driver Windows adb fastboot")
            page = f"https://www.google.com/search?q={q}"
        label = name or T("手機原廠")
        if self.ask_main(messagebox.askyesno, T("需要原廠驅動"),
                         T("這支手機需要 {b} 的原廠 USB 驅動。\n\n要開啟下載頁面嗎？\n（安裝原廠驅動後，再重新插拔手機）", b=label)):
            self.tlog(T("🌐 已開啟 {b} 驅動頁面：{u}", b=label, u=page))
            webbrowser.open(page)
        else:
            self.tlog(T("ℹ️ 其他品牌驅動清單：{u}", u=OEM_DRIVER_PAGE))

    def install_google_driver(self):
        """下載 Google USB 驅動並用 pnputil 安裝（需要使用者在 UAC 視窗按「是」）；回傳是否安裝成功"""
        drv_dir = os.path.join(get_exe_dir(), "drivers")
        zip_path = os.path.join(drv_dir, "google_usb_driver.zip")
        extract = os.path.join(drv_dir, "google_usb_driver")
        try:
            os.makedirs(drv_dir, exist_ok=True)
            self.tlog(T("🌐 正在從 Google 下載 USB 驅動: {u}", u=GOOGLE_USB_DRIVER_URL))
            self.update_progress_ui(0, T("下載 USB 驅動"))
            urllib.request.urlretrieve(GOOGLE_USB_DRIVER_URL, zip_path, reporthook=self._make_reporthook(T("下載 USB 驅動")))
            shutil.rmtree(extract, ignore_errors=True)
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(extract)
            inf = None
            for root, _d, files in os.walk(extract):
                if "android_winusb.inf" in files:
                    inf = os.path.join(root, "android_winusb.inf")
                    break
            if not inf:
                raise RuntimeError(T("壓縮檔裡找不到 android_winusb.inf"))
            self.tlog(T("📦 驅動已解壓縮：{p}", p=inf))
            self.google_inf = inf
        except Exception as e:
            log_exc()
            self.tlog(T("❌ 下載驅動失敗: {e}", e=e))
            return False

        log = os.path.join(drv_dir, "install_log.txt")
        bat = os.path.join(drv_dir, "install_driver.bat")
        try:
            if os.path.exists(log):
                os.remove(log)
            with open(bat, "w", encoding=SHELL_ENCODING, newline="\r\n") as f:
                f.write(f'@echo off\npnputil /add-driver "{inf}" /install > "{log}" 2>&1\nexit /b %errorlevel%\n')
            self.tlog(T("🔐 即將安裝驅動，請在 Windows 跳出的視窗按「是」..."))
            r = self.run_capture(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
                 f"$p = Start-Process -FilePath '{bat}' -Verb RunAs -Wait -PassThru -WindowStyle Hidden; exit $p.ExitCode"],
                timeout=180,
            )
        except Exception as e:
            log_exc()
            self.tlog(T("❌ 安裝驅動失敗: {e}", e=e))
            return False
        text = ""
        try:
            with open(log, encoding=SHELL_ENCODING, errors="replace") as f:
                text = f.read().strip()
        except Exception:
            log_exc()
        if text:
            self.tlog(text)
        if r.returncode in (0, 3010):  # 3010 = 成功，但需要重新開機
            self.tprogress(100, T("✅ 驅動安裝完成"))
            if r.returncode == 3010:
                self.tlog(T("ℹ️ Windows 表示需要重新開機才能完成安裝。"))
            return True
        if not text:
            self.tlog(T("❌ 沒有完成安裝（可能在 Windows 視窗按了「否」）。返回碼 {rc}", rc=r.returncode))
        else:
            self.tlog(T("❌ 驅動安裝失敗，返回碼 {rc}", rc=r.returncode))
        return False

    # ------------------------------------------------------------------ 無線 ADB
    @staticmethod
    def normalize_host(text):
        """「192.168.1.23」→「192.168.1.23:5555」；去掉空白與前面的 adb connect"""
        h = (text or "").strip()
        h = re.sub(r"^(adb\s+)?connect\s+", "", h, flags=re.I).strip()
        if not h:
            return ""
        if ":" not in h:
            h += ":5555"
        return h

    def remember_host(self, host):
        hosts = [h for h in (self.settings.get("wifi_hosts") or []) if h != host]
        hosts.insert(0, host)
        self.settings["wifi_hosts"] = hosts[:8]
        self.settings["wifi_last"] = host
        self.save_settings()
        try:
            self.wifi_host.configure(values=self.settings["wifi_hosts"])
            self.wifi_host.set(host)
        except Exception:
            log_exc()

    def _adb_connect(self, host, quiet=False, timeout=20):
        """在背景執行緒呼叫：adb connect，成功回傳 True"""
        adb = self.get_tool_cmd("adb")
        if not quiet:
            self.tlog(f"❯ adb connect {host}")
        try:
            r = self.run_capture([adb, "connect", host], timeout=timeout)
        except subprocess.TimeoutExpired:
            log_exc(logging.DEBUG)
            r = None
        except FileNotFoundError:
            log_exc(logging.DEBUG)
            self.tlog(T("❌ 找不到 adb，請先點擊「⬇️ ADB」按鈕下載。"))
            return False
        out = (self.proc_output(r) if r is not None else "").strip()
        ok = r is not None and ("connected to" in out or "already connected" in out) and "failed" not in out.lower()
        if ok:
            self._wifi_active = host  # 斷線時 wifi_keepalive 會自動重連這個位址
            if getattr(self, "_wifi_lost", False):
                self._wifi_lost = False
                self.tlog(T("📶 已重新連上 {h}", h=host))
            self.preferred_serial = host  # 同時也插著 USB 時，優先操作這個無線連線
            self.ui(self.remember_host, host)
            self.tlog(T("✅ 已用無線連上 {h}", h=host))
            if getattr(self, "_dev_event", None):
                self._dev_event.set()
        elif not quiet:
            if out:
                self.tlog(out)
            self.tlog(T("❌ 無法連到 {h}。請確認：\n"
                        "  1. 手機和電腦在同一個 Wi-Fi（不能一個用行動網路）\n"
                        "  2. 手機已開啟「無線偵錯」，或先用 USB 按「📡 用 USB 開啟無線並連線」開啟 5555 埠\n"
                        "  3. Android 11 以上的「無線偵錯」埠號每次會變，請看手機畫面上的 IP:埠號\n"
                        "  4. 第一次連線要在手機上按「允許」；新手機可能要先「🔐 配對碼配對」", h=host))
        return ok

    def wifi_connect(self):
        host = self.normalize_host(self.wifi_host.get())
        if not host:
            messagebox.showwarning(T("缺少 IP"), T("請輸入手機的 IP，例如 192.168.1.23:5555"))
            return
        self.wifi_host.set(host)
        threading.Thread(target=self._adb_connect, args=(host,), daemon=True).start()

    def wifi_disconnect(self):
        host = self.normalize_host(self.wifi_host.get())
        adb = self.get_tool_cmd("adb")

        def task():
            cmd = [adb, "disconnect"] + ([host] if host else [])
            self.tlog("❯ " + " ".join(["adb"] + cmd[1:]))
            try:
                out = self.proc_output(self.run_capture(cmd, timeout=15)).strip()
                self.tlog(out or T("✅ 已中斷"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 發生例外錯誤: {e}", e=e))
            if self.preferred_serial == host:
                self.preferred_serial = None
            if not host or getattr(self, "_wifi_active", None) == host:
                self._wifi_active, self._wifi_lost = None, False  # 使用者主動中斷：不再自動重連
            if getattr(self, "_dev_event", None):
                self._dev_event.set()
        threading.Thread(target=task, daemon=True).start()

    def wifi_enable_from_usb(self):
        """USB 連著時：抓 wlan IP → adb tcpip 5555 → adb connect IP:5555"""
        if self.dev_mode != "adb" or not self.dev_serial:
            messagebox.showinfo(T("需要 USB 連線"), T("請先用 USB 線連接手機，並開機到系統（狀態列顯示「系統 (ADB)」）再按一次。"))
            return
        if ":" in self.dev_serial:
            messagebox.showinfo(T("已是無線連線"), T("目前已經是用無線連線（{s}）。", s=self.dev_serial))
            return
        serial = self.dev_serial
        adb = self.get_tool_cmd("adb")

        def task():
            self.tlog(T("\n=== 用 USB 開啟無線 ADB ==="))
            out = self.proc_output(self.run_capture(
                [adb, "-s", serial, "shell", "ip -f inet addr show wlan0; ip route"], timeout=15))
            ips = [m for m in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out) + re.findall(r"src (\d+\.\d+\.\d+\.\d+)", out)
                   if not m.startswith("127.")]
            if not ips:
                self.tlog(T("❌ 抓不到手機的 Wi-Fi IP：請確認手機已連上 Wi-Fi（行動網路不行）。"))
                return
            ip = ips[0]
            self.tlog(T("📶 手機 Wi-Fi IP：{ip}", ip=ip))
            self.tlog(f"❯ adb -s {serial} tcpip 5555")
            self.tlog(self.proc_output(self.run_capture([adb, "-s", serial, "tcpip", "5555"], timeout=20)).strip())
            time.sleep(2.5)  # 手機上的 adbd 重新啟動需要一點時間
            for _ in range(3):
                if self._adb_connect(f"{ip}:5555", quiet=_ < 2):
                    self.tlog(T("💡 現在可以拔掉 USB 線了；手機重開機後要重新用 USB 開啟一次（Android 11 以上也可用無線偵錯配對）。"))
                    return
                time.sleep(2)
        threading.Thread(target=task, daemon=True).start()

    def wifi_pair(self, prefill=None):
        """Android 11+ 無線偵錯配對：adb pair IP:埠號 配對碼，成功後再連線"""
        from tkinter import simpledialog
        addr = prefill or simpledialog.askstring(
            T("配對碼配對"),
            T("在手機：設定 → 開發人員選項 → 無線偵錯 → 「使用配對碼配對裝置」\n\n請輸入彈窗上的「IP 位址和通訊埠」（例如 192.168.1.23:37155）："),
            parent=self)
        addr = (addr or "").strip()
        if not addr:
            return
        if ":" not in addr:
            messagebox.showwarning(T("格式不對"), T("配對要包含埠號，例如 192.168.1.23:37155（看手機配對畫面上的數字）。"))
            return
        code = simpledialog.askstring(T("配對碼配對"), T("請輸入手機上顯示的 6 位數配對碼："), parent=self)
        code = re.sub(r"\D", "", code or "")
        if not code:
            return
        adb = self.get_tool_cmd("adb")
        ip = addr.split(":")[0]

        def task():
            self.tlog(f"❯ adb pair {addr} ******")
            try:
                out = self.proc_output(self.run_capture([adb, "pair", addr, code], timeout=30)).strip()
            except Exception as e:
                log_exc()
                out = str(e)
            self.tlog(out)
            if "Successfully paired" not in out:
                self.tlog(T("❌ 配對失敗：配對碼約 1 分鐘就會失效，埠號也每次不同，請在手機上重新產生後再試。"))
                return
            self.tlog(T("✅ 配對成功"))
            # 配對後手機會用 mDNS 公告連線用的埠號，先試著自動找到並連線
            for _ in range(5):
                time.sleep(1.5)
                try:
                    out = self.proc_output(self.run_capture([adb, "mdns", "services"], timeout=8))
                except Exception:
                    log_exc()
                    out = ""
                m = re.search(r"_adb-tls-connect\S*\s+(" + re.escape(ip) + r":\d+)", out)
                if m:
                    self.ui(self.wifi_host.set, m.group(1))
                    if self._adb_connect(m.group(1)):
                        return
                    break
            self.tlog(T("👉 請輸入「無線偵錯」主畫面上的「IP 位址和通訊埠」（跟配對用的埠號不同）來連線。"))
            self.ui(self.wifi_host.set, ip + ":")
            self.ui(self.wifi_host._entry.focus_set)
        threading.Thread(target=task, daemon=True).start()

    def goto_wifi(self):
        """狀態列「📶 無線」：切到裝置工具分頁、展開無線區塊、捲到那裡並把游標放進 IP 欄位"""
        try:
            self.tabs.set(T("🧰 裝置工具"))
            self.on_tab_change()
        except Exception:
            log_exc()
        opener = getattr(self, "_section_openers", {}).get("wifi")
        if opener:
            opener()

        def scroll():
            try:
                self.update_idletasks()
                canvas = self.tools_scroll._parent_canvas
                inner_h = max(1, self.tools_scroll.winfo_height())
                canvas.yview_moveto(max(0.0, (self.wifi_section.winfo_y() - 8) / inner_h))
                self.wifi_host._entry.focus_set()
            except Exception:
                log_exc()
        self.after(120, scroll)

    def wifi_scan(self):
        """搜尋區網內可無線連線的手機：先問 adb mDNS（Android 11+ 無線偵錯），再掃同網段的 5555 埠"""
        self.btn_wifi_scan.configure(state="disabled", text=T("🔍 搜尋中…"))
        for w in self.wifi_results.winfo_children():
            w.destroy()
        adb = self.get_tool_cmd("adb")

        def task():
            found = {}  # host → (說明, 是否需要配對)
            try:
                out = self.proc_output(self.run_capture([adb, "mdns", "services"], timeout=10))
                for line in out.splitlines():
                    m = re.search(r"^(\S+)\s+(_adb[\w.-]*)\s+(\d+\.\d+\.\d+\.\d+:\d+)", line.strip())
                    if not m:
                        continue
                    name, svc, host = m.groups()
                    if "pairing" in svc:
                        found.setdefault(host, (T("等待配對（{n}）", n=name), True))
                    else:
                        found[host] = (T("無線偵錯（{n}）", n=name), False)
            except Exception:
                log_exc()
            for ip in scan_port_5555():
                found.setdefault(f"{ip}:5555", (T("已開啟 5555 埠"), False))
            self.ui(self._show_wifi_results, found)

        threading.Thread(target=task, daemon=True).start()

    def _show_wifi_results(self, found):
        self.btn_wifi_scan.configure(state="normal", text=T("🔍 自動搜尋區網內的手機"))
        for w in self.wifi_results.winfo_children():
            w.destroy()
        if not found:
            ctk.CTkLabel(self.wifi_results, text=T("沒找到可連線的手機。請確認手機和電腦在同一個 Wi-Fi，並已開啟「無線偵錯」，或先用 USB 按「📡 用 USB 開啟無線並連線」。"),
                         text_color=C_MUTED, anchor="w", justify="left", wraplength=520).grid(row=0, column=0, sticky="w", padx=4)
            self.log(T("📶 區網內沒找到可連線的手機"))
            return
        self.log(T("📶 找到 {n} 個可連線的位址，點一下就能連線", n=len(found)))
        for i, (host, (desc, need_pair)) in enumerate(sorted(found.items())):
            if need_pair:
                cmd = lambda h=host: self.wifi_pair(prefill=h)
                text = f"🔐 {host}  ·  {desc}  ·  " + T("點此配對")
                color = ("#6366F1", "#4F46E5")
            else:
                cmd = lambda h=host: (self.wifi_host.set(h), self.wifi_connect())
                text = f"🔗 {host}  ·  {desc}"
                color = ("#0EA5E9", "#0284C7")
            ctk.CTkButton(self.wifi_results, text=text, anchor="w", height=28, fg_color=color[0], hover_color=color[1],
                          command=cmd).grid(row=i, column=0, sticky="ew", pady=2)

    def wifi_qr_pair(self):
        """Android 11+ QR code 配對：電腦顯示 WIFI:T:ADB;S:名稱;P:密碼;; 的 QR code，
        手機掃描後會用 mDNS 公告 _adb-tls-pairing 服務（名稱就是 S），程式偵測到後自動 adb pair 並連線"""
        try:
            import qrcode
        except ImportError:
            log_exc(logging.DEBUG)
            messagebox.showwarning(T("QR code 配對"), T("找不到 QR code 元件，請改用「🔐 配對碼配對」。"))
            return
        import secrets
        import string
        name = "flasher-" + secrets.token_hex(3)
        pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
        qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr.add_data(f"WIFI:T:ADB;S:{name};P:{pw};;")
        qr.make(fit=True)
        matrix = qr.get_matrix()

        win = ctk.CTkToplevel(self)
        win.title(T("QR code 配對"))
        win.transient(self)
        win.resizable(False, False)
        ctk.CTkLabel(win, text=T("在手機：設定 → 開發人員選項 → 無線偵錯 → 「使用 QR code 配對裝置」，\n用手機掃描下面的 QR code（手機和電腦要在同一個 Wi-Fi）。"),
                     justify="left", anchor="w").pack(padx=18, pady=(16, 8), fill="x")
        try:  # tk.Canvas 用實際像素，依 Windows 縮放比例放大，讓 QR code 在高解析度螢幕也夠大好掃
            sc = ctk.ScalingTracker.get_window_scaling(self) or 1.0
        except Exception:
            log_exc()
            sc = 1.0
        cell = max(6, round(9 * sc))
        size = len(matrix) * cell
        cv = tk.Canvas(win, width=size, height=size, bg="white", highlightthickness=0)
        for y, row in enumerate(matrix):
            for x, on in enumerate(row):
                if on:
                    cv.create_rectangle(x * cell, y * cell, (x + 1) * cell, (y + 1) * cell, fill="black", width=0)
        cv.pack(padx=18, pady=4)
        status = ctk.CTkLabel(win, text=T("⏳ 等待手機掃描…"), text_color=C_MUTED, justify="left", wraplength=420)
        status.pack(padx=18, pady=(8, 4))
        stop = threading.Event()
        ctk.CTkButton(win, text=T("取消"), width=90, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=lambda: (stop.set(), win.destroy())).pack(pady=(4, 16))
        win.protocol("WM_DELETE_WINDOW", lambda: (stop.set(), win.destroy()))
        win.after(150, win.lift)
        adb = self.get_tool_cmd("adb")

        def set_status(text, color=None):
            def f():
                try:
                    status.configure(text=text, **({"text_color": color} if color else {}))
                except Exception:
                    log_exc()
            self.ui(f)

        def mdns():
            try:
                return self.proc_output(self.run_capture([adb, "mdns", "services"], timeout=8))
            except Exception:
                log_exc()
                return ""

        def task():
            self.tlog(T("📷 QR code 配對：等待手機掃描（{n}）…", n=name))
            deadline = time.time() + 180
            host = None
            while not stop.is_set() and time.time() < deadline:
                m = re.search(re.escape(name) + r"\S*\s+_adb-tls-pairing\S*\s+(\d+\.\d+\.\d+\.\d+:\d+)", mdns())
                if m:
                    host = m.group(1)
                    break
                time.sleep(1)
            if stop.is_set():
                self.tlog(T("⏹ 已取消 QR code 配對"))
                return
            if not host:
                set_status(T("❌ 3 分鐘內沒偵測到手機掃描。可能是網路擋了 mDNS（公司／訪客網路、AP 隔離），請改用「🔐 配對碼配對」。"), "#E5484D")
                self.tlog(T("❌ QR code 配對逾時，沒偵測到手機"))
                return
            set_status(T("🔐 手機已掃描（{h}），配對中…", h=host))
            self.tlog(f"❯ adb pair {host} ******")
            try:
                out = self.proc_output(self.run_capture([adb, "pair", host, pw], timeout=30)).strip()
            except Exception as e:
                log_exc()
                out = str(e)
            self.tlog(out)
            if "Successfully paired" not in out:
                set_status(T("❌ 配對失敗，請關閉視窗再試一次，或改用「🔐 配對碼配對」。"), "#E5484D")
                return
            ip = host.split(":")[0]
            set_status(T("✅ 配對成功，正在連線…"), "#2E9E5B")
            for _ in range(8):
                m = re.search(r"_adb-tls-connect\S*\s+(" + re.escape(ip) + r":\d+)", mdns())
                if m:
                    self.ui(self.wifi_host.set, m.group(1))
                    if self._adb_connect(m.group(1)):
                        set_status(T("✅ 已連線 {h}", h=m.group(1)), "#2E9E5B")
                        self.ui(lambda: win.after(1500, win.destroy))
                        return
                    break
                time.sleep(1.5)
            set_status(T("✅ 配對成功，但沒找到連線埠號：請在「無線偵錯」主畫面看「IP 位址和通訊埠」，輸入到 IP 欄位後按連線。"), "#D98E04")
            self.ui(self.wifi_host.set, ip + ":")

        threading.Thread(target=task, daemon=True).start()

    SETTINGS_FILES = ("flasher_settings.json", "app_names_cache.json", "launcher_categories.json",
                      ".flasher_history", "flash_history.jsonl", "restore_points.json")

    def export_settings(self):
        path = filedialog.asksaveasfilename(
            initialdir=self.last_dir("settings"), initialfile=f"FlasherTool_settings_{timestamp()}.zip",
            defaultextension=".zip", filetypes=[("ZIP", "*.zip")], title=T("匯出設定"),
        )
        if not path:
            return
        self.remember_dir("settings", path)
        self.save_settings()
        n = 0
        try:
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
                for name in self.SETTINGS_FILES:
                    f = os.path.join(get_exe_dir(), name)
                    if os.path.isfile(f):
                        zf.write(f, name)
                        n += 1
            self.log(T("📤 已匯出 {n} 個設定檔：{p}", n=n, p=path))
        except Exception as e:
            log_exc()
            self.log(T("❌ 匯出失敗：{e}", e=e))

    def import_settings(self):
        path = filedialog.askopenfilename(initialdir=self.last_dir("settings"), filetypes=[("ZIP", "*.zip")],
                                          title=T("匯入設定"))
        if not path:
            return
        try:
            with zipfile.ZipFile(path) as zf:
                names = [n for n in zf.namelist() if n in self.SETTINGS_FILES]
                if not names:
                    messagebox.showwarning(T("匯入設定"), T("這個檔案裡沒有刷機小幫手的設定。"))
                    return
                if not messagebox.askyesno(T("匯入設定"), T("將以這個檔案覆蓋目前的設定：\n\n{f}\n\n完成後需要重新啟動程式，確定嗎？",
                                                           f="\n".join("  • " + n for n in names))):
                    return
                for n in names:
                    with open(os.path.join(get_exe_dir(), n), "wb") as out:
                        out.write(zf.read(n))
        except Exception as e:
            log_exc()
            self.log(T("❌ 匯入失敗：{e}", e=e))
            return
        self._skip_save = True  # 關閉時不要用記憶體裡的舊設定蓋掉剛匯入的
        self.log(T("📥 已匯入 {n} 個設定檔", n=len(names)))
        if messagebox.askyesno(T("匯入設定"), T("設定已匯入，要現在重新啟動程式嗎？")):
            self.restart_app()

    def install_mobile_app(self):
        """下載 GitHub 上最新的手機版（標籤 android-v*）並 adb install 到目前的手機"""
        if self.dev_mode != "adb":
            messagebox.showinfo(T("安裝手機版"), T("請先讓手機開機進系統，並用 USB 或無線連上（狀態列顯示「系統 (ADB)」）。"))
            return

        def task():
            with self.busy():
                try:
                    self.tlog(T("\n=== 安裝刷機小幫手手機版 ==="))
                    req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=30",
                                                 headers={"User-Agent": "FlasherTool"})
                    with urllib.request.urlopen(req, timeout=20) as r:
                        rels = json.loads(r.read().decode("utf-8"))
                    rel = next((x for x in rels if str(x.get("tag_name", "")).startswith("android-v")), None)
                    asset = next((a for a in (rel or {}).get("assets", []) if a["name"].endswith(".apk")), None)
                    if not asset:
                        self.tlog(T("❌ GitHub 上還沒有手機版的 APK"))
                        return
                    folder = os.path.join(get_exe_dir(), "downloads")
                    os.makedirs(folder, exist_ok=True)
                    path = os.path.join(folder, asset["name"])
                    self.tlog(T("📥 下載 {n}（{s:.1f} MB）", n=asset["name"], s=asset.get("size", 0) / 1024 ** 2))
                    if not (os.path.isfile(path) and os.path.getsize(path) == asset.get("size")):
                        urllib.request.urlretrieve(asset["browser_download_url"], path,
                                                   reporthook=self._make_reporthook(T("下載手機版")))
                    expected = (asset.get("digest") or "").removeprefix("sha256:").lower()
                    if expected and file_sha256(path) != expected:
                        os.remove(path)
                        self.tlog(T("❌ SHA-256 校驗不符，檔案可能損毀，已刪除，請重新下載"))
                        return
                    self.tlog(T("📲 安裝到手機…（手機上如果跳出確認，請按允許）"))
                    out = self.proc_output(self.run_capture(self.adb("install", "-r", path), timeout=300)).strip()
                    self.tlog(out)
                    if "Success" in out:
                        self.tlog(T("🎉 手機版已安裝，在手機的應用程式清單找「刷機小幫手」"))
                    elif "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in out:
                        self.tlog(T("❌ 手機上已有不同簽章的舊版（例如測試版），請先在手機上移除「刷機小幫手」再安裝"))
                except Exception as e:
                    log_exc()
                    self.tlog(T("❌ 安裝失敗：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def wifi_keepalive(self):
        """每 10 秒檢查：之前用無線連上的手機不見了就悄悄重連（直到使用者按「中斷」）"""
        self.after(10000, self.wifi_keepalive)
        host = getattr(self, "_wifi_active", None)
        if not host or not self.wifi_keep.get() or self.is_busy() or getattr(self, "_wifi_retrying", False):
            return
        present = any(sr == host and st == "device" for sr, st in (getattr(self, "_adb_devs", None) or []))
        if present:
            if getattr(self, "_wifi_lost", False):
                self._wifi_lost = False
                self.log(T("📶 已重新連上 {h}", h=host))
            return
        if not getattr(self, "_wifi_lost", False):
            self._wifi_lost = True
            self.log(T("📶 無線連線 {h} 中斷，背景自動重連中…（按「⛔ 中斷」可停止）", h=host))
        self._wifi_retrying = True

        def task():
            try:
                self._adb_connect(host, quiet=True, timeout=8)
            finally:
                self._wifi_retrying = False
        threading.Thread(target=task, daemon=True).start()

    def wifi_auto_reconnect(self):
        host = self.settings.get("wifi_last")
        if self.settings.get("wifi_auto") and host:
            self.log(T("📶 自動重新連線上次的無線 IP：{h}", h=host))
            threading.Thread(target=self._adb_connect, args=(host,), daemon=True).start()

    def check_adb(self):
        adb = self.get_tool_cmd("adb")

        def check_seq():
            self.tlog(T("\n=== 檢查 ADB 版本與裝置連線 ==="))
            try:
                for cmd in ([adb, "version"], [adb, "devices", "-l"]):
                    self.tlog(T("\n> 執行: {c}", c=" ".join(cmd)))
                    out = self.proc_output(self.run_capture(cmd, timeout=20))
                    if out:
                        self.tlog(out)
                self.tlog(T("✅ ADB 連線與版本檢查完畢"))
            except FileNotFoundError:
                log_exc(logging.DEBUG)
                self.tlog(T("❌ 找不到 adb，請先點擊「⬇️ ADB」按鈕下載。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 發生例外錯誤: {e}", e=e))

        threading.Thread(target=check_seq, daemon=True).start()

    # ------------------------------------------------------------------ 進階 Root
    def extract_boot_from_rom(self):
        rom = self.rom_path.get().strip()
        part = self.root_partition.get()
        if not os.path.isfile(rom):
            messagebox.showwarning(T("缺少檔案"), T("請先在「ROM 刷機包」欄位選擇要提取的 ROM (.zip) 或 payload.bin！"))
            return
        out_dir = os.path.join(get_exe_dir(), "extracted_images")
        os.makedirs(out_dir, exist_ok=True)
        self.btn_extract_boot.configure(state="disabled")
        self.update_progress_ui(0, T("準備提取 {p}.img", p=part))

        def extract_task():
            try:
                # 非 A/B 機型（例如 K20 Pro）的 ROM 沒有 payload.bin，鏡像直接放在 zip 裡
                direct = None
                if zipfile.is_zipfile(rom):
                    with zipfile.ZipFile(rom) as zf:
                        names = zf.namelist()
                        if "payload.bin" not in names:
                            direct = find_rom_image_member(names, part)
                            if direct is None:
                                imgs = [n for n in names if n.lower().endswith(".img")]
                                self.tlog(T("❌ 這個 ROM 沒有 payload.bin，也沒有 {p}.img。zip 裡的 .img：{l}", p=part, l=", ".join(imgs[:12]) or T("（沒有）")))
                                return
                if direct:
                    self.tlog(T("\n📦 這個 ROM 沒有 payload.bin（非 A/B 機型），直接從 zip 取出 {n}...", n=direct))
                    final = os.path.join(get_exe_dir(), f"{part}_extracted.img")
                    with zipfile.ZipFile(rom) as zf, zf.open(direct) as src, open(final, "wb") as dst:
                        size = zf.getinfo(direct).file_size or 1
                        tr = ProgressTracker(size)
                        copied = 0
                        while True:
                            chunk = src.read(1 << 20)
                            if not chunk:
                                break
                            dst.write(chunk)
                            copied += len(chunk)
                            tr.update(copied)
                            self.tprogress(int(copied * 100 / size), T("正在取出 {p}.img", p=part), tr)
                        tr.finish()
                    self.ui(self.img_paths[part].set, final)
                    self.tprogress(100, T("✅ {p}.img 提取完成", p=part))
                    self.tlog(
                        T("🎉 成功提取 {p}.img！已自動填入欄位: {f}", p=part, f=final) + "\n"
                        + self._extract_next_hint()
                    )
                    return
                self.tlog(T("\n📦 正在從 {r} 提取 {p}.img...", r=os.path.basename(rom), p=part))
                extracted = os.path.join(out_dir, f"{part}.img")
                if not self._extract_payload_builtin(rom, part, extracted):
                    self._extract_payload_external(rom, part, out_dir)
                if os.path.isfile(extracted):
                    final = os.path.join(get_exe_dir(), f"{part}_extracted.img")
                    shutil.copy2(extracted, final)
                    self.ui(self.img_paths[part].set, final)
                    self.tprogress(100, T("✅ {p}.img 提取完成", p=part))
                    self.tlog(
                        T("🎉 成功提取 {p}.img！已自動填入欄位: {f}", p=part, f=final) + "\n"
                        + self._extract_next_hint()
                    )
                else:
                    self.tlog(T("❌ 提取結束但未找到 {p}.img。請確認 ROM 內含 payload.bin，且此機型確實有 {p} 分割區 (可切換「Root 目標分割區」)。", p=part))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 提取鏡像發生錯誤: {e}", e=e))
            finally:
                self.ui(lambda: self.btn_extract_boot.configure(state="normal"))

        threading.Thread(target=extract_task, daemon=True).start()

    def _extract_payload_builtin(self, rom, part, out):
        """用內建的 payload 解析提取（有真正的百分比和剩餘時間）；格式不支援時回傳 False，改用外部工具"""
        try:
            tr = ProgressTracker(1)

            def prog(done, total):
                if tr.total != total:
                    tr.total = max(total, 1)
                tr.update(done)
                self.tprogress(int(done * 100 / max(total, 1)), T("正在從 payload.bin 抽取 {p}.img", p=part), tr)

            payload_extract(rom, part, out, None, prog)
            tr.finish()
            return True
        except PayloadError as e:
            log_exc(logging.DEBUG)
            self.tlog(T("ℹ️ 內建提取不支援這個 ROM（{e}），改用 payload-dumper，這段只能顯示經過時間。", e=e))
        except Exception:
            log_exc()
            self.tlog(T("ℹ️ 內建提取失敗，改用 payload-dumper，這段只能顯示經過時間。"))
        try:
            if os.path.exists(out):
                os.remove(out)
        except OSError:
            log_exc(logging.DEBUG)
        return False

    def _extract_payload_external(self, rom, part, out_dir):
        """外部 payload-dumper 沒有進度輸出：每 3 秒更新經過時間，讓人知道還在跑"""
        pd_exe = self.ensure_payload_dumper()
        done = threading.Event()
        start = time.time()

        def beat():
            while not done.wait(3):
                sec = int(time.time() - start)
                self.tprogress(50, T("正在從 payload.bin 抽取 {p}.img（已經 {m} 分 {s} 秒）", p=part, m=sec // 60, s=sec % 60))

        self.tprogress(50, T("正在從 payload.bin 抽取 {p}.img", p=part))
        threading.Thread(target=beat, daemon=True).start()
        try:
            proc = self.run_capture([pd_exe, "-p", part, "-o", out_dir, rom])
        finally:
            done.set()
        out = self.proc_output(proc)
        if out:
            self.tlog(out)

    def _extract_next_hint(self):
        if getattr(self, "_easy_flow", False):
            return T("👉 接著會自動推到手機，並打開手機上的 Magisk / KernelSU / APatch。")
        return T("👉 下一步：點擊「6b. 推送鏡像至手機修補」，在手機 Magisk / KSU / APatch App 修補後會自動拉回（或再點「6c」）！")

    def push_boot_to_phone(self):
        part = self.root_partition.get()
        img = self.img_paths[part].get().strip()
        if not os.path.isfile(img):
            messagebox.showwarning(T("缺少檔案"), T("請先選擇 {p}.img，或點擊「6a. 從 ROM 提取鏡像」！", p=part))
            return
        if not self.require_mode(("adb",), T("推送鏡像至手機修補")):
            return
        if getattr(self, "_patch_wait", None) is not None:
            self._patch_wait.set()  # 上一次的「等待修補」還開著：先停掉，改等這一次
        remote = f"/sdcard/Download/{part}.img"
        self.record_restore_point(part, img)  # 記下原廠鏡像，刷壞時「🛟 救援」可以刷回
        self.log(T("\n📲 正在將 {n} 推送至手機的 {r} ...", n=os.path.basename(img), r=remote))

        def task():
            try:
                since = self._phone_time()
                rc, _ = self.run_stream(self.adb("push", img, remote))
                if rc != 0:
                    self.tlog(T("❌ 推送失敗（返回碼 {rc}），請確認手機已解鎖螢幕並允許 USB 偵錯。", rc=rc))
                    return
                self.tlog(T("✅ 已推送到手機的「Download/{p}.img」", p=part))
                app = self._open_patch_app(part)
                self._watch_patched(part, since, app)
            except FileNotFoundError:
                log_exc(logging.DEBUG)
                self.tlog(T("❌ 錯誤：找不到 adb 或 fastboot！請點擊「⬇️ ADB」按鈕下載。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 發生例外錯誤: {e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    # 手機上修補 boot 的 App（套件名稱, 顯示名稱）；Magisk 被隱藏成別的名字時找不到，請使用者自己開
    PATCH_APPS = (("com.topjohnwu.magisk", "Magisk"), ("me.weishu.kernelsu", "KernelSU"),
                  ("com.rifsxd.ksunext", "KernelSU Next"), ("me.bmax.apatch", "APatch"))
    PATCH_WAIT_SEC = 600

    def _phone_time(self):
        """手機目前的時間（秒）；拿來分辨「這次修補的新檔」和 Download 裡以前留下的舊修補檔。讀不到回傳 None"""
        try:
            out = (self.run_capture(self.adb("shell", "date +%s"), timeout=10).stdout or "").strip()
            return int(out.splitlines()[-1]) if out else None
        except Exception:
            log_exc(logging.DEBUG)
            return None

    def _open_patch_app(self, part):
        """推送後在手機上打開 Magisk／KernelSU／APatch；回傳 App 名稱（找不到回傳 None）"""
        try:
            out = self.run_capture(self.adb("shell", "pm list packages"), timeout=20).stdout or ""
        except Exception:
            log_exc()
            out = ""
        pkgs = {ln.strip().removeprefix("package:") for ln in out.splitlines()}
        for pkg, name in self.PATCH_APPS:
            if pkg in pkgs:
                try:
                    self.run_capture(self.adb("shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"),
                                     timeout=15)
                except Exception:
                    log_exc()
                self.tlog(T("📱 已在手機打開 {a}：請按「安裝 → 選擇並修補一個檔案」，選 Download 裡的 {p}.img。", a=name, p=part))
                return name
        self.tlog(T("💡 手機上沒找到 Magisk／KernelSU／APatch（或被隱藏成別的名字）：沒裝的話按上方「⬇️ Root」安裝，"
                    "再在手機上用它修補 Download 裡的 {p}.img。", p=part))
        return None

    def _open_wait_dialog(self, title, text, cancel_text=None):
        """背景執行緒用：開一個「等待中」小視窗（只有取消鈕，不擋主視窗）。
        回傳 (cancel 事件, close 函式)；按取消或關視窗都會設定 cancel 事件"""
        cancel = threading.Event()
        holder = {}
        ready = threading.Event()

        def build():
            try:
                win = ctk.CTkToplevel(self)
                win.title(title)
                win.transient(self)
                win.resizable(False, False)
                ctk.CTkLabel(win, text=text, justify="left", anchor="w", wraplength=460).pack(padx=18, pady=(16, 8), fill="x")
                bar = ctk.CTkProgressBar(win, mode="indeterminate", width=440)
                bar.pack(padx=18, pady=(0, 10))
                bar.start()
                ctk.CTkButton(win, text=cancel_text or T("取消"), width=110, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                              command=lambda: (cancel.set(), win.destroy())).pack(pady=(0, 14))
                win.protocol("WM_DELETE_WINDOW", lambda: (cancel.set(), win.destroy()))
                win.after(150, win.lift)
                holder["win"] = win
            except Exception:
                log_exc()
            finally:
                ready.set()

        def close():
            def do():
                w = holder.get("win")
                try:
                    if w is not None and w.winfo_exists():
                        w.destroy()
                except Exception:
                    log_exc(logging.DEBUG)
            self.ui(do)

        self.ui(build)
        ready.wait(5)
        return cancel, close

    def _watch_patched(self, part, since, app=None):
        """（背景執行緒）推送後等手機修補好：每 2 秒看 Download 有沒有新的 *patched*.img，
        檔案大小連續兩次一樣就當作寫完，自動拉回電腦，再接著「③ 刷入修補檔」（刷入前一樣會確認）"""
        cancel, close = self._open_wait_dialog(
            T("⏳ 等待手機修補…"),
            T("請在手機的 {a}：安裝 → 選擇並修補一個檔案 → 選 Download 裡的 {p}.img → 開始。\n\n"
              "修補好會自動拉回電腦，再問你要不要刷入（最多等 10 分鐘）。", a=app or "Magisk / KernelSU / APatch", p=part),
            T("不等了"))
        self._patch_wait = cancel
        self._patch_waiting = True
        self.ui(self._update_easy_steps)
        found, last = None, (None, -1)
        try:
            end = time.time() + self.PATCH_WAIT_SEC
            while time.time() < end and not cancel.is_set() and not self._closing:
                time.sleep(2)
                if self.dev_mode != "adb":
                    continue  # 手機暫時斷線（例如換 USB 用途）：繼續等
                try:
                    out = self.run_capture(self.adb(
                        "shell", "for f in $(ls -t /sdcard/Download/*patched*.img 2>/dev/null | head -1); "
                                 "do stat -c '%s %Y %n' \"$f\"; done"), timeout=15).stdout or ""
                except Exception:
                    log_exc(logging.DEBUG)
                    continue
                cur = parse_patched_stat(out, since)
                if cur is None:
                    continue
                if cur[0] == last[0] and cur[1] == last[1] and cur[1] > 0:
                    found = cur
                    break
                last = cur
        finally:
            self._patch_waiting = False
            close()
            self.ui(self._update_easy_steps)
        if found is None:
            if cancel.is_set():
                self.tlog(T("⏹ 不等修補了。修補好之後按「③ 刷入修補檔」（刷機頁的 6c）也會自動拉回並刷入。"))
            else:
                self.tlog(T("⌛ 10 分鐘內沒有等到修補好的檔案。修補好之後按「③ 刷入修補檔」（刷機頁的 6c）也會自動拉回並刷入。"))
            return
        remote, size = found
        local = os.path.join(get_exe_dir(), os.path.basename(remote))
        self.tlog(T("📥 偵測到修補好的 {f}，正在拉回電腦...", f=remote))
        pull = self.run_capture(self.adb("pull", remote, local))
        self.tlog(self.proc_output(pull))
        if not os.path.isfile(local) or os.path.getsize(local) != size:
            self.tlog(T("❌ 拉回的檔案大小不對，請按「③ 刷入修補檔」再試一次。"))
            return
        self.ui(self.patched_boot_path.set, local)
        self.tlog(T("✅ 已拉回：{f}", f=local))
        self.ui(lambda: self.pull_and_flash_patched_boot(local_file=local))

    # ---- 還原點：6b 推送原廠鏡像去修補時，記下原廠鏡像與來源 ROM，刷壞時能刷回去
    RESTORE_FILE = "restore_points.json"

    def _rp_path(self):
        return os.path.join(get_exe_dir(), self.RESTORE_FILE)

    def _rp_load(self):
        try:
            with open(self._rp_path(), encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            log_exc()
            return {}

    def record_restore_point(self, part, img):
        try:
            data = self._rp_load()
            data[part] = {"img": os.path.abspath(img), "rom": os.path.basename(self.rom_path.get().strip()),
                          "version": str(self.device_info.get("version") or ""), "time": int(time.time())}
            with open(self._rp_path(), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
        except Exception:
            log_exc()

    def find_original(self, part):
        """找原廠（沒修補）鏡像：先看 6b 記下的還原點，再找最近一次的分割區備份。回傳 (路徑, 說明) 或 (None, "")"""
        rp = self._rp_load().get(part) or {}
        if rp.get("img") and os.path.isfile(rp["img"]):
            return rp["img"], T("當時推送去修補的原廠鏡像（來源 ROM：{r}）", r=rp.get("rom") or "?")
        found = glob.glob(os.path.join(get_exe_dir(), "backups", "*", f"{part}*.img"))
        if found:
            newest = max(found, key=os.path.getmtime)
            return newest, T("最近一次的分割區備份")
        return None, ""

    def patch_warning(self, part, patched_path):
        """刷修補檔前的檢查：來源 ROM 跟目前 ROM 欄位是否一致、有沒有原廠鏡像可救援。回傳警告文字（沒問題回傳空字串）"""
        warns = []
        rp = self._rp_load().get(part) or {}
        cur_rom = os.path.basename(self.rom_path.get().strip())
        if not rp:
            warns.append(T("• 沒有這個修補檔的來源紀錄（不是用新手頁 ② 或刷機頁 6b 推送的），無法確認它跟手機目前的 ROM 版本相符。修補檔必須來自手機現在裝的同一版 ROM 的 boot。"))
        elif rp.get("rom") and cur_rom and rp["rom"] != cur_rom:
            warns.append(T("• 修補用的原廠鏡像來自 ROM「{a}」，但目前 ROM 欄位是「{b}」，版本可能不一致。", a=rp["rom"], b=cur_rom))
        elif rp.get("time") and os.path.isfile(patched_path) and os.path.getmtime(patched_path) < rp["time"]:
            warns.append(T("• 這個修補檔比最近一次推送（② 或 6b）還舊，可能是之前別個版本修補的。"))
        orig, _src = self.find_original(part)
        if not orig:
            warns.append(T("• 沒有找到原廠 {p} 備份或還原點，刷壞時要自己找原廠鏡像（可先用新手頁 ② 或刷機頁 6a 提取）。", p=part))
        return "\n".join(warns)

    def rescue_boot(self):
        """刷回原廠（沒修補）鏡像，救一直重開"""
        part = self.root_partition.get()
        img, src = self.find_original(part)
        if not img:
            messagebox.showwarning(T("救援"), T("找不到原廠 {p} 鏡像。請先在新手頁選手機目前那版 ROM 按「②」（或刷機頁的「6a. 從 ROM 提取鏡像」）取出原廠鏡像，再按一次救援。", p=part))
            return
        if not self.bootloader_ok(T("刷入鏡像")):
            return
        if not messagebox.askyesno(T("救援：刷回原廠"), T("要把原廠 {p} 刷回去嗎？\n\n檔案：{f}\n來源：{s}\n\n刷完手機會失去 Root，但應該能正常開機。", p=part, f=img, s=src) + self.device_desc()):
            return
        self.hist_start(T("救援刷回原廠"), [img])

        def task():
            try:
                with self.busy():
                    if self.dev_mode != "fastboot":
                        self.tlog(T("🔄 手機尚未進入 Fastboot，正在發送 adb reboot bootloader..."))
                        self.run_capture(self.adb("reboot", "bootloader"), timeout=15)
                        if not self.wait_for_mode(("fastboot",), 40, T("⏳ 等待手機進入 Fastboot 模式 (最多 40 秒)...")):
                            self.tlog(T("❌ 等待逾時，未偵測到 Fastboot 裝置。請手動進入 Fastboot（電源鍵 + 音量減）後再按一次。"))
                            return
                    self.tlog(T("\n=== 🛟 救援：刷回原廠 {p} ===", p=part))
                    if self.flash_list([(part, img)], T("救援刷回原廠")):
                        self.tprogress(100, T("✅ 已刷回原廠"))
                        self.tlog(T("🎉 已刷回原廠 {p}，正在重啟進入系統...", p=part))
                        self.run_capture(self.fastboot("reboot"), timeout=15)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 救援失敗: {e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def show_bootloop_help(self):
        messagebox.showinfo(T("一直重開怎麼辦"), T(
            "1. 手機關機後，長按「電源 + 音量減」進入 Fastboot（有的機型是兔子或 FASTBOOT 字樣），接上電腦。\n"
            "2. 按新手頁的「🛟 一直重開？救援」（刷機頁的「🛟 7. 救援」是同一個功能），或在該分割區那一列選沒修補過的鏡像，按「⚡ 刷入」。\n"
            "3. 重啟進系統，確認能開機（這時沒有 Root）。\n"
            "4. 重做 Root：用「跟手機現在同一版 ROM」的 boot，照新手頁 ①②③ 重做一次（刷機頁的 6a → 6b → 手機 App 修補 → 6c 也一樣）。\n"
            "5. 還是重開：試「🔓 刷入 vbmeta（關閉驗證）」，並確認「Root 目標分割區」選對（Android 13 後出廠多為 init_boot）。\n\n"
            "鏡像不要混用：修補檔一定要來自目前手機上的 ROM 版本。"))

    def flash_vbmeta_disabled(self):
        path = filedialog.askopenfilename(title=T("選擇 vbmeta.img（從 ROM 提取的原廠檔）"), initialdir=self.last_dir("files"),
                                          filetypes=[("Image", "*.img")])
        if not path:
            return
        if not self.bootloader_ok(T("刷入 vbmeta")):
            return
        if not messagebox.askyesno(T("關閉 vbmeta 驗證"), T(
                "即將用 --disable-verity --disable-verification 刷入 vbmeta：\n\n{f}\n\n"
                "這會關閉開機驗證，讓修改過的 boot 能開機，但系統完整性檢查（例如部分銀行、支付 App）可能受影響。\n"
                "刷完建議重新設定，確定嗎？", f=os.path.basename(path)) + self.device_desc()):
            return

        self.log(T("\n=== 刷入 vbmeta（關閉驗證）==="))
        self.run_command_async(self.fastboot("--disable-verity", "--disable-verification", "flash", "vbmeta", path),
                               T("✅ vbmeta 已刷入（驗證已關閉）。"))

    def pull_and_flash_patched_boot(self, local_file=None):
        """③／6c：從手機 Download 拉回最新的修補檔並刷入。local_file＝已經拉回的修補檔（自動等待修補時用），就不再去手機找"""
        part = self.root_partition.get()
        patched_local = local_file or self.patched_boot_path.get().strip()

        def task():
            nonlocal patched_local
            self.ui(lambda: self.btn_flash_patched.configure(state="disabled"))
            try:
                with self.busy():
                    self.tlog(T("\n=== 準備拉回並刷入修補檔 → {p} ===", p=part))
                    remote_files = []
                    if not local_file and self.dev_mode == "adb":
                        try:
                            ls_proc = self.run_capture(
                                self.adb("shell", "ls -t /sdcard/Download/*patched*.img 2>/dev/null"), timeout=15
                            )
                            remote_files = [
                                ln.strip() for ln in (ls_proc.stdout or "").splitlines()
                                if ln.strip().endswith(".img") and "No such file" not in ln
                            ]
                        except Exception:
                            log_exc()
                    if remote_files:
                        latest = remote_files[0]
                        local_dest = os.path.join(get_exe_dir(), os.path.basename(latest))
                        self.tlog(T("📥 在手機 Download 找到修補檔: {f}，正在拉回電腦...", f=latest))
                        pull = self.run_capture(self.adb("pull", latest, local_dest))
                        self.tlog(self.proc_output(pull))
                        if os.path.isfile(local_dest):
                            patched_local = local_dest
                            self.ui(self.patched_boot_path.set, patched_local)
                            self.tlog(T("✅ 已成功拉回至電腦: {f}", f=patched_local))
                    if not patched_local or not os.path.isfile(patched_local):
                        self.tlog(T("❌ 找不到修補後的 .img 檔案！請確認手機已開啟 USB 偵錯且完成修補，或在「修補後鏡像」欄位手動選擇檔案。"))
                        return
                    warn = self.patch_warning(part, patched_local)
                    try:
                        size_mb = os.path.getsize(patched_local) / 1048576
                    except OSError:
                        log_exc(logging.DEBUG)
                        size_mb = 0
                    summary = T("即將刷入：\n分割區：{p}\n檔案：{f}（{m:.1f} MB）", p=part, f=os.path.basename(patched_local), m=size_mb) + self.device_desc()
                    body = summary + ("\n\n" + T("⚠ 有幾點要注意：\n{w}", w=warn) if warn else "") + self.imei_backup_note() + "\n\n" + T("確定要刷入嗎？刷壞可用「🛟 救援」刷回原廠。")
                    if not self.ask_main(messagebox.askyesno, T("刷入修補檔前確認"), body):
                        self.tlog(T("⏹ 已取消刷入修補檔"))
                        return
                    if self.dev_mode != "fastboot":
                        self.tlog(T("🔄 手機尚未進入 Fastboot，正在發送 adb reboot bootloader..."))
                        self.run_capture(self.adb("reboot", "bootloader"), timeout=15)
                        if not self.wait_for_mode(("fastboot",), 40, T("⏳ 等待手機進入 Fastboot 模式 (最多 40 秒)...")):
                            self.tlog(T("❌ 等待逾時，未偵測到 Fastboot 裝置。請手動進入 Fastboot 後，再按一次「③ 刷入修補檔」（刷機頁的 6c）。"))
                            return
                    if self.flash_list([(part, patched_local)], T("刷入修補檔 → {p}", p=part)):
                        self.tprogress(100, T("✅ 修補檔刷入成功"))
                        self.tlog(T("🎉 修補檔刷入完成！正在執行 fastboot reboot 重啟進入系統..."))
                        self.remember_root_build()
                        self.run_capture(self.fastboot("reboot"), timeout=15)
            except FileNotFoundError:
                log_exc(logging.DEBUG)
                self.tlog(T("❌ 找不到 adb / fastboot！請點擊「⬇️ ADB」按鈕下載。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 發生例外錯誤: {e}", e=e))
            finally:
                self.ui(lambda: self.btn_flash_patched.configure(state="normal"))

        threading.Thread(target=task, daemon=True).start()

    # ------------------------------------------------------------------ 分割區備份 / 還原
    def backup_partitions(self):
        parts = [p for p in BACKUP_PARTS if self.backup_vars[p].get()]
        if not parts:
            messagebox.showwarning(T("備份分割區"), T("請至少勾選一個分割區。"))
            return
        if self.dev_mode == "fastboot":
            messagebox.showinfo(
                T("備份分割區"),
                T("Fastboot 模式無法讀取分割區內容。\n\n請改用以下任一方式：\n• 開機進系統（手機需已 Root）\n• 進入 Recovery（多數第三方 Recovery 有 root 權限）\n\n沒有 Root 的話，也可以用「6a. 從 ROM 提取鏡像」取得原廠鏡像。"),
            )
            return
        if not self.require_mode(("adb", "recovery"), T("備份分割區")):
            return
        self.btn_backup.configure(state="disabled")

        def task():
            try:
                with self.busy():
                    self._do_backup(parts)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 備份發生錯誤：{e}", e=e))
            finally:
                self.ui(lambda: self.btn_backup.configure(state="normal"))

        threading.Thread(target=task, daemon=True).start()

    def fetch_boot_fastboot(self, part):
        """Fastboot 模式：用 `fastboot fetch`（Android 11+ 的 fastbootd 才可能支援）不需 Root 讀出分割區"""
        def task():
            try:
                with self.busy():
                    slot = ""
                    r = self.run_capture(self.fastboot("getvar", "current-slot"), timeout=20)
                    m = re.search(r"current-slot:\s*([ab])", (r.stdout or "") + (r.stderr or ""))
                    if m:
                        slot = "_" + m.group(1)
                    folder = os.path.join(get_exe_dir(), "backups", f"fetch_{timestamp()}")
                    os.makedirs(folder, exist_ok=True)
                    out = os.path.join(folder, f"{part}.img")
                    self.tlog(T("📥 嘗試用 fastboot fetch 讀出 {p}{s}（不需 Root，只有部分機型支援）", p=part, s=slot))
                    r = self.run_capture(self.fastboot("fetch", part + slot, out), timeout=300)
                    if os.path.isfile(out) and os.path.getsize(out) > 0:
                        self.ui(lambda: self.img_paths[part].set(out))
                        self.tlog(T("✅ 已提取：{f}（{s:.1f} MB）", f=out, s=os.path.getsize(out) / 1048576))
                        open_path(folder)
                    else:
                        try:
                            os.rmdir(folder)
                        except Exception:
                            log_exc()
                        err = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-1:] or [""]
                        self.tlog(T("❌ 這支手機的 Fastboot 不支援讀出分割區：{e}", e=err[0]))
                        self.ui(lambda: messagebox.showinfo(T("從手機提取 boot"), T("這支手機的 Fastboot 不支援 fetch（多數機型只能寫入）。\n\n請改用：\n• 開機進系統（手機需已 Root）或進 Recovery 再提取\n• 沒有 Root：用「② 取出 boot 並推到手機」從 ROM 取得 boot")))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 提取發生錯誤：{e}", e=e))
        threading.Thread(target=task, daemon=True).start()

    def extract_current_boot(self):
        """從手機提取目前的 boot（或 init_boot）.img；需要 Root（系統或 Recovery）"""
        part = self.root_partition.get()
        if self.dev_mode == "fastboot":
            self.fetch_boot_fastboot(part)
            return
        if not self.require_mode(("adb", "recovery"), T("從手機提取 boot")):
            return

        def task():
            try:
                with self.busy():
                    self._last_backup_folder = None
                    self._do_backup([part], open_folder=False)
                    folder = self._last_backup_folder
                    img = os.path.join(folder, f"{part}.img") if folder else ""
                    if not os.path.isfile(img):
                        return
                    self.ui(lambda: self.img_paths[part].set(img))
                    self.tlog(T("📥 已提取目前的 {p}：{f}", p=part, f=img))
                    self.ui(lambda: messagebox.showinfo(
                        T("提取完成"),
                        T("已從手機提取目前的 {p}.img：\n{f}\n\n注意：這是手機「現在」的 {p}。如果手機已經 Root，這份就是修補過的，不能當原廠救援檔；原廠檔請從 ROM 取出。", p=part, f=img)))
                    open_path(folder)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 提取發生錯誤：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def pre_flash_backup(self, parts):
        """刷入前自動備份即將被覆蓋的分割區（手機在系統且有 Root，或在 Recovery 時才做得到）"""
        parts = [p for p in parts if p in BACKUP_PARTS]
        if not parts or not self.settings.get("auto_backup", True):
            return
        self.tlog(T("🛟 刷入前先自動備份原本的：{p}", p=", ".join(parts)))
        try:
            if self._root_prefix() is None:
                self.tlog(T("⏭️ 沒有 Root 權限，略過自動備份（要備份可先在 Magisk / KSU 允許 Shell 的 Root 請求）"))
                return
            self._do_backup(parts, open_folder=False)
        except Exception as e:
            log_exc()
            self.tlog(T("⚠️ 自動備份失敗，繼續刷入：{e}", e=e))

    def _root_prefix(self):
        """回傳在手機上以 root 執行指令的方式：'' (已是 root)、'su' 或 None (沒有 root)"""
        r = self.run_capture(self.adb("shell", "id -u"), timeout=15)
        if (r.stdout or "").strip() == "0":
            return ""
        r = self.run_capture(self.adb("shell", "su -c 'id -u'"), timeout=30)
        if (r.stdout or "").strip().endswith("0"):
            return "su"
        return None

    def _as_root(self, prefix, cmd):
        return cmd if not prefix else f"su -c '{cmd}'"

    def _do_backup(self, parts, open_folder=True, tag=""):
        self.tlog(T("\n=== 開始備份分割區：{p} ===", p=", ".join(parts)))
        prefix = self._root_prefix()
        if prefix is None:
            self.tlog(T("❌ 沒有 Root 權限，無法讀取分割區。請在手機的 Magisk / KSU 允許「Shell」的超級使用者請求，或改在 Recovery 中備份。"))
            return
        self.tlog(T("🔑 Root 權限：{m}", m=T("Recovery / adb root") if prefix == "" else "su"))
        suffix = (self.run_capture(self.adb("shell", "getprop ro.boot.slot_suffix"), timeout=15).stdout or "").strip()
        codename = self.device_info.get("codename") or "device"
        folder = os.path.join(get_exe_dir(), "backups", f"{tag}{codename}_{suffix.lstrip('_') or 'noslot'}_{timestamp()}")
        os.makedirs(folder, exist_ok=True)
        self._last_backup_folder = folder

        # 先估算勾選分割區的總大小，電腦空間不夠就先警告，免得備份到一半失敗
        need = 0
        for part in parts:
            for cand in (f"/dev/block/by-name/{part}{suffix}", f"/dev/block/by-name/{part}",
                         f"/dev/block/bootdevice/by-name/{part}{suffix}", f"/dev/block/bootdevice/by-name/{part}"):
                r = self.run_capture(self.adb("shell", self._as_root(prefix, f"[ -e {cand} ] && blockdev --getsize64 {cand}")), timeout=20)
                lines = (r.stdout or "").strip().splitlines()
                if lines and lines[-1].strip().isdigit():
                    need += int(lines[-1].strip())
                    break
        try:
            free = shutil.disk_usage(folder).free
        except Exception:
            log_exc()
            free = None
        if need and free is not None:
            self.tlog(T("💽 預計需要 {n:.1f} MB，電腦剩餘 {f:.1f} GB", n=need / 1024**2, f=free / 1024**3))
            if free < need + 200 * 1024**2:
                go = self.ask_main(
                    messagebox.askyesno, T("電腦空間不足"),
                    T("備份約需 {n:.1f} MB，但這台電腦的磁碟只剩 {f:.1f} MB。\n空間不夠會備份到一半失敗。\n\n仍要繼續嗎？",
                      n=need / 1024**2, f=free / 1024**2), icon="warning",
                )
                if not go:
                    self.tlog(T("⏹ 已取消備份（電腦空間不足）"))
                    try:
                        os.rmdir(folder)
                    except Exception:
                        log_exc()
                    return

        done = []
        for i, part in enumerate(parts):
            self.tprogress(int(i * 100 / len(parts)), T("備份 {p}", p=part))
            dev = None
            for cand in (f"/dev/block/by-name/{part}{suffix}", f"/dev/block/by-name/{part}",
                         f"/dev/block/bootdevice/by-name/{part}{suffix}", f"/dev/block/bootdevice/by-name/{part}"):
                chk = self.run_capture(self.adb("shell", self._as_root(prefix, f"[ -e {cand} ] && echo YES")), timeout=20)
                if "YES" in (chk.stdout or ""):
                    dev = cand
                    break
            if not dev:
                self.tlog(T("⏭️ 此裝置沒有 {p} 分割區，略過", p=part))
                continue
            size_r = self.run_capture(self.adb("shell", self._as_root(prefix, f"blockdev --getsize64 {dev}")), timeout=20)
            try:
                expected = int((size_r.stdout or "").strip().splitlines()[-1])
            except Exception:
                log_exc()
                expected = 0
            out_file = os.path.join(folder, f"{part}.img")
            self.tlog(T("💾 {p}  ←  {d}", p=part, d=dev))
            with open(out_file, "wb") as f:
                proc = subprocess.Popen(
                    self.adb("exec-out", self._as_root(prefix, f"dd if={dev} bs=1048576 2>/dev/null")),
                    stdout=f, stderr=subprocess.DEVNULL, creationflags=no_window_flag(),
                )
                proc.wait()
            size = os.path.getsize(out_file)
            if size == 0 or (expected and size != expected):
                self.tlog(T("❌ {p} 備份失敗（讀到 {s} bytes，預期 {e} bytes）", p=part, s=size, e=expected or "?"))
                try:
                    os.remove(out_file)
                except Exception:
                    log_exc()
                continue
            h = hashlib.sha256()
            with open(out_file, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            done.append((part, size, h.hexdigest()))
            self.tlog(T("✅ {p}.img（{s:.1f} MB）", p=part, s=size / 1024**2))

        if not done:
            self.tlog(T("❌ 沒有成功備份任何分割區"))
            try:
                os.rmdir(folder)
            except Exception:
                log_exc()
            return
        info = self.device_info
        lines = [
            f"FlasherTool v{APP_VERSION} backup  {datetime.now():%Y-%m-%d %H:%M:%S}",
            f"model={info.get('model')}  codename={info.get('codename')}  android={info.get('android')}",
            f"build={info.get('build')}  slot={suffix or '-'}",
            "",
        ] + [f"{p}.img  {s} bytes  sha256={h}" for p, s, h in done]
        with open(os.path.join(folder, "backup_info.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        self.tprogress(100, T("✅ 備份完成"))
        self.tlog(T("🎉 備份完成，共 {n} 個分割區，已存到：{f}", n=len(done), f=folder))
        if open_folder:
            open_path(folder)

    def restore_backup(self, folder=None):
        init = os.path.join(get_exe_dir(), "backups")
        folder = folder or filedialog.askdirectory(
            initialdir=init if os.path.isdir(init) else get_exe_dir(), title=T("選擇要還原的備份資料夾")
        )
        if not folder:
            return
        items = []
        for part in BACKUP_PARTS:
            p = os.path.join(folder, f"{part}.img")
            if os.path.isfile(p):
                items.append((part, p))
        if not items:
            messagebox.showwarning(T("從備份還原"), T("這個資料夾裡沒有可還原的分割區鏡像 (*.img)。"))
            return
        if not self.require_mode(("fastboot",), T("從備份還原"), then=lambda: self.restore_backup(folder)):
            return
        summary = "\n".join(f"  • {p}" for p, _ in items)
        if not messagebox.askyesno(
            T("從備份還原"),
            T("即將把備份刷回目前的開機槽位：\n\n{s}\n\n確定要繼續嗎？", s=summary) + self.device_desc(),
            icon="warning",
        ):
            return
        self.btn_restore.configure(state="disabled")
        self.hist_start(T("從備份還原"), [os.path.basename(folder)])

        def task():
            try:
                with self.busy():
                    self.tlog(T("\n=== 從備份還原：{f} ===", f=folder))
                    if self.flash_list(items, T("還原備份")):
                        self.tprogress(100, T("✅ 還原完成"))
                        self.tlog(T("🎉 還原完成！可以按「重新啟動到… → 系統」開機。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 還原發生錯誤：{e}", e=e))
            finally:
                self.ui(lambda: self.btn_restore.configure(state="normal"))

        threading.Thread(target=task, daemon=True).start()

    # ------------------------------------------------------------------ 一鍵完整流程
    def one_click_flow(self):
        rom = self.rom_path.get().strip()
        if not os.path.isfile(rom) or not rom.lower().endswith(".zip"):
            messagebox.showwarning(T("一鍵完整流程"), T("請先選擇 ROM 刷機包 (.zip)！"))
            return
        try:
            images = self.selected_images()
        except ValueError as e:
            messagebox.showwarning(T("檔案不存在"), str(e))
            return
        addon = self.addon_path.get().strip()
        if addon and not os.path.isfile(addon):
            messagebox.showwarning(T("檔案不存在"), T("Magisk / KSU 檔案不存在：\n{f}", f=addon))
            return
        if not self.confirm_rom_matches(rom):
            return
        if images and not self.bootloader_ok(T("一鍵完整流程")):
            return
        if not self.battery_ok(T("一鍵完整流程")):
            return

        key = self._oneclick_key(images, rom, addon)
        skip = set()
        rec = self.settings.get("oneclick_resume") or {}
        names = {"images": T("刷入前置鏡像"), "rom": T("Sideload ROM"), "addon": T("刷入 Magisk / KSU")}
        wanted = [k for k, on in (("images", bool(images)), ("rom", True), ("addon", bool(addon))) if on]
        done = [d for d in rec.get("done", []) if d in wanted]
        fresh = time.time() - rec.get("time", 0) < self.ONECLICK_RESUME_HOURS * 3600
        if {k: rec.get(k) for k in key} == key and done and len(done) < len(wanted) and fresh:
            todo = next(k for k in wanted if k not in done)
            ans = messagebox.askyesnocancel(
                T("一鍵完整流程"),
                T("上次用同樣的檔案跑一鍵流程，已經做完：{d}\n\n要從「{n}」繼續嗎？\n\n是＝從這一步繼續（不重刷做過的）\n否＝從頭開始\n取消＝不執行",
                  d="、".join(names[d] for d in done), n=names[todo]))
            if ans is None:
                return
            if ans:
                skip = set(done)
        if not skip:
            self._oneclick_mark(key, None)

        steps = []
        if images and "images" not in skip:
            steps.append(T("進入 Fastboot，刷入：{p}", p=", ".join(p for p, _ in images)))
        if "rom" not in skip:
            steps.append(T("重啟進 Recovery"))
            steps.append(T("Sideload ROM：{n}", n=os.path.basename(rom)))
        if addon:
            steps.append(T("重啟 Recovery，Sideload：{n}", n=os.path.basename(addon)))
        steps.append(T("重新開機進入系統"))
        text = "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))
        if not messagebox.askyesno(
            T("一鍵完整流程"),
            T("將依序執行：\n\n{s}\n\n需要你在手機上操作時（例如 Format Data、選擇 Apply from ADB）會跳出提示。\n確定開始嗎？", s=text)
            + self.device_desc(),
        ):
            return
        self.btn_oneclick.configure(state="disabled")
        self.hist_start(T("一鍵完整流程"), [f for _p, f in images] + [rom] + ([addon] if addon else []))

        def task():
            try:
                with self.busy():
                    ok = self._run_one_click(images, rom, addon, len(steps), skip,
                                             lambda d: self.ui(self._oneclick_mark, key, d))
                if ok:
                    self.ui(self._oneclick_mark, key, None)
                    self.tlog(T("🎉 一鍵流程全部完成！首次開機約需 5~10 分鐘，請耐心等候。"))
            except FileNotFoundError:
                log_exc(logging.DEBUG)
                self.tlog(T("❌ 找不到 adb / fastboot！請點擊「⬇️ ADB」按鈕下載。"))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 一鍵流程發生錯誤：{e}", e=e))
            finally:
                self.ui(lambda: self.btn_oneclick.configure(state="normal"))

        threading.Thread(target=task, daemon=True).start()

    def _wait_sideload(self, step_label):
        """等手機進 Sideload：開一個不擋畫面的提示視窗，偵測到就自動關掉並開始傳送（不用再按確定）；
        3 分鐘還沒偵測到就問要不要再等，不直接中止"""
        while True:
            cancel, close = self._open_wait_dialog(
                step_label,
                T("請在手機的 Recovery 中：\n\n1. 如 ROM 說明需要，先執行 Format Data / Factory reset\n"
                  "2. 選擇「Apply update → Apply from ADB」\n\n偵測到 Sideload 模式會自動開始傳送，不用再按任何按鈕。"),
                T("停止流程"))
            try:
                got = self.wait_for_mode(("sideload",), 180, T("⏳ 等待手機進入 Sideload 模式 (最多 3 分鐘)..."), cancel=cancel)
            finally:
                close()
            if got:
                return True
            if cancel.is_set():
                self.tlog(T("⏹ 已停止一鍵流程，下次按「一鍵完整刷機流程」可以從這一步繼續。"))
                return False
            if not self.ask_main(
                messagebox.askyesno, step_label,
                T("3 分鐘內沒有偵測到 Sideload 模式。\n\n請確認手機畫面停在「Apply from ADB」。要再等 3 分鐘嗎？\n"
                  "（選「否」會停在這一步，下次按一鍵流程可以從這一步繼續）")):
                self.tlog(T("❌ 沒有偵測到 Sideload 模式，流程停在這一步，下次可以從這一步繼續。"))
                return False

    ONECLICK_RESUME_HOURS = 48

    def _oneclick_key(self, images, rom, addon):
        return {"rom": os.path.abspath(rom), "addon": os.path.abspath(addon) if addon else "",
                "images": [[p, os.path.abspath(f)] for p, f in images]}

    def _oneclick_mark(self, key, done):
        """記下一鍵流程做完的步驟（images／rom／addon）；done=None 表示整個完成，清掉紀錄"""
        if done is None:
            self.settings.pop("oneclick_resume", None)
        else:
            rec = self.settings.get("oneclick_resume") or {}
            if {k: rec.get(k) for k in key} != key:
                rec = dict(key, done=[])
            if done not in rec["done"]:
                rec["done"].append(done)
            rec["time"] = int(time.time())
            rec["serial"] = self.dev_serial or rec.get("serial") or ""
            self.settings["oneclick_resume"] = rec
        try:
            self.save_settings()
        except Exception:
            log_exc()

    def _run_one_click(self, images, rom, addon, total, skip=(), mark=lambda _d: None):
        """skip：上次已經做完、這次跳過的步驟（images／rom／addon）；mark(步驟)：每做完一步就記下來，中斷後可以接著做"""
        n = [0]

        def step(name):
            n[0] += 1
            label = T("一鍵流程 ({i}/{t})", i=n[0], t=total)
            self.tlog(f"\n=== {label} · {name} ===")
            self.tprogress(0, label)
            return label

        self._driver_hinted = False
        self.tlog(T("\n🚀 === 開始一鍵完整刷機流程 ==="))
        mode, _ = self.detect_device()
        self.dev_mode = mode or self.dev_mode

        if skip:
            self.tlog(T("⏭ 接續上次：跳過已完成的步驟"))
        if images and "images" not in skip:
            label = step(T("刷入前置鏡像"))
            if mode in ("adb", "recovery"):
                self.pre_flash_backup([p for p, _f in images])
                self.run_capture(self.adb("reboot", "bootloader"), timeout=20)
            elif mode != "fastboot":
                if not self.ask_main(messagebox.askokcancel, label, T("請將手機開機到 Fastboot 模式（多數機型為 電源鍵 + 音量減），並用 USB 連接電腦，然後按「確定」。")):
                    self.tlog(T("⏹ 已取消一鍵流程"))
                    return False
            if not self.wait_for_mode(("fastboot",), 90, T("⏳ 等待 Fastboot 裝置...")):
                self.tlog(T("❌ 等待逾時，未偵測到 Fastboot 裝置，流程中止。"))
                return False
            if not self.flash_list(images, label):
                return False
            mark("images")
            mode = "fastboot"

        if "rom" not in skip:
            label = step(T("重啟進 Recovery"))
            if mode == "fastboot":
                self.run_capture(self.fastboot("reboot", "recovery"), timeout=20)
            elif mode in ("adb", "recovery"):
                self.run_capture(self.adb("reboot", "recovery"), timeout=20)
            elif mode != "sideload":
                if not self.ask_main(messagebox.askokcancel, label, T("請將手機開機到 Recovery 模式並連接電腦，然後按「確定」。")):
                    self.tlog(T("⏹ 已取消一鍵流程"))
                    return False

            label = step(T("Sideload ROM"))
            if not self._wait_sideload(label):
                return False
            rc, total_xfer = self.run_stream(self.adb("sideload", rom), track_sideload=True)
            if rc != 0 and not total_xfer:
                self.tlog(T("❌ ROM Sideload 失敗 (返回碼 {rc})，流程中止。", rc=rc))
                return False
            mark("rom")
            self.tlog(T("✅ ROM 刷入完成"))

        if addon:
            label = step(T("刷入 Magisk / KSU"))
            self.tlog(T("🔄 重啟 Recovery 以切換到新系統槽位..."))
            if self.wait_for_mode(("recovery", "adb"), 30):
                self.run_capture(self.adb("reboot", "recovery"), timeout=20)
            else:
                if not self.ask_main(
                    messagebox.askokcancel, label,
                    T("請在 Recovery 選單選擇「Advanced → Reboot to recovery」重新進入 Recovery，然後按「確定」。"),
                ):
                    self.tlog(T("⏹ 已取消一鍵流程"))
                    return False
            time.sleep(5)
            if not self._wait_sideload(label):
                return False
            target, temp = self.prepare_addon(addon)
            try:
                rc, total_xfer = self.run_stream(self.adb("sideload", target), track_sideload=True)
            finally:
                if temp and os.path.exists(temp):
                    try:
                        os.remove(temp)
                    except Exception:
                        log_exc()
            if rc != 0 and not total_xfer:
                self.tlog(T("⚠️ Magisk / KSU 刷入可能失敗 (返回碼 {rc})，請查看手機畫面。", rc=rc))
            else:
                mark("addon")
                self.tlog(T("✅ Magisk / KSU 刷入完成"))

        label = step(T("重新開機"))
        if self.wait_for_mode(("recovery", "adb", "sideload"), 30):
            self.run_capture(self.adb("reboot"), timeout=20)
            self.tprogress(100, label)
        else:
            self.ask_main(messagebox.showinfo, label, T("請在 Recovery 選單選擇「Reboot system now」開機。"))
        return True

    # ------------------------------------------------------------------ App 管理
    def choose_and_install_apks(self):
        """開啟 APK 安裝清單（可批次加入，再一次安裝）"""
        self.install_apks([])

    def install_apks(self, paths):
        win = getattr(self, "_apk_win", None)
        try:
            alive = win is not None and win.winfo_exists()
        except Exception:
            log_exc()
            alive = False
        if not alive:
            win = self._apk_win = ApkQueueWindow(self)
        win.add_files(paths)
        win.lift()
        win.focus_force()

    # ---- App 圖示（手機端小程式 flasher.AppIcons 產生，快取在 app_icons_cache.json）
    def icon_px(self):
        try:
            scale = ctk.ScalingTracker.get_widget_scaling(self)
        except Exception:
            log_exc()
            scale = 1.0
        return max(16, int(24 * scale))

    def _icon_cache_path(self):
        return os.path.join(get_exe_dir(), "app_icons_cache.json")

    def _icon_cache(self):
        if not hasattr(self, "_icons_b64"):
            try:
                with open(self._icon_cache_path(), encoding="utf-8") as f:
                    data = json.load(f)
                self._icons_b64 = data if isinstance(data, dict) and data.get("px") == self.icon_px() else {"px": self.icon_px()}
            except Exception:
                log_exc()
                self._icons_b64 = {"px": self.icon_px()}
            self._icon_imgs = {}
        return self._icons_b64

    def _icon_image(self, pkg):
        cache = self._icon_cache()
        img = self._icon_imgs.get(pkg)
        if img is None and isinstance(cache.get(pkg), list):
            try:
                img = tk.PhotoImage(master=self, data=cache[pkg][1])
                self._icon_imgs[pkg] = img
            except Exception:
                log_exc()
                cache.pop(pkg, None)
        return img

    def load_app_icons(self, apps):
        """背景讀取缺少或已更新的 App 圖示，讀完逐列補上"""
        cache = self._icon_cache()
        need = [p for p, a in apps.items() if not (isinstance(cache.get(p), list) and cache[p][0] == a.get("code", 0))]
        if not need or not find_helper_jar():
            return
        try:
            args = [str(self.icon_px())] + (need if len(need) <= 150 else [])
            r = self.run_capture(self.adb("shell", f"CLASSPATH={HELPER_REMOTE} app_process / flasher.AppIcons " + " ".join(args)),
                                 timeout=240)
            got = parse_app_icons(r.stdout or "")
        except Exception:
            log_exc()
            return
        if not got:
            return
        for p, (code, b64) in got.items():
            cache[p] = [code, b64]
            self._icon_imgs.pop(p, None)
        try:
            with open(self._icon_cache_path(), "w", encoding="utf-8") as f:
                json.dump(cache, f)
        except Exception:
            log_exc()

        def apply():
            for p in got:
                if self.app_tree.exists(p):
                    img = self._icon_image(p)
                    if img:
                        self.app_tree.item(p, image=img)
        self.ui(apply)

    # ---- App 名稱快取（沒有手機端小程式時，至少顯示以前查過的名稱）
    def _label_cache_path(self):
        return os.path.join(get_exe_dir(), "app_names_cache.json")

    def _load_label_cache(self):
        try:
            with open(self._label_cache_path(), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            log_exc()
            return {}

    def _save_label_cache(self):
        try:
            with open(self._label_cache_path(), "w", encoding="utf-8") as f:
                json.dump(self._label_cache, f, ensure_ascii=False, indent=0, sort_keys=True)
        except Exception:
            log_exc()

    def refresh_packages(self):
        if self.dev_mode != "adb":
            self.app_count.configure(text=T("需要開機進系統並開啟 USB 偵錯"))
            return
        self.app_count.configure(text=T("載入中..."))

        def task():
            try:
                apps = self._load_apps_helper()
                if apps is None:
                    apps = self._load_apps_fallback()
                else:
                    self._label_cache.update({p: a["label"] for p, a in apps.items() if a["label"] != p})
                    self._save_label_cache()
                self.load_categories_from_phone()
                self.ui(self._set_apps, apps)
                self.load_app_icons(apps)
            except Exception as e:
                log_exc()
                msg = T("❌ 讀取 App 清單失敗：{e}", e=e)  # except 結束後 e 會被刪掉，不能直接放進延後執行的 lambda
                self.tlog(msg)
                self.ui(lambda: self.app_count.configure(text=msg))

        threading.Thread(target=task, daemon=True).start()

    def _load_apps_helper(self):
        """推送小程式到手機並執行，一次取得所有 App 的名稱、版本、大小、安裝日期"""
        jar = find_helper_jar()
        if not jar:
            self.tlog(T("⚠️ 找不到 {f}，App 名稱改用套件名稱顯示", f=HELPER_JAR))
            return None
        r = self.run_capture(self.adb("push", jar, HELPER_REMOTE), timeout=60)
        if r.returncode != 0:
            self.tlog(T("⚠️ 無法推送小程式到手機：{e}", e=self.proc_output(r)))
            return None
        r = self.run_capture(
            self.adb("shell", f"CLASSPATH={HELPER_REMOTE} app_process / flasher.AppLister"), timeout=180
        )
        apps = parse_app_lister(r.stdout or "")
        if not apps:
            err = (self.proc_output(r) or "").strip().splitlines()
            self.tlog(T("⚠️ 手機端小程式執行失敗，App 名稱改用套件名稱顯示：{e}", e=err[-1] if err else r.returncode))
            return None
        return apps

    def _load_apps_fallback(self):
        out = self.run_capture(self.adb("shell", "pm", "list", "packages"), timeout=60).stdout or ""
        third = self.run_capture(self.adb("shell", "pm", "list", "packages", "-3"), timeout=60).stdout or ""
        disabled = self.run_capture(self.adb("shell", "pm", "list", "packages", "-d"), timeout=60).stdout or ""

        def pkgs(text):
            return {ln.strip()[len("package:"):] for ln in text.splitlines() if ln.strip().startswith("package:")}

        third, disabled = pkgs(third), pkgs(disabled)
        try:
            extra = parse_dumpsys_packages(
                self.run_capture(self.adb("shell", "dumpsys", "package", "packages"), timeout=120).stdout or ""
            )
        except Exception:
            log_exc()
            extra = {}
        apps = {}
        for p in pkgs(out):
            e = extra.get(p, {})
            apps[p] = {
                "pkg": p, "label": self._label_cache.get(p, p), "version": e.get("version", ""), "code": 0,
                "system": p not in third, "enabled": p not in disabled,
                "installed": e.get("installed", 0), "updated": e.get("updated", 0), "size": 0,
            }
        return apps

    def _set_apps(self, apps):
        self._apps = apps
        self.apply_app_filter()

    def sort_apps_by(self, key):
        cur, desc = self._app_sort
        self._app_sort = (key, not desc if key == cur else key in ("size", "installed"))
        self.apply_app_filter()

    def _app_sort_value(self, a, key):
        if key == "type":
            return (a["system"], a["label"].lower())
        if key == "cat":
            return (self.app_cat(a["pkg"]) == "", self.app_cat(a["pkg"]).lower(), a["label"].lower())
        if key in ("size", "installed"):
            return a[key]
        if key == "version":
            return a["code"] or a["version"]
        return str(a[key]).lower()

    def apply_app_filter(self):
        if not hasattr(self, "app_tree"):
            return
        key = self.app_filter.get().strip().lower()
        show_sys = self.show_system_apps.get()
        pool = [a for a in self._apps.values() if show_sys or not a["system"]]
        shown = [a for a in pool if key in a["label"].lower() or key in a["pkg"].lower()]
        cf = self.cat_filter.get()
        if cf == T("未分類"):
            shown = [a for a in shown if not self.app_cat(a["pkg"])]
        elif cf != T("全部分類"):
            shown = [a for a in shown if self.app_cat(a["pkg"]) == cf]
        sort_key, desc = self._app_sort
        try:
            shown.sort(key=lambda a: self._app_sort_value(a, sort_key), reverse=desc)
        except TypeError:
            log_exc(logging.DEBUG)
            shown.sort(key=lambda a: str(self._app_sort_value(a, sort_key)), reverse=desc)

        selected = set(self.app_tree.selection())
        self.app_tree.delete(*self.app_tree.get_children())
        for a in shown:
            kind = T("系統") if a["system"] else T("使用者")
            if not a["enabled"]:
                kind += T("・停用")
            cat = self.app_cat(a["pkg"])
            img = self._icon_image(a["pkg"])
            self.app_tree.insert(
                "", "end", iid=a["pkg"], **({"image": img} if img else {}),
                tags=(cat_color_tag(cat),) if (a["enabled"] and cat) else (() if a["enabled"] else ("disabled",)),
                values=(a["label"], a["pkg"], a["version"] or "—", human_size(a["size"]), ms_date(a["installed"]), kind,
                        self.app_cat(a["pkg"]) or "—"),
            )
        keep = [p for p in selected if self.app_tree.exists(p)]
        if keep:
            self.app_tree.selection_set(keep)
        for k, title, _w, _a in self.app_columns:
            arrow = (" ▼" if desc else " ▲") if k == sort_key else ""
            self.app_tree.heading(k, text=title + arrow)
        if self._apps:
            self._app_count_base = T("共 {n} 個 App，顯示 {s} 個", n=len(pool), s=len(shown))
            self.update_app_count()

    def save_app_col_widths(self, _event=None):
        """放開滑鼠時，若欄寬有變就存起來（下次開啟沿用）"""
        try:
            cur = {k: int(self.app_tree.column(k, "width")) for k, *_ in self.app_columns}
        except tk.TclError:
            log_exc(logging.DEBUG)
            return
        if cur != (self.settings.get("app_col_widths") or {}):
            self.settings["app_col_widths"] = cur
            self.save_settings()

    def update_app_count(self, _event=None):
        """底部計數：共 N 個、顯示 S 個，有選取時再加上「已選 K 個」"""
        base = getattr(self, "_app_count_base", None)
        if not base or not self._apps:
            return
        k = len(self.app_tree.selection())
        self.app_count.configure(text=base + (T("　·　已選 {k} 個", k=k) if k else ""))

    # ---- App 分類（存在電腦設定，並同步一份到手機 /sdcard/FlasherTool/app_categories.json）
    CAT_REMOTE_DIR = "/sdcard/FlasherTool"
    CAT_REMOTE = "/sdcard/FlasherTool/app_categories.json"

    def _cat_store(self):
        store = self.settings.setdefault("app_categories", {})
        return store.setdefault(self.dev_serial or "default", {})

    def app_cat(self, pkg):
        return self._cat_store().get(pkg, "")

    def category_names(self):
        return sorted({c for c in self._cat_store().values() if c})

    def refresh_cat_menu(self):
        names = self.category_names()
        values = [T("全部分類"), T("未分類")] + names
        self.cat_menu.configure(values=values)
        if self.cat_filter.get() not in values:
            self.cat_filter.set(T("全部分類"))

    def set_categories(self, pkgs, cat):
        store = self._cat_store()
        for p in pkgs:
            if cat:
                store[p] = cat
            else:
                store.pop(p, None)
        self.refresh_cat_menu()
        self.apply_app_filter()
        self.save_settings()
        self.sync_categories_to_phone()

    def rename_category(self, old, new):
        store = self._cat_store()
        for p, c in list(store.items()):
            if c == old:
                store[p] = new
        if self.cat_filter.get() == old:
            self.cat_filter.set(new)
        self.refresh_cat_menu()
        self.apply_app_filter()
        self.save_settings()
        self.sync_categories_to_phone()

    def delete_category(self, name):
        store = self._cat_store()
        for p, c in list(store.items()):
            if c == name:
                del store[p]
        self.refresh_cat_menu()
        self.apply_app_filter()
        self.save_settings()
        self.sync_categories_to_phone()

    def new_category_for(self, pkgs):
        name = ask_text(self, T("新增分類"), T("分類名稱（例如 銀行、遊戲、Root 工具）："))
        name = (name or "").strip()
        if name and name not in (T("全部分類"), T("未分類"), "—"):
            self.set_categories(pkgs, name)

    def show_category_menu(self, event=None):
        pkgs = self.selected_packages()
        # 選單字放大（預設的 Tk 選單字很小），子選單共用同一個字型
        mopts = dict(tearoff=0, font=self.menu_font())
        menu = tk.Menu(self, **mopts)
        if pkgs:
            menu.add_command(label=T("🏷 替選取的 {n} 個 App 設定分類：", n=len(pkgs)), state="disabled")
            for c in self.category_names():
                menu.add_command(label="    " + c, command=lambda c=c: self.set_categories(pkgs, c))
            menu.add_command(label=T("    ＋ 新增分類..."), command=lambda: self.new_category_for(pkgs))
            menu.add_command(label=T("    ✖ 清除分類"), command=lambda: self.set_categories(pkgs, ""))
        else:
            menu.add_command(label=T("（先在清單選取 App，才能設定分類）"), state="disabled")
        if pkgs:
            menu.add_separator()
            menu.add_command(label=T("🗄 備份選取 App 的資料（需 Root）"), command=lambda: self.backup_app_data(pkgs))
        menu.add_command(label=T("♻️ 還原 App 資料...（需 Root）"), command=self.restore_app_data)
        if len(pkgs) >= 2:
            menu.add_separator()
            menu.add_command(label=T("📂 把選取的 App 在手機桌面合併成資料夾"), command=lambda: self.merge_icons_to_folder(pkgs))
        names = self.category_names()
        if names:
            menu.add_separator()
            ren = tk.Menu(menu, **mopts)
            dele = tk.Menu(menu, **mopts)
            for c in names:
                ren.add_command(label=c, command=lambda c=c: self.ask_rename_category(c))
                dele.add_command(label=c, command=lambda c=c: self.ask_delete_category(c))
            menu.add_cascade(label=T("✏️ 重新命名分類"), menu=ren)
            menu.add_cascade(label=T("🗑 刪除分類（App 保留）"), menu=dele)
        menu.add_separator()
        menu.add_command(label=T("🤖 自動分類未分類的 App"), command=self.auto_categorize_apps)
        menu.add_command(label=T("🗂 依分類整理手機桌面（需 Root）"), command=self.arrange_home_screen)
        menu.add_command(label=T("↩️ 還原桌面備份..."), command=self.restore_home_backup)
        try:
            if event is not None:
                menu.tk_popup(event.x_root, event.y_root)
            else:
                menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        finally:
            menu.grab_release()

    def on_app_right_click(self, event):
        row = self.app_tree.identify_row(event.y)
        if row and row not in self.app_tree.selection():
            self.app_tree.selection_set(row)
        self.show_category_menu(event)

    def ask_rename_category(self, old):
        new = (ask_text(self, T("重新命名分類"), T("「{o}」的新名稱：", o=old), old) or "").strip()
        if new and new != old:
            self.rename_category(old, new)

    def ask_delete_category(self, name):
        if messagebox.askyesno(T("刪除分類"), T("刪除分類「{n}」？裡面的 App 會變成未分類（不會解除安裝）。", n=name)):
            self.delete_category(name)

    def merge_icons_to_folder(self, pkgs):
        """說明如何在手機桌面手動把選取的 App 合併成資料夾。
        自動模擬拖曳（先後試過：分段 input motionevent、單一條 input swipe）在實機測試中
        三次都讓圖示從桌面消失（App 本身沒被移除安裝，但捷徑不見了），換了兩種不同的技術手段
        結果都一樣，代表問題出在這支手機的桌面程式如何解讀「拖曳」手勢本身，不是呼叫方式的問題，
        已經不適合再用猜的去改，所以這裡只顯示手動操作教學，不再對手機送出任何拖曳指令。"""
        if len(pkgs) < 2:
            messagebox.showinfo(T("桌面資料夾"), T("請先在清單選取至少 2 個 App。"))
            return
        names = "、".join(self._apps.get(p, {}).get("label", p) for p in pkgs)
        messagebox.showinfo(
            T("桌面資料夾"),
            T("💡 手機有 Root 的話，可以把這些 App 設成同一個分類，再按「🗂 整理桌面」自動建立資料夾。") + "\n\n" +
            T("自動拖曳合併資料夾的功能，在實機測試中會讓圖示從桌面消失"
              "（App 不會被移除安裝，捷徑通常會回到「往上滑的抽屜」裡），換了兩種不同的模擬拖曳方式結果都一樣，"
              "所以這個功能改成手動教學，不會再自動對手機操作：\n\n"
              "1. 在手機桌面找到：{n}\n"
              "   （如果有的圖示不在桌面上，先到抽屜把它拖到桌面）\n"
              "2. 長按其中一個圖示，拖到另一個圖示上方放開，手機就會自動建立資料夾\n"
              "3. 再把其他圖示依序拖進同一個資料夾\n"
              "4. 點開資料夾可以自行命名", n=names),
        )

    # ---- 自動分類 / 依分類整理桌面
    def auto_categorize_apps(self):
        """依規則替「未分類」的 App 設定分類（已手動分類的不動）"""
        if not self._apps:
            messagebox.showinfo(T("自動分類"), T("請先按「🔄 重新整理清單」載入手機上的 App。"))
            return
        rules = load_cat_rules()
        store = self._cat_store()
        guess = {}
        for p, a in self._apps.items():
            if store.get(p):
                continue
            c = guess_category(p, a.get("label", p), a.get("system", False), rules)
            if c:
                guess[p] = c
        if not guess:
            messagebox.showinfo(T("自動分類"), T("沒有可以自動分類的 App（規則都沒對到，或都已經分類過了）。"))
            return
        counts = {}
        for c in guess.values():
            counts[c] = counts.get(c, 0) + 1
        summary = "\n".join(f"  {c}：{n}" for c, n in sorted(counts.items(), key=lambda x: -x[1]))
        if not messagebox.askyesno(
            T("自動分類"),
            T("將替 {n} 個未分類的 App 設定分類：\n\n{s}\n\n已經手動分類的 App 不會被改動。要繼續嗎？", n=len(guess), s=summary),
        ):
            return
        store.update(guess)
        self.refresh_cat_menu()
        self.apply_app_filter()
        self.save_settings()
        self.sync_categories_to_phone()
        self.log(T("🤖 已自動分類 {n} 個 App", n=len(guess)))

    def arrange_home_screen(self):
        """依 FlasherTool 的分類，直接改寫手機桌面程式的資料庫，把 App 排成資料夾（需要 Root）"""
        if not self.require_mode(("adb",), T("整理桌面")):
            return
        if not any(self._cat_store().values()):
            messagebox.showinfo(
                T("整理桌面"),
                T("目前這支手機還沒有任何 App 分類。\n\n請先在清單選取 App →「🏷 分類」設定分類，"
                  "或用「🏷 分類」→「🤖 自動分類未分類的 App」。"),
            )
            return
        if not messagebox.askyesno(
            T("整理桌面"),
            T("將依目前的分類重新排列手機桌面：\n\n"
              "• 每個分類變成一個資料夾（只有 1 個 App 的分類直接放圖示）\n"
              "• 沒有分類的 App 放進「其他」資料夾\n"
              "• 下方固定列不動；App 本身不會被移除，抽屜裡都還在\n"
              "• 會先把目前的桌面備份到程式旁的 launcher_backups，可用「↩️ 還原桌面備份」還原\n\n"
              "需要 Root（Magisk / KSU 要允許「Shell」的超級使用者請求）。要繼續嗎？"),
        ):
            return

        def task():
            try:
                with self.busy():
                    self._do_arrange_home()
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 整理桌面失敗：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def _launcher_target(self, prefix):
        """找出桌面程式與它的資料庫；回傳 dict 或 None（並寫日誌說明原因）"""
        r = self.run_capture(self.adb("shell", "cmd package resolve-activity --brief "
                                      "-a android.intent.action.MAIN -c android.intent.category.HOME"), timeout=20)
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if "/" in ln]
        if not lines:
            self.tlog(T("❌ 找不到手機的桌面程式"))
            return None
        pkg = lines[-1].split("/")[0]
        r = self.run_capture(self.adb("shell", self._as_root(prefix, f"ls -t /data/data/{pkg}/databases/")), timeout=20)
        names = [ln.strip() for ln in (r.stdout or "").splitlines() if re.match(r"^launcher.*\.db$", ln.strip())]
        if not names:
            self.tlog(T("❌ 桌面程式 {p} 不是 Launcher3 系列（找不到 launcher*.db），目前不支援", p=pkg))
            return None
        db = f"/data/data/{pkg}/databases/{names[0]}"
        owner = (self.run_capture(self.adb("shell", self._as_root(prefix, f"stat -c %u:%g {db}")),
                                  timeout=20).stdout or "").strip().splitlines()
        if not owner or not re.match(r"^\d+:\d+$", owner[-1]):
            self.tlog(T("❌ 無法讀取桌面資料庫的擁有者"))
            return None
        cols, rows = 4, 5
        m = re.match(r"launcher_(\d+)_by_(\d+)\.db", names[0])
        if m:
            cols, rows = int(m.group(1)), int(m.group(2))
        return {"pkg": pkg, "db": db, "name": names[0], "owner": owner[-1], "cols": cols, "rows": rows}

    def _push_launcher_db(self, prefix, t, local):
        r = self.run_capture(self.adb("push", local, LAUNCHER_TMP_REMOTE), timeout=60)
        if r.returncode != 0:
            raise RuntimeError(self.proc_output(r))
        db = t["db"]
        self.run_capture(self.adb("shell", self._as_root(
            prefix,
            f"am force-stop {t['pkg']}; cat {LAUNCHER_TMP_REMOTE} > {db}; rm -f {db}-journal {db}-wal {db}-shm; "
            f"chown {t['owner']} {db}; chmod 660 {db}; restorecon {db} 2>/dev/null; rm -f {LAUNCHER_TMP_REMOTE}",
        )), timeout=30)
        self.run_capture(self.adb("shell", "input keyevent KEYCODE_HOME"), timeout=15)

    def _do_arrange_home(self):
        self.tlog(T("\n=== 依分類整理手機桌面 ==="))
        prefix = self._root_prefix()
        if prefix is None:
            self.tlog(T("❌ 沒有 Root 權限。請在 Magisk →「超級使用者」→ ＋ → 顯示系統應用程式 → 勾選「Shell」後再試一次。"))
            return
        t = self._launcher_target(prefix)
        if not t:
            return
        self.tlog(T("🏠 桌面程式：{p}（{n}，{c}×{r}）", p=t["pkg"], n=t["name"], c=t["cols"], r=t["rows"]))

        # 可以從桌面開啟的 App
        r = self.run_capture(self.adb("shell", "cmd package query-activities --brief "
                                      "-a android.intent.action.MAIN -c android.intent.category.LAUNCHER"), timeout=60)
        comps = {}
        for ln in (r.stdout or "").splitlines():
            ln = ln.strip()
            if re.match(r"^[\w.]+/[\w.$]+$", ln):
                comps.setdefault(ln.split("/")[0], ln)

        # 取出資料庫並備份
        work = tempfile.mkdtemp(prefix="flasher_launcher_")
        local = os.path.join(work, "launcher.db")
        self.run_capture(self.adb("shell", self._as_root(prefix, f"am force-stop {t['pkg']}; cp {t['db']} {LAUNCHER_TMP_REMOTE}")), timeout=30)
        r = self.run_capture(self.adb("pull", LAUNCHER_TMP_REMOTE, local), timeout=60)
        self.run_capture(self.adb("shell", f"rm -f {LAUNCHER_TMP_REMOTE}"), timeout=15)
        if r.returncode != 0 or not os.path.isfile(local):
            self.tlog(T("❌ 無法取得桌面資料庫：{e}", e=self.proc_output(r)))
            return
        bdir = os.path.join(get_exe_dir(), "launcher_backups")
        os.makedirs(bdir, exist_ok=True)
        backup = os.path.join(bdir, f"{self.dev_serial or 'device'}_{t['name']}_{timestamp()}.bak")
        shutil.copy2(local, backup)
        self.tlog(T("💾 已備份目前的桌面：{p}", p=backup))

        con = sqlite3.connect(local)
        try:
            cur = con.cursor()
            cur.execute("SELECT intent FROM favorites WHERE container=-101 AND intent IS NOT NULL")
            hotseat = set()
            for (intent,) in cur.fetchall():
                m = re.search(r"component=([^;/]+)/", intent or "")
                if m:
                    hotseat.add(m.group(1))

            # 分組：分類 → App；沒分類的進「其他」
            store = self._cat_store()
            other = T("其他")
            rule_order = [name for name, _p, _k in load_cat_rules()]
            groups, standalone = {}, []
            for pkg, comp in comps.items():
                if pkg == t["pkg"] or pkg in hotseat:
                    continue
                a = self._apps.get(pkg) or {}
                label = a.get("label") or self._label_cache.get(pkg) or pkg.split(".")[-1]
                entry = (label, comp)
                cat = store.get(pkg, "")
                if not cat and pkg in HOME_STANDALONE:
                    standalone.append(entry)
                else:
                    groups.setdefault(cat or other, []).append(entry)
            order = sorted(groups, key=lambda c: (c == other, rule_order.index(c) if c in rule_order else len(rule_order), c))

            items = []  # (title, [(label, comp)...])；title 為 None 代表單一圖示
            for c in order:
                apps = sorted(groups[c], key=lambda x: x[0].lower())
                items.append((c, apps) if len(apps) >= 2 else (None, apps))
            items += [(None, [e]) for e in sorted(standalone)]

            start_row = 1  # 第 0 列通常是 Google 小工具（日期/天氣）
            per_screen = t["cols"] * max(1, t["rows"] - start_row)
            now = int(time.time() * 1000)
            ins = ("INSERT INTO favorites(_id,title,intent,container,screen,cellX,cellY,spanX,spanY,itemType,modified,rank) "
                   "VALUES (?,?,?,?,?,?,?,1,1,?,?,?)")
            cur.execute("DELETE FROM favorites WHERE container <> -101")
            cur.execute("SELECT COALESCE(MAX(_id), 0) FROM favorites")
            next_id = max(1000, cur.fetchone()[0] + 1)
            for slot, (title, apps) in enumerate(items):
                screen, pos = divmod(slot, per_screen)
                x, y = pos % t["cols"], start_row + pos // t["cols"]
                if title:
                    fid = next_id
                    next_id += 1
                    cur.execute(ins, (fid, title, None, -100, screen, x, y, 2, now, 0))
                    for rank, (label, comp) in enumerate(apps):
                        cur.execute(ins, (next_id, label, LAUNCHER_INTENT.format(c=comp), fid, 0,
                                          rank % 4, rank // 4, 0, now, rank))
                        next_id += 1
                    self.tlog(T("  📁 {t}（{n}）：{a}", t=title, n=len(apps), a="、".join(l for l, _c in apps)))
                else:
                    label, comp = apps[0]
                    cur.execute(ins, (next_id, label, LAUNCHER_INTENT.format(c=comp), -100, screen, x, y, 0, now, 0))
                    next_id += 1
                    self.tlog(T("  ▫️ {a}", a=label))
            con.commit()
            ok = cur.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            con.close()
        if ok != "ok":
            self.tlog(T("❌ 資料庫檢查失敗（{e}），手機沒有被修改", e=ok))
            return

        self._push_launcher_db(prefix, t, local)
        shutil.rmtree(work, ignore_errors=True)
        self.tlog(T("✅ 桌面整理完成，共 {n} 個 App。不滿意可用「🏷 分類」→「↩️ 還原桌面備份」還原。", n=sum(len(a) for _t, a in items)))

    def restore_home_backup(self):
        if not self.require_mode(("adb",), T("還原桌面備份")):
            return
        bdir = os.path.join(get_exe_dir(), "launcher_backups")
        path = filedialog.askopenfilename(
            title=T("選擇要還原的桌面備份"), initialdir=bdir if os.path.isdir(bdir) else get_exe_dir(),
            filetypes=[(T("桌面備份"), "*.bak *.db"), (T("所有檔案"), "*.*")],
        )
        if not path:
            return

        def task():
            try:
                with self.busy():
                    prefix = self._root_prefix()
                    if prefix is None:
                        self.tlog(T("❌ 沒有 Root 權限。請在 Magisk →「超級使用者」→ ＋ → 顯示系統應用程式 → 勾選「Shell」後再試一次。"))
                        return
                    t = self._launcher_target(prefix)
                    if not t:
                        return
                    self._push_launcher_db(prefix, t, path)
                    self.tlog(T("✅ 已還原桌面：{p}", p=os.path.basename(path)))
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 還原桌面失敗：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def sync_categories_to_phone(self):
        """把目前這支手機的分類寫到手機，換電腦或重新安裝程式後可以還原"""
        if self.dev_mode != "adb":
            return
        data = json.dumps(self._cat_store(), ensure_ascii=False, indent=1)

        def task():
            try:
                tmp = os.path.join(tempfile.gettempdir(), "app_categories.json")
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(data)
                self.run_capture(self.adb("shell", "mkdir", "-p", self.CAT_REMOTE_DIR), timeout=15)
                self.run_capture(self.adb("push", tmp, self.CAT_REMOTE), timeout=30)
            except Exception:
                log_exc()

        threading.Thread(target=task, daemon=True).start()

    def load_categories_from_phone(self):
        """讀取手機上的分類檔並合併進來（背景執行緒）"""
        try:
            r = self.run_capture(self.adb("shell", "cat", self.CAT_REMOTE), timeout=15)
            remote = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
        except Exception:
            log_exc()
            return
        if not isinstance(remote, dict) or not remote:
            return
        store = self._cat_store()
        changed = False
        for p, c in remote.items():
            if isinstance(p, str) and isinstance(c, str) and c and store.get(p) != c:
                store[p] = c
                changed = True
        if changed:
            self.ui(self.refresh_cat_menu)
            self.ui(self.save_settings)

    def selected_packages(self):
        return list(self.app_tree.selection())

    def app_display_name(self, pkg):
        a = self._apps.get(pkg)
        return f"{a['label']} ({pkg})" if a and a["label"] != pkg else pkg

    def copy_selected_packages(self, _event=None):
        pkgs = self.selected_packages()
        if pkgs:
            self.clipboard_clear()
            self.clipboard_append("\n".join(pkgs))
            self.log(T("📋 已複製 {n} 個套件名稱", n=len(pkgs)))
        return "break"

    def backup_selected_apps(self):
        pkgs = self.selected_packages()
        if not pkgs:
            messagebox.showinfo(T("備份 APK"), T("請先在清單中選取 App（可按住 Ctrl / Shift 多選）。"))
            return
        if not self.require_mode(("adb",), T("備份 APK")):
            return
        folder = os.path.join(get_exe_dir(), "apk_backups")
        os.makedirs(folder, exist_ok=True)

        def task():
            ok = 0
            for i, pkg in enumerate(pkgs):
                self.tprogress(int(i * 100 / len(pkgs)), T("備份 APK"))
                out = self.run_capture(self.adb("shell", "pm", "path", pkg), timeout=30).stdout or ""
                remote = [ln.strip()[len("package:"):] for ln in out.splitlines() if ln.strip().startswith("package:")]
                if not remote:
                    self.tlog(T("❌ 找不到 {p} 的 APK 路徑", p=pkg))
                    continue
                if len(remote) == 1:
                    dest = os.path.join(folder, f"{pkg}.apk")
                    r = self.run_capture(self.adb("pull", remote[0], dest), timeout=600)
                else:  # 分割 APK
                    dest = os.path.join(folder, pkg)
                    os.makedirs(dest, exist_ok=True)
                    r = None
                    for rp in remote:
                        r = self.run_capture(self.adb("pull", rp, os.path.join(dest, os.path.basename(rp))), timeout=600)
                        if r.returncode != 0:
                            break
                if r is not None and r.returncode == 0:
                    ok += 1
                    self.tlog(T("✅ {p} → {d}", p=pkg, d=dest))
                else:
                    self.tlog(T("❌ 備份 {p} 失敗：{e}", p=pkg, e=self.proc_output(r) if r else ""))
            self.tprogress(100, T("✅ 備份完成"))
            self.tlog(T("💾 APK 備份完成：成功 {o} / 共 {n}，資料夾：{f}", o=ok, n=len(pkgs), f=folder))
            if ok:
                open_path(folder)

        threading.Thread(target=task, daemon=True).start()

    def uninstall_selected_apps(self):
        pkgs = self.selected_packages()
        if not pkgs:
            messagebox.showinfo(T("移除 App"), T("請先在清單中選取 App（可按住 Ctrl / Shift 多選）。"))
            return
        if not self.require_mode(("adb",), T("移除 App")):
            return
        names = "\n".join(self.app_display_name(p) for p in pkgs[:15]) + ("\n…" if len(pkgs) > 15 else "")
        has_sys = any(self._apps.get(p, {}).get("system") for p in pkgs)
        warn = T("\n\n⚠️ 移除系統 App 可能造成系統異常，請確定你知道它的用途。") if has_sys else ""
        if not messagebox.askyesno(
            T("移除 App"), T("確定要移除以下 {n} 個 App 嗎？\n\n{p}{w}", n=len(pkgs), p=names, w=warn), icon="warning"
        ):
            return

        def task():
            for pkg in pkgs:
                r = self.run_capture(self.adb("uninstall", pkg), timeout=120)
                out = self.proc_output(r)
                if "Success" not in out:
                    # 系統 App 只能對目前使用者移除
                    r = self.run_capture(self.adb("shell", "pm", "uninstall", "--user", "0", pkg), timeout=120)
                    out = self.proc_output(r)
                mark = "✅" if "Success" in out else "❌"
                self.tlog(f"{mark} {pkg}: {out}")
            self.ui(self.refresh_packages)

        threading.Thread(target=task, daemon=True).start()

    # ------------------------------------------------------------------ 截圖 / 錄影
    def take_screenshot(self):
        if not self.require_mode(("adb",), T("截圖")):
            return

        def task():
            try:
                r = self.run_bytes(self.adb("exec-out", "screencap", "-p"), timeout=30)
                data = r.stdout or b""
                if not data.startswith(b"\x89PNG"):
                    self.tlog(T("❌ 截圖失敗：{e}", e=(r.stderr or b"").decode("utf-8", "replace").strip()))
                    return
                folder = os.path.join(get_exe_dir(), "screenshots")
                os.makedirs(folder, exist_ok=True)
                path = os.path.join(folder, f"screen_{timestamp()}.png")
                with open(path, "wb") as f:
                    f.write(data)
                self.tlog(T("📸 已儲存截圖：{p}", p=path))
                open_path(path)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 截圖失敗：{e}", e=e))

        threading.Thread(target=task, daemon=True).start()

    def toggle_record(self):
        if self.record_proc is not None and self.record_proc.poll() is None:
            self.btn_record.configure(state="disabled", text=T("⏳ 儲存中..."))
            threading.Thread(
                target=lambda: self.run_capture(self.adb("shell", "pkill -INT screenrecord || killall -INT screenrecord"), timeout=15),
                daemon=True,
            ).start()
            return
        if not self.require_mode(("adb",), T("螢幕錄影")):
            return
        remote = "/sdcard/flasher_record.mp4"
        try:
            self.record_proc = subprocess.Popen(
                self.adb("shell", "screenrecord", "--bit-rate", "8000000", remote),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                creationflags=no_window_flag(),
            )
        except Exception as e:
            log_exc()
            self.log(T("❌ 無法開始錄影：{e}", e=e))
            return
        self.btn_record.configure(text=T("⏹ 停止錄影"))
        self.log(T("⏺ 開始錄影（最長 3 分鐘），再按一次「停止錄影」結束"))
        proc = self.record_proc

        def wait_and_pull():
            proc.wait()
            time.sleep(1.5)  # 等手機寫完檔案
            folder = os.path.join(get_exe_dir(), "screenshots")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"record_{timestamp()}.mp4")
            r = self.run_capture(self.adb("pull", remote, path), timeout=300)
            self.run_capture(self.adb("shell", "rm", "-f", remote), timeout=30)
            if r.returncode == 0 and os.path.isfile(path):
                self.tlog(T("🎬 已儲存錄影：{p}", p=path))
                open_path(path)
            else:
                self.tlog(T("❌ 取回錄影失敗：{e}", e=self.proc_output(r)))
            self.ui(lambda: self.btn_record.configure(state="normal", text=T("⏺ 開始錄影")))

        threading.Thread(target=wait_and_pull, daemon=True).start()

    # ------------------------------------------------------------------ Logcat
    def open_logcat(self):
        if self.logcat_win is not None and self.logcat_win.winfo_exists():
            self.logcat_win.focus()
            return
        if not self.require_mode(("adb", "recovery"), "Logcat"):
            return
        self.logcat_win = LogcatWindow(self)

    # ------------------------------------------------------------------ 日誌
    def log(self, message, overwrite_last=False):
        tb = self.log_box._textbox
        if overwrite_last and "lastline" in tb.mark_names():
            tb.delete("lastline", "end-1c")  # 覆寫上一行 (用於 \r 進度列)
        else:
            tb.mark_set("lastline", "end-1c")
            tb.mark_gravity("lastline", "left")
        if message.strip():  # 時間戳放在開頭換行之後；進度列覆寫時也會更新時間
            body = message.lstrip("\n")
            message = message[: len(message) - len(body)] + time.strftime("[%H:%M:%S] ") + body
        for line in (message + "\n").splitlines(keepends=True):  # 一則訊息可能有多行，逐行各自上色
            self.hist_mark(line)
            kind = self.log_tag(line)
            start = tb.index("end-1c")
            m = re.match(r"^(\[\d\d:\d\d:\d\d\] )(.*)$", line, re.S)
            if m:  # 時間戳記灰色，其餘依類別上色
                tb.insert("end", m.group(1), (kind, "ts"))
                tb.insert("end", m.group(2), (kind,))
            else:
                tb.insert("end", line, (kind,))
            for a, b in find_paths(line):  # 存在的檔案／資料夾路徑做成可點擊連結
                tb.tag_add("link", f"{start}+{a}c", f"{start}+{b}c")
            if not line.lstrip().startswith(("💡", "❯")) and not re.match(r"^\[\d\d:\d\d:\d\d\] (💡|❯)", line):
                hint = explain_error(line)
                if hint:  # 同一種錯誤 20 秒內只說明一次
                    last = getattr(self, "_hint_times", {})
                    if time.time() - last.get(hint[0], 0) > 20:
                        last[hint[0]] = time.time()
                        self._hint_times = last
                        tb.insert("end", "    💡 " + T(hint[1]) + "\n", ("info",))
        tb.see("end")

    @staticmethod
    def log_tag(message):
        """依訊息內容決定日誌行的顏色類別：err 紅、warn 黃、ok 綠、其餘 normal"""
        m = message.lower()
        if "❌" in message or "🛑" in message or "失敗" in message or "錯誤" in message or "error" in m or "failed" in m:
            return "err"
        if "⚠" in message or "警告" in message or "warning" in m:
            return "warn"
        if "✅" in message or "成功" in message or "完成" in message:
            return "ok"
        if "❯" in message:
            return "cmd"
        if any(ch in message for ch in ("💡", "ℹ", "📌", "🔎", "👉", "📦", "⬇", "🔄", "⏳", "📂", "🤖", "🗂")):
            return "info"
        return "normal"

    def on_log_link(self, event):
        tb = self.log_box._textbox
        idx = tb.index(f"@{event.x},{event.y}")
        rng = tb.tag_prevrange("link", idx + "+1c")
        if not rng:
            return
        path = tb.get(*rng)
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        if os.path.isdir(folder):
            open_path(folder)
        return "break"

    def toggle_log_filter(self):
        """只顯示錯誤／警告行（其餘用 elide 隱藏，不刪除內容，再按一次就恢復）"""
        self.log_errors_only = not self.log_errors_only
        tb = self.log_box._textbox
        for t in ("normal", "ok", "cmd", "info"):
            tb.tag_configure(t, elide=self.log_errors_only)
        self.btn_log_filter.configure(
            text=T("🔍 顯示全部") if self.log_errors_only else T("🔍 只看錯誤"),
            fg_color="#B45309" if self.log_errors_only else C_GRAY_BTN,
        )
        tb.see("end")
        self.settings["log_errors_only"] = self.log_errors_only
        self.save_settings()
        self.renarrow()

    def copy_log(self):
        """複製日誌：有選取文字就複製選取的部分，否則複製整份日誌"""
        tb = self.log_box._textbox
        try:
            text = tb.get("sel.first", "sel.last")
        except tk.TclError:
            log_exc(logging.DEBUG)
            text = tb.get("1.0", "end-1c")
        if not text.strip():
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update_idletasks()
        self.btn_copy.configure(text=T("✅ 已複製"))
        self.after(1200, lambda: self.btn_copy.configure(text=T("📋 複製")))

    def paste_to_cmd(self):
        """把剪貼簿內容貼到下方命令列（多行會合併成一行）"""
        try:
            text = self.clipboard_get()
        except tk.TclError:
            log_exc(logging.DEBUG)
            return
        text = " ".join(text.split())
        if not text:
            return
        try:
            self.cmd_entry.delete("sel.first", "sel.last")
        except tk.TclError:
            log_exc(logging.DEBUG)
        self.cmd_entry.insert("insert", text)
        self.cmd_entry.focus_set()

    def clear_log(self):
        self.log_box.delete("1.0", "end")
        try:
            self.log_box._textbox.mark_unset("lastline")
        except Exception:
            log_exc()

    def export_log(self):
        path = filedialog.asksaveasfilename(
            initialdir=get_exe_dir(), initialfile=f"flasher_log_{timestamp()}.txt",
            defaultextension=".txt", filetypes=[("Text", "*.txt")], title=T("匯出日誌"),
        )
        if not path:
            return
        try:
            header = f"{APP_TITLE} v{APP_VERSION}  {datetime.now():%Y-%m-%d %H:%M:%S}\n"
            info = self.device_info
            if info:
                header += "device: " + ", ".join(f"{k}={v}" for k, v in info.items() if v is not None) + "\n"
            with open(path, "w", encoding="utf-8") as f:
                f.write(header + "-" * 72 + "\n" + self.log_box.get("1.0", "end"))
            self.log(T("💾 日誌已匯出：{p}", p=path))
        except Exception as e:
            log_exc()
            self.log(T("❌ 匯出失敗：{e}", e=e))

    # ------------------------------------------------------------------ 命令列
    def _load_history(self):
        try:
            with open(self.history_file, encoding="utf-8") as f:
                return [ln.rstrip("\n") for ln in f if ln.strip()][-HISTORY_LIMIT:]
        except Exception:
            log_exc()
            return []

    def _save_history(self):
        try:
            with open(self.history_file, "w", encoding="utf-8") as f:
                f.write("\n".join(self.history[-HISTORY_LIMIT:]) + "\n")
        except Exception:
            log_exc()

    def _set_entry(self, text):
        self.cmd_entry.delete(0, "end")
        self.cmd_entry.insert(0, text)
        self.cmd_entry.icursor("end")

    def complete_candidates(self, words):
        """指令列 Tab 補全：依前面已輸入的字決定可選項目"""
        parts = ["boot", "init_boot", "vendor_boot", "dtbo", "vbmeta", "vbmeta_system", "vbmeta_vendor", "recovery",
                 "system", "system_ext", "vendor", "product", "odm", "super", "userdata", "metadata", "modem", "persist"]
        tree = {
            (): ["adb", "fastboot", "help", "clear"],
            ("adb",): ["devices", "shell", "reboot", "install", "install-multiple", "uninstall", "push", "pull",
                       "sideload", "logcat", "exec-out", "root", "unroot", "remount", "disable-verity", "enable-verity",
                       "get-state", "get-serialno", "wait-for-device", "tcpip", "connect", "disconnect",
                       "start-server", "kill-server", "version", "bugreport"],
            ("adb", "reboot"): ["bootloader", "recovery", "sideload", "sideload-auto-reboot", "fastboot", "edl"],
            ("adb", "shell"): ["getprop", "pm", "am", "dumpsys", "settings", "wm", "input", "screencap", "reboot", "su"],
            ("adb", "shell", "pm"): ["list", "uninstall", "disable-user", "enable", "clear", "path"],
            ("fastboot",): ["devices", "flash", "getvar", "reboot", "set_active", "--set-active=a", "--set-active=b",
                            "flashing", "oem", "erase", "format", "boot", "fetch", "-w", "update", "continue"],
            ("fastboot", "getvar"): ["all", "current-slot", "unlocked", "product", "slot-count", "version-bootloader",
                                     "battery-level", "is-userspace", "secure", "max-download-size"],
            ("fastboot", "reboot"): ["bootloader", "recovery", "fastboot"],
            ("fastboot", "flashing"): ["unlock", "lock", "get_unlock_ability", "unlock_critical", "lock_critical"],
            ("fastboot", "oem"): ["unlock", "lock", "device-info"],
            ("fastboot", "set_active"): ["a", "b"],
        }
        for cmd in ("flash", "erase", "format", "fetch"):
            tree[("fastboot", cmd)] = parts
        return tree.get(tuple(words), [])

    def on_cmd_tab(self, _event=None):
        text = self.cmd_entry.get()[: self.cmd_entry.index("insert")]
        words = text.split()
        prefix = "" if (not words or text.endswith(" ")) else words.pop()
        cands = [c for c in self.complete_candidates(words) if c.startswith(prefix)]
        if not cands:
            return "break"
        if len(cands) == 1:
            add = cands[0][len(prefix):] + " "
        else:
            common = os.path.commonprefix(cands)
            add = common[len(prefix):]
            if not add:
                self.log(T("💡 可用：{c}", c="  ".join(cands)))
        if add:
            self.cmd_entry.insert("insert", add)
        return "break"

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
        self.quick_menu.set(T("⚡ 常用指令"))
        self.cmd_entry.focus_set()

    def on_ctrl_c(self, _event=None):
        # 有選取文字時維持原本的複製功能；沒有選取且有程序在跑時才中斷
        try:
            if self.cmd_entry._entry.selection_present():
                return None
        except Exception:
            log_exc()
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
                log_exc()
                self.log(T("⚠️ 無法送出輸入: {e}", e=e))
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

        if name in ("help", "?", "說明"):
            self.show_console_help()
            return
        if name in ("clear", "cls"):
            self.clear_log()
            return
        if name == "history":
            self.log("\n".join(f"{i + 1:>4}  {c}" for i, c in enumerate(self.history[-50:])) or T("(沒有歷史紀錄)"))
            return
        if name == "version":
            self.log(f"{APP_TITLE} v{APP_VERSION}")
            return
        if name == "update":
            self.check_for_update(silent=False)
            return
        if name == "rollback":
            self.rollback_update()
            return
        if name in ("savelog", "export"):
            self.export_log()
            return
        if name in ("info", "device"):
            self.log(self.mode_text(self.dev_mode) + (f"  ·  {self.dev_serial}" if self.dev_serial else ""))
            for k, v in self.device_info.items():
                if v is not None:
                    self.log(f"  {k:<10}: {v}")
            return
        if name in ("tools", "where"):
            pd = os.path.join(self.get_target_bin_dir(), PAYLOAD_DUMPER_EXE)
            self.log(
                f"adb      : {self.get_tool_cmd('adb')}\n"
                f"fastboot : {self.get_tool_cmd('fastboot')}\n"
                f"payload-dumper-go : {pd if os.path.isfile(pd) else T('(尚未下載，執行 6a 時自動下載)')}\n"
                + T("工作目錄 : {d}", d=self.console_cwd)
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
                self.log(T("❌ 找不到資料夾: {d}", d=target))
            return
        if name in ("flash", "sideload"):
            self.console_flash_shortcut(name, rest)
            return

        uses_shell_ops = re.search(r"[|&<>;]", line) is not None
        if name in DIRECT_TOOLS and not uses_shell_ops:
            try:
                args = self._split_args(rest)
            except ValueError as e:
                self.log(T("❌ 引號不成對: {e}", e=e))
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
            self.log(T("❌ 引號不成對: {e}", e=e))
            return
        if name == "flash":
            if len(args) != 2:
                self.log(T("用法: flash <分割區> <鏡像檔>   例如 flash init_boot magisk_patched.img"))
                return
            part, path = args
            if not os.path.isabs(path):
                path = os.path.join(self.console_cwd, path)
            if not os.path.isfile(path):
                self.log(T("❌ 找不到檔案: {f}", f=path))
                return
            self.start_console_process(
                self.fastboot("flash", part, path), f"fastboot flash {part} {os.path.basename(path)}",
                shell=False, encoding="utf-8",
            )
        else:
            if len(args) != 1:
                self.log(T("用法: sideload <zip 檔>"))
                return
            path = args[0] if os.path.isabs(args[0]) else os.path.join(self.console_cwd, args[0])
            if not os.path.isfile(path):
                self.log(T("❌ 找不到檔案: {f}", f=path))
                return
            self.run_command_async(self.adb("sideload", path), T("Sideload 結束"), track_sideload=True)

    def start_console_process(self, cmd, display, shell, encoding):
        self.log(f"\n❯ {display}")
        try:
            proc = subprocess.Popen(
                cmd, shell=shell, cwd=self.console_cwd, env=self.tool_env(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, **self.popen_kwargs(),
            )
            proc.console_encoding = encoding
        except FileNotFoundError:
            log_exc(logging.DEBUG)
            self.log(T("❌ 找不到這個指令。若是 adb / fastboot，請先按「⬇️ ADB」下載。"))
            return
        except Exception as e:
            log_exc()
            self.log(T("❌ 無法執行: {e}", e=e))
            return

        self.console_proc = proc
        self._track(proc)
        self._set_console_running(True)
        start = time.time()

        def worker():
            try:
                self.pump_output(proc.stdout, encoding=encoding)
            except Exception as e:
                log_exc()
                self.tlog(T("⚠️ 讀取輸出中斷: {e}", e=e))
            rc = proc.wait()
            elapsed = time.time() - start
            self._track(proc, add=False)

            def done():
                mark = "✅" if rc == 0 else "⚠️"
                self.log(T("{m} 結束 (返回碼 {rc}，耗時 {t:.1f} 秒)", m=mark, rc=rc, t=elapsed))
                if self.console_proc is proc:
                    self.console_proc = None
                    self._set_console_running(False)

            self.ui(done)

        threading.Thread(target=worker, daemon=True).start()

    def _set_console_running(self, running):
        if running:
            self.cmd_prompt.configure(text="»", text_color="#F59E0B")
            self.btn_cmd_run.configure(text=T("↵ 送出"))
            self.cmd_entry.configure(placeholder_text=T("程序執行中：輸入內容會送給它；輸入 stop 或按「停止」中斷"))
        else:
            self.cmd_prompt.configure(text="❯", text_color=C_ACCENT)
            self.btn_cmd_run.configure(text=T("▶ 執行"))
            self.cmd_entry.configure(placeholder_text=self._cmd_placeholder())

    def stop_processes(self):
        procs = [p for p in list(self.running_procs) if p.poll() is None]
        if not procs:
            self.log(T("ℹ️ 目前沒有執行中的程序"))
            return
        for p in procs:
            self.kill_proc(p)
        self.log(T("■ 已中斷 {n} 個執行中的程序", n=len(procs)))

    def show_console_help(self):
        self.log(T(HELP_TEXT) + "\n" + "-" * 72)

    # ------------------------------------------------------------------ 自動更新
    def cleanup_old_exe(self):
        """刪除上次更新留下的舊版 .old 檔"""
        if getattr(sys, "frozen", False):
            old = sys.executable + ".old"
            try:
                if os.path.exists(old):
                    os.remove(old)
            except Exception:
                log_exc()

    def check_for_update(self, silent=True):
        if getattr(self, "_update_busy", False):
            return
        self._update_busy = True
        self.btn_update.configure(state="disabled", text=T("⏳ 檢查中..."))

        def task():
            try:
                req = urllib.request.Request(
                    RELEASES_API, headers={"Accept": "application/vnd.github+json", "User-Agent": "FlasherTool"}
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.load(resp)
                tag = data.get("tag_name", "")
                if parse_version(tag) > parse_version(APP_VERSION):
                    self.ui(self.prompt_update, data)
                elif not silent:
                    self.tlog(T("✅ 目前已是最新版 v{v}", v=APP_VERSION))
                    self.ui(messagebox.showinfo, T("檢查更新"), T("目前已是最新版 v{v}", v=APP_VERSION))
            except Exception as e:
                log_exc()
                if not silent:
                    self.tlog(T("⚠️ 檢查更新失敗: {e}", e=e))
                    self.ui(messagebox.showwarning, T("檢查更新"), T("無法連線到 GitHub 檢查更新：\n{e}", e=e))
            finally:
                self._update_busy = False
                self.ui(lambda: self.btn_update.configure(state="normal", text=T("🔄 檢查更新")))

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
        self.log(T("\n🆕 發現新版本 {t}（目前 v{v}）", t=tag, v=APP_VERSION))
        if not messagebox.askyesno(
            T("發現新版本 {t}", t=tag),
            T("目前版本：v{v}\n最新版本：{t}\n\n{n}\n\n要立即下載並更新嗎？", v=APP_VERSION, t=tag, n=notes),
        ):
            self.log(T("ℹ️ 已略過本次更新，可隨時按右上角「🔄 檢查更新」"))
            return
        asset = next((a for a in release.get("assets", []) if a.get("name", "").lower().endswith(".exe")), None)
        if not getattr(sys, "frozen", False) or asset is None:
            # 以 .py 原始碼執行時無法自我替換，改開下載頁
            self.log(T("🌐 已開啟下載頁面：{u}", u=release.get("html_url", RELEASES_PAGE)))
            webbrowser.open(release.get("html_url", RELEASES_PAGE))
            return
        self.download_and_apply_update(tag, asset)

    def _clean_env(self):
        env = os.environ.copy()
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        for k in list(env):
            if k.startswith("_PYI") or k == "_MEIPASS2":
                env.pop(k, None)
        return env

    def download_and_apply_update(self, tag, asset):
        cur_exe = sys.executable
        new_exe = cur_exe + ".new"
        old_exe = cur_exe + ".old"
        url = asset["browser_download_url"]
        expected = (asset.get("digest") or "").removeprefix("sha256:").lower()
        self.btn_update.configure(state="disabled", text=T("⏳ 下載中..."))
        self.update_progress_ui(0, T("下載更新 {t}", t=tag))

        def task():
            stage = T("下載")
            try:
                self.tlog(T("⬇️ 正在下載 {n} ({s:.1f} MB)...", n=asset["name"], s=asset.get("size", 0) / 1024**2))
                urllib.request.urlretrieve(url, new_exe, reporthook=self._make_reporthook(T("下載更新 {t}", t=tag)))
                stage = T("校驗")
                if expected:
                    h = hashlib.sha256()
                    with open(new_exe, "rb") as f:
                        for chunk in iter(lambda: f.read(1024 * 1024), b""):
                            h.update(chunk)
                    if h.hexdigest() != expected:
                        os.remove(new_exe)
                        raise RuntimeError(T("SHA-256 校驗不符，檔案可能損毀，已取消更新"))
                    self.tlog(T("🔒 SHA-256 校驗通過"))
                stage = T("啟動自測")
                self.tlog(T("🧪 試跑新版確認能正常啟動..."))
                try:
                    r = subprocess.run([new_exe, "--selftest"], env=self._clean_env(), cwd=get_exe_dir(), timeout=90,
                                       capture_output=True, **self.popen_kwargs())
                except subprocess.TimeoutExpired:
                    raise RuntimeError(T("新版 90 秒內沒有啟動完成（可能被防毒軟體攔截），已保留目前版本"))
                if r.returncode != 0:
                    tail = ((r.stderr or b"").decode("utf-8", "replace").strip() or f"exit {r.returncode}")[-300:]
                    os.remove(new_exe)
                    raise RuntimeError(T("新版無法啟動（{e}），已保留目前版本，沒有換檔", e=tail))
                self.tlog(T("✅ 新版啟動自測通過"))
                stage = T("換檔")
                # Windows 允許改名執行中的 exe：舊檔改成 .old，新檔放到原位置
                if os.path.exists(old_exe):
                    os.remove(old_exe)
                os.replace(cur_exe, old_exe)
                try:
                    os.replace(new_exe, cur_exe)
                except Exception:
                    os.replace(old_exe, cur_exe)  # 還原
                    raise
                self.tprogress(100, T("✅ 已更新至 {t}", t=tag))
                self.tlog(T("🎉 已更新至 {t}，即將重新啟動...", t=tag))
                self.tlog(T("💡 如果新版有問題，在下方命令列輸入 rollback 可以回到更新前的版本"))
                self.ui(self.restart_after_update, tag)
            except Exception as e:
                log_exc()
                self.tlog(T("❌ 更新失敗（{s}階段）: {e}", s=stage, e=e))
                try:
                    if os.path.exists(new_exe):
                        os.remove(new_exe)
                except Exception:
                    log_exc()
                self.ui(lambda: self.btn_update.configure(state="normal", text=T("🔄 檢查更新")))

        threading.Thread(target=task, daemon=True).start()

    def rollback_update(self):
        """回到更新前的版本：把 .old 換回來"""
        cur_exe = sys.executable
        old_exe = cur_exe + ".old"
        if not getattr(sys, "frozen", False):
            self.log(T("ℹ️ 以原始碼執行，沒有可回復的 EXE 版本"))
            return
        if not os.path.isfile(old_exe):
            self.log(T("ℹ️ 找不到更新前的版本（{p}）", p=old_exe))
            return
        if not messagebox.askyesno(T("回到上一版"), T("要換回更新前的版本，並重新啟動嗎？")):
            return
        try:
            bad = cur_exe + ".bad"
            if os.path.exists(bad):
                os.remove(bad)
            os.replace(cur_exe, bad)
            os.replace(old_exe, cur_exe)
        except Exception as e:
            log_exc()
            self.log(T("❌ 回復失敗：{e}", e=e))
            return
        self.log(T("✅ 已換回更新前的版本，即將重新啟動..."))
        self.restart_app()

    def restart_after_update(self, tag):
        messagebox.showinfo(T("更新完成"), T("已更新至 {t}！\n按確定後會自動重新啟動。", t=tag))
        self.restart_app()

    def on_closing(self):
        if self._closing:
            return
        self._closing = True
        self.hist_finish()
        self.save_settings()
        if self.logcat_win is not None:
            try:
                self.logcat_win.stop()
            except Exception:
                log_exc()
        for p in list(self.running_procs) + ([self.record_proc] if self.record_proc else []) \
                + ([self._track_proc] if getattr(self, "_track_proc", None) else []):
            self.kill_proc(p)
        try:
            adb = self.get_tool_cmd("adb")
            if os.path.isfile(adb):
                subprocess.run([adb, "kill-server"], creationflags=no_window_flag(), timeout=5)
        except Exception:
            log_exc()
        self.destroy()


def sideload_guide_sections():
    """Sideload 說明內容：[(標題, 內文)]"""
    return [
        (T("📖 什麼是 Sideload？"), T(
            "Sideload 是「由電腦把 ROM 的 .zip 檔，透過 USB 線直接傳給手機的 Recovery 去安裝」。\n"
            "不需要先把 ROM 複製進手機儲存空間；手機停在 Recovery 的「Apply from ADB」畫面，等電腦送檔案過來。"
        )),
        (T("✅ 開始前先確認"), T(
            "• Bootloader 已解鎖，而且手機已經刷好可以 Sideload 的 Recovery（步驟 1 的鏡像）\n"
            "• 電腦偵測得到手機；偵測不到請先到「裝置工具」按「🔌 檢查 / 安裝 USB 驅動」\n"
            "• ROM 要符合手機機型（程式會比對，不符會警告）\n"
            "• 手機電量 50% 以上，並使用品質好的 USB 線（建議插機殼後方的 USB 孔）\n"
            "• 重要資料先備份：依 ROM 說明做 Format Data 會清空手機"
        )),
        (T("🪜 操作步驟"), T(
            "1. 手機進入 Recovery（步驟 1 刷完鏡像後按「2. Fastboot 重啟進 Recovery」）\n"
            "2. 如果 ROM 說明要求，先在 Recovery 選「Factory reset → Format data / Factory reset」（會清除資料）\n"
            "3. 在 Recovery 選「Apply update → Apply from ADB」，畫面會出現 Now send the package… 的提示\n"
            "4. 回到本程式，上方狀態變成「🟣 Sideload 模式」後，按「3. 開始 ADB Sideload 刷入 ROM」\n"
            "5. 若手機跳出簽名驗證警告（Signature verification failed），第三方 ROM 這是正常的，選 Yes / Install anyway\n"
            "6. 等進度條跑完；下方會顯示已用時間、剩餘時間與傳輸速度\n"
            "7. 刷完之後：\n"
            "    • 不刷 Root：按「5. 重啟進入系統」\n"
            "    • 要刷 Magisk / KernelSU：先按「4a. 重啟至 Recovery」切換到新系統所在的槽位，再選一次 Apply from ADB，然後按「4b」"
        )),
        (T("⏳ 進度怎麼看"), T(
            "• 傳輸的百分比是手機向電腦要資料的進度。有些機型會停在 47% 或 94% 很久，那是手機在驗證與安裝，不是當機\n"
            "• 看到 Total xfer: 1.00x 就是傳輸完成；最後以手機畫面的 Install completed 為準\n"
            "• 大型 ROM 通常需要數分鐘到十幾分鐘，速度受 USB 線與孔位影響很大\n"
            "• 最後一行出現 adb: failed to read command: Success 通常是正常結束"
        )),
        (T("🛠 常見問題"), T(
            "• 找不到裝置 / 一直停在 0%：手機沒有停在「Apply from ADB」畫面、USB 驅動沒裝好，或線材 / 孔位不良\n"
            "• 手機顯示 Installation aborted、Error 7：ROM 與機型不符，或版本比目前系統舊（被擋降級）\n"
            "• 卡住超過 10 分鐘沒有任何變化：看手機畫面，必要時按「⏹ 停止」，重新進入 Apply from ADB 再試\n"
            "• 刷完開機一直卡在 Logo：多半需要 Format Data 後重刷\n"
            "• 「payload.bin」不能單獨 Sideload，請選整個 ROM 的 .zip"
        )),
    ]


ROOT_SOURCES = [
    {
        "repo": "topjohnwu/Magisk",
        "name": "Magisk（官方 · topjohnwu）",
        "desc": "下載官方 Magisk APK，在 Recovery 的 Apply from ADB 狀態直接 Sideload 刷入（最通用）",
        "mode": "recovery",
    },
    {
        "repo": "topjohnwu/Magisk",
        "name": "Magisk Manager App（官方 · 安裝到手機）",
        "desc": "下載官方 Magisk APK，直接用 ADB 安裝到手機系統（已經有 Magisk Root 要更新 App、或修補 boot 用）",
        "mode": "system",
    },
    {
        "repo": "tiann/KernelSU",
        "name": "KernelSU Manager（tiann）",
        "desc": "只有 Manager App，在系統中用 ADB 安裝；Root 本身需要先刷入對應的 KernelSU 核心或修補後的 boot",
        "mode": "system",
    },
    {
        "repo": "KernelSU-Next/KernelSU-Next",
        "name": "KernelSU Next Manager",
        "desc": "KernelSU 的分支（支援更多核心）；只有 Manager App，在系統中用 ADB 安裝，Root 需要先刷入對應的核心或修補後的 boot",
        "mode": "system",
    },
    {
        "repo": "bmax121/APatch",
        "name": "APatch Manager（bmax121）",
        "desc": "只有 Manager App，在系統中用 ADB 安裝；Root 本身需要先用它修補 boot 再刷入",
        "mode": "system",
    },
]


SPLIT_APK_EXTS = (".xapk", ".apks", ".apkm")
APK_EXTS = (".apk",) + SPLIT_APK_EXTS


def is_split_package(path):
    return path.lower().endswith(SPLIT_APK_EXTS)


def install_split_package(app, path, flags=(), log=None):
    """安裝 .xapk／.apks／.apkm：解出裡面所有 APK 用 adb install-multiple 一次裝好；
    XAPK 附的 OBB 資料檔會推到手機的 Android/obb。回傳 (成功與否, 輸出文字)。"""
    log = log or app.tlog
    tmp = tempfile.mkdtemp(prefix="flasher_xapk_")
    try:
        try:
            zf = zipfile.ZipFile(path)
        except zipfile.BadZipFile:
            log_exc(logging.DEBUG)
            return False, T("不是有效的安裝包（不是 zip 格式）")
        with zf:
            names = zf.namelist()
            apk_names = [n for n in names if n.lower().endswith(".apk") and not n.endswith("/")]
            if not apk_names:
                if any(n.lower().endswith((".apk.enc", ".enc")) for n in names) or "info.json" in names and path.lower().endswith(".apkm"):
                    return False, T("這個 .apkm 有加密，請用 APKMirror Installer 安裝")
                return False, T("安裝包裡沒有 APK")
            # XAPK 的 manifest.json 會列出 OBB 要放的位置
            obbs = []
            if "manifest.json" in names:
                try:
                    man = json.loads(zf.read("manifest.json").decode("utf-8", "replace"))
                    for ex in man.get("expansions") or []:
                        f, dst = ex.get("file"), ex.get("install_path")
                        if f in names and dst:
                            obbs.append((f, dst))
                except Exception:
                    log_exc()
            if not obbs:
                obbs = [(n, n) for n in names if n.lower().endswith(".obb") and n.lower().startswith("android/obb/")]
            files = []
            for i, n in enumerate(apk_names):
                out = os.path.join(tmp, f"{i:02d}_" + re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(n)))
                with zf.open(n) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                files.append(out)
            log(T("📦 {n}：{c} 個 APK{o}", n=os.path.basename(path), c=len(files),
                  o=T("，{k} 個 OBB 資料檔", k=len(obbs)) if obbs else ""))
            if len(files) == 1:
                r = app.run_capture(app.adb("install", "-r", *flags, files[0]), timeout=900)
            else:
                r = app.run_capture(app.adb("install-multiple", "-r", *flags, *files), timeout=1200)
            out = app.proc_output(r)
            ok = r.returncode == 0 and "Success" in out
            if ok and obbs:
                for f, dst in obbs:
                    local = os.path.join(tmp, re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(f)))
                    with zf.open(f) as src, open(local, "wb") as d:
                        shutil.copyfileobj(src, d, 1 << 20)
                    remote = "/sdcard/" + dst.lstrip("/")
                    app.run_capture(app.adb("shell", "mkdir", "-p", posixpath.dirname(remote)), timeout=30)
                    pr = app.run_capture(app.adb("push", local, remote), timeout=1800)
                    log((T("📁 已放入 OBB：{p}", p=remote)) if pr.returncode == 0 else
                        T("⚠️ OBB 推送失敗：{p}", p=remote) + "\n" + app.proc_output(pr))
                    os.remove(local)
            return ok, out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------- payload.bin（含增量 OTA）
class PayloadError(Exception):
    pass


PAYLOAD_OP_NAMES = {
    0: "REPLACE", 1: "REPLACE_BZ", 2: "MOVE", 3: "BSDIFF", 4: "SOURCE_COPY", 5: "SOURCE_BSDIFF", 6: "ZERO",
    7: "DISCARD", 8: "REPLACE_XZ", 9: "PUFFDIFF", 10: "BROTLI_BSDIFF", 11: "ZUCCHINI", 12: "LZ4DIFF_BSDIFF",
    13: "LZ4DIFF_PUFFDIFF", 14: "REPLACE_ZSTD",
}
PAYLOAD_SUPPORTED_OPS = {0, 1, 4, 5, 6, 7, 8, 10}


def _pb_fields(b):
    """最簡單的 protobuf 解碼：逐一回傳 (欄位編號, 型別, 值)；型別 0 的值是整數，型別 2 是 bytes"""
    i, n = 0, len(b)

    def varint():
        nonlocal i
        r = s = 0
        while True:
            if i >= n:
                raise PayloadError(T("payload.bin 的 manifest 損壞"))
            x = b[i]
            i += 1
            r |= (x & 0x7F) << s
            if x < 0x80:
                return r
            s += 7

    while i < n:
        tag = varint()
        f, t = tag >> 3, tag & 7
        if t == 0:
            yield f, t, varint()
        elif t == 2:
            ln = varint()
            yield f, t, b[i:i + ln]
            i += ln
        elif t == 1:
            i += 8
        elif t == 5:
            i += 4
        else:
            raise PayloadError(T("payload.bin 的 manifest 損壞"))


def _pb_part_info(b):
    size, digest = 0, b""
    for f, t, v in _pb_fields(b):
        if f == 1 and t == 0:
            size = v
        elif f == 2 and t == 2:
            digest = bytes(v)
    return size, digest


def _pb_extent(b):
    s = n = 0
    for f, t, v in _pb_fields(b):
        if f == 1 and t == 0:
            s = v
        elif f == 2 and t == 0:
            n = v
    return s, n


def _pb_op(b):
    op = {"type": 0, "off": 0, "len": 0, "src": [], "dst": [], "src_len": 0, "dst_len": 0}
    for f, t, v in _pb_fields(b):
        if t == 0 and f in (1, 2, 3, 5, 7):
            op[{1: "type", 2: "off", 3: "len", 5: "src_len", 7: "dst_len"}[f]] = v
        elif t == 2 and f == 4:
            op["src"].append(_pb_extent(v))
        elif t == 2 and f == 6:
            op["dst"].append(_pb_extent(v))
    return op


def open_payload(path):
    """開啟 ROM zip（內含 payload.bin）或 payload.bin；回傳 (檔案物件, payload 起點, payload 大小)"""
    f = open(path, "rb")
    try:
        if f.read(4) == b"CrAU":
            return f, 0, os.path.getsize(path)
        try:
            zf = zipfile.ZipFile(f)
            info = zf.getinfo("payload.bin")
        except (zipfile.BadZipFile, KeyError):
            raise PayloadError(T("不是 ROM zip，也找不到 payload.bin（非 A/B 機型的 ROM 沒有 payload.bin）"))
        if info.compress_type != zipfile.ZIP_STORED:
            raise PayloadError(T("payload.bin 被壓縮過，無法直接讀取"))
        f.seek(info.header_offset)
        hdr = f.read(30)
        start = info.header_offset + 30 + int.from_bytes(hdr[26:28], "little") + int.from_bytes(hdr[28:30], "little")
        return f, start, info.file_size
    except Exception:
        f.close()
        raise


def parse_payload(f, base, length):
    """讀 payload 的 manifest，回傳 {"block": 區塊大小, "data": 資料起點, "parts": [...]}"""
    f.seek(base)
    head = f.read(24)
    if head[:4] != b"CrAU":
        raise PayloadError(T("不是 payload.bin（開頭不是 CrAU）"))
    ver = int.from_bytes(head[4:12], "big")
    msize = int.from_bytes(head[12:20], "big")
    sig = int.from_bytes(head[20:24], "big") if ver >= 2 else 0
    hsize = 24 if ver >= 2 else 20
    if msize <= 0 or hsize + msize > length:
        raise PayloadError(T("payload.bin 的 manifest 大小不正確，檔案可能損壞"))
    f.seek(base + hsize)
    manifest = f.read(msize)
    res = {"block": 4096, "data": base + hsize + msize + sig, "parts": []}
    for fld, t, v in _pb_fields(manifest):
        if fld == 3 and t == 0:
            res["block"] = v
        elif fld == 13 and t == 2:
            part = {"name": "", "size": 0, "hash": b"", "old_size": 0, "old_hash": b"", "ops": []}
            for g, u, w in _pb_fields(v):
                if g == 1 and u == 2:
                    part["name"] = bytes(w).decode("utf-8", "replace")
                elif g == 6 and u == 2:
                    part["old_size"], part["old_hash"] = _pb_part_info(w)
                elif g == 7 and u == 2:
                    part["size"], part["hash"] = _pb_part_info(w)
                elif g == 8 and u == 2:
                    part["ops"].append(_pb_op(w))
            part["incremental"] = any(o["type"] in (2, 3, 4, 5, 9, 10, 11, 12, 13) for o in part["ops"])
            part["unsupported"] = sorted({PAYLOAD_OP_NAMES.get(o["type"], str(o["type"]))
                                          for o in part["ops"] if o["type"] not in PAYLOAD_SUPPORTED_OPS})
            res["parts"].append(part)
    return res


def _offtin(b):
    x = int.from_bytes(b[:8], "little")
    return -(x & 0x7FFFFFFFFFFFFFFF) if x & (1 << 63) else x


_M7F = {}


def add_bytes(a, b):
    """兩段等長 bytes 逐位元組相加（mod 256），用大整數一次算完，不用逐位元組迴圈"""
    n = len(a)
    if n == 0:
        return b""
    if n not in _M7F:
        _M7F[n] = (int.from_bytes(b"\x7f" * n, "little"), int.from_bytes(b"\x80" * n, "little"))
    m7, m8 = _M7F[n]
    x, y = int.from_bytes(a, "little"), int.from_bytes(b, "little")
    return (((x & m7) + (y & m7)) ^ ((x ^ y) & m8)).to_bytes(n, "little")


def _bs_stream(kind, data):
    if kind == 0:
        return data
    if kind == 1:
        import bz2
        return bz2.decompress(data)
    if kind == 2:
        try:
            import brotli
        except ImportError:
            raise PayloadError(T("這個增量包用 Brotli 壓縮，缺少 brotli 模組"))
        return brotli.decompress(data)
    raise PayloadError(T("不支援的 bsdiff 壓縮方式 {k}", k=kind))


def bspatch(old, patch):
    """套用 bsdiff 修補檔（BSDIFF40 或 Android 的 BSDF2）"""
    if patch[:8] == b"BSDIFF40":
        kinds, hdr = (1, 1, 1), 8
    elif patch[:5] == b"BSDF2":
        kinds, hdr = (patch[5], patch[6], patch[7]), 8
    else:
        raise PayloadError(T("不是 bsdiff 修補檔"))
    clen, dlen, nsize = _offtin(patch[hdr:hdr + 8]), _offtin(patch[hdr + 8:hdr + 16]), _offtin(patch[hdr + 16:hdr + 24])
    p = hdr + 24
    ctrl = _bs_stream(kinds[0], patch[p:p + clen])
    diff = _bs_stream(kinds[1], patch[p + clen:p + clen + dlen])
    extra = _bs_stream(kinds[2], patch[p + clen + dlen:])
    new = bytearray()
    oldpos = ci = di = ei = 0
    olen = len(old)
    while len(new) < nsize:
        x, y, z = _offtin(ctrl[ci:ci + 8]), _offtin(ctrl[ci + 8:ci + 16]), _offtin(ctrl[ci + 16:ci + 24])
        ci += 24
        if x < 0 or y < 0 or len(new) + x + y > nsize:
            raise PayloadError(T("bsdiff 修補檔損壞"))
        if x:
            pre = max(0, min(x, -oldpos))
            lo, hi = max(oldpos, 0), min(oldpos + x, olen)
            mid = old[lo:hi] if hi > lo else b""
            src = b"\x00" * pre + mid + b"\x00" * (x - pre - len(mid))
            new += add_bytes(diff[di:di + x], src)
            di += x
        new += extra[ei:ei + y]
        ei += y
        oldpos += x + z
    return bytes(new)


def payload_extract(path, part_name, out_path, old_path=None, progress=None):
    """從 payload 提取分割區；增量包要提供舊版鏡像（old_path）。完成後用 manifest 的 SHA-256 驗證。"""
    f, base, length = open_payload(path)
    try:
        pl = parse_payload(f, base, length)
        part = next((p for p in pl["parts"] if p["name"] == part_name), None)
        if part is None:
            raise PayloadError(T("payload 裡沒有 {p}", p=part_name))
        if part["unsupported"]:
            raise PayloadError(T("{p} 用到目前不支援的增量格式：{k}", p=part_name, k="、".join(part["unsupported"])))
        bs = pl["block"]
        old = None
        if part["incremental"]:
            if not old_path:
                raise PayloadError(T("{p} 是增量更新，需要目前手機上的舊版 {p}.img", p=part_name))
            with open(old_path, "rb") as of:
                old = of.read(part["old_size"]) if part["old_size"] else of.read()
            if part["old_hash"] and hashlib.sha256(old).digest() != part["old_hash"]:
                raise PayloadError(T("舊版 {p}.img 跟這個增量包要求的版本不同（SHA-256 不符），請改用更新前手機上的 {p}", p=part_name))
        total = sum(n for o in part["ops"] for _s, n in o["dst"]) * bs
        done = 0
        with open(out_path, "wb") as out:
            for op in part["ops"]:
                t = op["type"]
                dst_bytes = sum(n for _s, n in op["dst"]) * bs
                if t in (6, 7):
                    data = b"\x00" * dst_bytes
                elif t == 4:
                    data = b"".join(old[s * bs:(s + n) * bs] for s, n in op["src"])
                else:
                    f.seek(pl["data"] + op["off"])
                    blob = f.read(op["len"])
                    if len(blob) != op["len"]:
                        raise PayloadError(T("payload.bin 不完整"))
                    if t == 0:
                        data = blob
                    elif t == 1:
                        import bz2
                        data = bz2.decompress(blob)
                    elif t == 8:
                        import lzma
                        data = lzma.decompress(blob)
                    else:  # 5 / 10：bsdiff
                        src = b"".join(old[s * bs:(s + n) * bs] for s, n in op["src"])
                        if op["src_len"]:
                            src = src[:op["src_len"]]
                        data = bspatch(src, blob)
                pos = 0
                for s, n in op["dst"]:
                    chunk = data[pos:pos + n * bs]
                    out.seek(s * bs)
                    out.write(chunk)
                    pos += n * bs
                done += dst_bytes
                if progress:
                    progress(done, total)
            if part["size"]:
                out.truncate(part["size"])
        if part["hash"]:
            if file_sha256(out_path) != part["hash"].hex():
                raise PayloadError(T("提取出的 {p}.img 驗證失敗（SHA-256 不符）", p=part_name))
        return part
    finally:
        f.close()


# ---------------------------------------------------------------------- 安裝包資訊（安裝前顯示 App 名稱與版本）
def _axml_manifest(data):
    """讀 APK 裡二進位格式的 AndroidManifest.xml，取出 package、versionName、versionCode、label（文字才有）"""
    import struct
    res = {}
    if len(data) < 8 or struct.unpack_from("<H", data, 0)[0] != 0x0003:
        return res
    strings = []
    pos = 8
    first = True
    while pos + 8 <= len(data):
        ctype, hsize, csize = struct.unpack_from("<HHI", data, pos)
        if csize < 8:
            break
        if ctype == 0x0001:  # 字串池
            count, _sty, flags, sstart = struct.unpack_from("<IIII", data, pos + 8)
            utf8 = flags & 0x100
            offs = struct.unpack_from(f"<{count}I", data, pos + 28)
            base = pos + sstart
            for o in offs:
                p = base + o
                try:
                    if utf8:
                        n = data[p]
                        p += 2 if n & 0x80 else 1
                        n2 = data[p]
                        if n2 & 0x80:
                            n2 = ((n2 & 0x7F) << 8) | data[p + 1]
                            p += 2
                        else:
                            p += 1
                        strings.append(data[p:p + n2].decode("utf-8", "replace"))
                    else:
                        n = struct.unpack_from("<H", data, p)[0]
                        p += 2
                        if n & 0x8000:
                            n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, p)[0]
                            p += 2
                        strings.append(data[p:p + n * 2].decode("utf-16-le", "replace"))
                except Exception:
                    log_exc()
                    strings.append("")
        elif ctype == 0x0102:  # 元素開始
            name_i = struct.unpack_from("<i", data, pos + 20)[0]
            tag = strings[name_i] if 0 <= name_i < len(strings) else ""
            astart, asize, acount = struct.unpack_from("<HHH", data, pos + 24)
            ap = pos + 16 + astart
            for k in range(acount):
                a = ap + k * asize
                _ns, an, raw, _sz, _r0, dtype, dval = struct.unpack_from("<iiiHBBi", data, a)
                key = strings[an] if 0 <= an < len(strings) else ""
                if dtype == 0x03:
                    val = strings[dval] if 0 <= dval < len(strings) else ""
                elif raw >= 0 and raw < len(strings):
                    val = strings[raw]
                else:
                    val = dval
                if tag == "manifest" and key in ("package", "versionName", "versionCode"):
                    res[key] = val
                if tag == "application" and key == "label" and isinstance(val, str):
                    res["label"] = val
            if tag == "application":
                break
        if first:
            first = False
        pos += csize
    return res


def package_info(path):
    """APK／XAPK／APKS 的套件名稱、版本、名稱；讀不到回傳空 dict"""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if "manifest.json" in names:  # XAPK
                m = json.loads(z.read("manifest.json").decode("utf-8", "replace"))
                return {"package": m.get("package_name", ""), "versionName": m.get("version_name", ""),
                        "versionCode": m.get("version_code", ""), "label": m.get("name", "")}
            for meta in ("meta.sai_v2.json", "meta.sai_v1.json", "info.json"):  # APKS（SAI）／APKM
                if meta in names:
                    m = json.loads(z.read(meta).decode("utf-8", "replace"))
                    return {"package": m.get("package", m.get("pname", "")), "versionName": m.get("version_name", m.get("versionName", m.get("release_version", ""))),
                            "versionCode": m.get("version_code", m.get("versionCode", "")), "label": m.get("label", m.get("app_name", ""))}
            if "AndroidManifest.xml" in names:
                return _axml_manifest(z.read("AndroidManifest.xml"))
            base = next((n for n in names if n.lower() in ("base.apk",) or n.lower().endswith("/base.apk")), None)
            if base:
                import io as _io
                with zipfile.ZipFile(_io.BytesIO(z.read(base))) as b:
                    return _axml_manifest(b.read("AndroidManifest.xml"))
    except Exception:
        log_exc()
    return {}


def pick_release_apks(assets):
    """從 GitHub release 的檔案中挑出可安裝的 APK（排除 debug / stub），release 版優先"""
    apks = [a for a in assets if a.get("name", "").lower().endswith(".apk")]
    clean = [a for a in apks if not re.search(r"debug|stub|test", a["name"], re.I)] or apks
    clean.sort(key=lambda a: (0 if re.search(r"release", a["name"], re.I) else 1, len(a["name"])))
    return clean


def ask_text(parent, title, prompt, initial=""):
    """小型文字輸入對話框；取消回傳 None"""
    dlg = ctk.CTkInputDialog(title=title, text=prompt)
    if initial:
        try:
            dlg.after(200, lambda: (dlg._entry.delete(0, "end"), dlg._entry.insert(0, initial)))
        except Exception:
            log_exc()
    return dlg.get_input()


def find_mi_unlock(extra_dirs=()):
    """找小米官方 Mi Unlock 工具（miflash_unlock.exe）；回傳路徑或 None"""
    names = ("miflash_unlock.exe", "MiUnlockTool.exe")
    roots = [*extra_dirs, get_exe_dir(), os.path.join(get_exe_dir(), "miflash_unlock")]
    home = os.path.expanduser("~")
    roots += [os.path.join(home, "Downloads"), os.path.join(home, "Desktop"), "C:\\miflash_unlock", "C:\\Program Files\\Xiaomi", "C:\\Program Files (x86)\\Xiaomi"]
    for r in roots:
        if not r or not os.path.isdir(r):
            continue
        for n in names:
            f = os.path.join(r, n)
            if os.path.isfile(f):
                return f
        try:  # 解壓後常多一層資料夾，例如 miflash_unlock-en-7.x/miflash_unlock/
            for d in sorted(os.listdir(r)):
                if d.lower().startswith(("miflash_unlock", "mi_unlock", "miunlock")):
                    sub = os.path.join(r, d)
                    for base, _dirs, files in os.walk(sub):
                        for n in names:
                            if n in files:
                                return os.path.join(base, n)
                        if base[len(sub):].count(os.sep) >= 2:
                            break
        except OSError:
            log_exc(logging.DEBUG)
    return None


class XiaomiUnlockAssistant(ctk.CTkToplevel):
    """小米 / Redmi / POCO 解鎖助手：帶你走完官方 Mi Unlock 流程（帳號與等待期由小米伺服器控管）"""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title(T("小米 / Redmi / POCO 解鎖助手"))
        self.geometry("640x640")
        self.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(self, text=T("小米的 Bootloader 解鎖由小米官方伺服器審核：要綁定小米帳號、等待小米規定的時間，再用官方 Mi Unlock 工具解鎖。本程式幫你準備好每一步，但解鎖本身由官方工具完成。"),
                     justify="left", anchor="w", wraplength=600, text_color=C_MUTED).grid(row=0, column=0, padx=18, pady=(14, 6), sticky="w")
        steps = [
            ("1", T("在手機綁定小米帳號"), T("設定 → 關於手機 → 連點「版本號碼」開啟開發人員選項 → 開發人員選項 → 「Mi Unlock 狀態」→ 綁定帳號與裝置（需插 SIM 卡並開啟行動數據；小米可能要求等待一段時間）。"), None),
            ("2", T("下載官方 Mi Unlock 工具"), T("只從小米官方頁面下載（miflash_unlock），解壓縮到任意資料夾。不要用不明來源的「解鎖工具」。"), (T("🌐 開啟官方解鎖頁面"), self.open_official)),
            ("3", T("選擇 Mi Unlock 的位置"), "", (T("📁 選擇 miflash_unlock.exe"), self.pick_tool)),
            ("4", T("手機重啟到 Fastboot"), T("手機要在系統中並已開啟 USB 偵錯；也可以自己關機後按 電源鍵 + 音量減。"), (T("🔄 重啟到 Fastboot"), self.to_fastboot)),
            ("5", T("啟動 Mi Unlock 完成解鎖"), T("在官方工具登入「同一個」小米帳號，依畫面指示解鎖（會清除手機所有資料）。"), (T("🚀 啟動 Mi Unlock"), self.launch)),
            ("6", T("確認解鎖結果"), "", (T("✅ 檢查解鎖狀態"), self.check)),
        ]
        self.tool_label = None
        r = 1
        for num, title, desc, btn in steps:
            box = ctk.CTkFrame(self)
            box.grid(row=r, column=0, padx=14, pady=4, sticky="ew")
            box.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(box, text=f"{num}. {title}", font=ctk.CTkFont(weight="bold"), anchor="w").grid(row=0, column=0, padx=10, pady=(6, 0), sticky="w")
            if desc:
                ctk.CTkLabel(box, text=desc, justify="left", anchor="w", wraplength=395, text_color=C_MUTED).grid(row=1, column=0, padx=10, pady=(0, 6), sticky="w")
            if num == "3":
                self.tool_label = ctk.CTkLabel(box, text="", justify="left", anchor="w", wraplength=395, text_color=C_MUTED)
                self.tool_label.grid(row=1, column=0, padx=10, pady=(0, 6), sticky="w")
            if num == "6":
                self.result_label = ctk.CTkLabel(box, text="", justify="left", anchor="w", wraplength=395)
                self.result_label.grid(row=1, column=0, padx=10, pady=(0, 6), sticky="w")
            if btn:
                ctk.CTkButton(box, text=btn[0], width=170, command=btn[1]).grid(row=0, column=1, rowspan=2, padx=10, pady=6)
            r += 1
        self.refresh_tool()
        self.transient(app)
        self.after(150, self.lift)

    def refresh_tool(self):
        saved = self.app.settings.get("mi_unlock_path") or ""
        if not (saved and os.path.isfile(saved)):
            saved = find_mi_unlock() or ""
            if saved:
                self.app.settings["mi_unlock_path"] = saved
        self.tool_path = saved
        self.tool_label.configure(text=saved if saved else T("還沒找到。下載並解壓縮後，按右邊按鈕選擇 miflash_unlock.exe。"))

    def open_official(self):
        webbrowser.open(self.app.XIAOMI_UNLOCK_URL)

    def pick_tool(self):
        f = filedialog.askopenfilename(parent=self, title=T("選擇 miflash_unlock.exe"),
                                       filetypes=[("Mi Unlock", "*.exe"), ("All", "*.*")], initialdir=os.path.expanduser("~"))
        if f:
            self.app.settings["mi_unlock_path"] = f
            self.app.save_settings()
            self.refresh_tool()

    def to_fastboot(self):
        app = self.app
        if app.dev_mode == "fastboot":
            messagebox.showinfo(T("小米解鎖助手"), T("手機已經在 Fastboot 模式。"), parent=self)
            return
        if app.dev_mode != "adb":
            messagebox.showwarning(T("小米解鎖助手"), T("手機不在系統（ADB）模式。請先開機進系統並開啟 USB 偵錯，或自己進入 Fastboot（關機後按 電源鍵 + 音量減）。"), parent=self)
            return
        app.run_command_async(app.adb("reboot", "bootloader"), T("已送出重啟到 Bootloader 指令，畫面出現 FASTBOOT 圖示後再進行下一步。"))

    def launch(self):
        if not IS_WIN:
            messagebox.showinfo(T("小米解鎖助手"), T("Mi Unlock 是 Windows 程式，請在 Windows 電腦上執行。"), parent=self)
            return
        if not (self.tool_path and os.path.isfile(self.tool_path)):
            messagebox.showwarning(T("小米解鎖助手"), T("請先完成步驟 3：選擇 miflash_unlock.exe。"), parent=self)
            return
        if self.app.dev_mode != "fastboot" and not messagebox.askyesno(
            T("小米解鎖助手"), T("目前沒偵測到手機在 Fastboot 模式，Mi Unlock 會顯示「未連接設備」。仍要啟動嗎？"), parent=self
        ):
            return
        try:
            subprocess.Popen([self.tool_path], cwd=os.path.dirname(self.tool_path))
            self.app.log(T("🚀 已啟動小米官方 Mi Unlock：{p}", p=self.tool_path))
        except Exception as e:
            log_exc()
            messagebox.showerror(T("小米解鎖助手"), T("無法啟動：{e}", e=e), parent=self)

    def check(self):
        app = self.app
        self.result_label.configure(text=T("檢查中..."))

        def task():
            mode, _ = app.detect_device()
            text = T("沒有偵測到手機，請確認連線與驅動。")
            if mode == "fastboot":
                app.dev_mode = "fastboot"
                r = app.run_capture(app.fastboot("getvar", "unlocked"), timeout=20)
                out = app.proc_output(r) or ""
                if re.search(r"unlocked:\s*yes", out, re.I):
                    text = T("🎉 Bootloader 已解鎖。")
                elif re.search(r"unlocked:\s*no", out, re.I):
                    text = T("🔒 Bootloader 仍然上鎖（還沒完成解鎖，或在等待期內）。")
                else:
                    text = T("讀不到解鎖狀態：{o}", o=out[-80:])
            elif mode == "adb":
                text = T("手機在系統中，請先重啟到 Fastboot 再檢查（步驟 4）。")
            self.app.ui(lambda: self.result_label.configure(text=text))
            self.app.ui(self.app.refresh_device_info)

        threading.Thread(target=task, daemon=True).start()


class ChoiceDialog(ctk.CTkToplevel):
    """單選對話框：選項各有一行說明；回傳選到的索引，取消回傳 None"""

    def __init__(self, parent, title, text, options):
        super().__init__(parent)
        self.title(title)
        self.result = None
        self.var = tk.IntVar(value=0)
        self.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(self, text=text, justify="left", anchor="w", wraplength=520).grid(
            row=0, column=0, padx=18, pady=(16, 6), sticky="w")
        for i, (name, desc) in enumerate(options):
            ctk.CTkRadioButton(self, text=name, variable=self.var, value=i,
                               font=ctk.CTkFont(weight="bold")).grid(row=1 + i * 2, column=0, padx=18, pady=(8, 0), sticky="w")
            ctk.CTkLabel(self, text=desc, justify="left", anchor="w", wraplength=500, text_color=C_MUTED).grid(
                row=2 + i * 2, column=0, padx=(44, 18), sticky="w")
        row = 1 + len(options) * 2
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=row, column=0, padx=18, pady=16, sticky="e")
        ctk.CTkButton(bar, text=T("取消"), width=80, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=self.destroy).pack(side="right", padx=(6, 0))
        ctk.CTkButton(bar, text=T("⬇️ 下載"), width=100, command=self.ok).pack(side="right")
        self.transient(parent)
        self.after(120, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
        except Exception:
            log_exc()

    def ok(self):
        self.result = self.var.get()
        self.destroy()


class ApkQueueWindow(ctk.CTkToplevel):
    """APK 安裝清單：先批次加入（多選檔案、整個資料夾、拖進視窗），再一個接一個安裝"""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title(T("批次安裝 APK"))
        w, h = 700, 560
        try:
            w, h = min(w, self.winfo_screenwidth() - 80), min(h, self.winfo_screenheight() - 120)
        except Exception:
            log_exc()
        self.geometry(f"{w}x{h}")
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self.items = []  # {"path","size","status","row","icon"}
        self.running = False
        self.stop_flag = False

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=0, column=0, padx=12, pady=(12, 4), sticky="ew")
        ctk.CTkButton(bar, text=T("➕ 加入 APK／XAPK"), width=150, command=self.pick_files,
                      fg_color="#10B981", hover_color="#059669").pack(side="left")
        ctk.CTkButton(bar, text=T("📁 加入資料夾"), width=110, command=self.pick_folder).pack(side="left", padx=6)
        ctk.CTkButton(bar, text=T("🧹 清空清單"), width=100, command=self.clear,
                      fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER).pack(side="left")
        self.btn_retry = ctk.CTkButton(bar, text=T("🔁 重試失敗的"), width=110, command=self.retry_failed,
                                       fg_color="#F59E0B", hover_color="#D97706")
        self.btn_retry.pack(side="left", padx=6)
        self.count_label = ctk.CTkLabel(bar, text="", text_color=C_MUTED)
        self.count_label.pack(side="right")

        self.list_frame = ctk.CTkScrollableFrame(self)
        self.list_frame.grid(row=1, column=0, padx=12, pady=4, sticky="nsew")
        self.list_frame.grid_columnconfigure(1, weight=1)
        self.empty_label = ctk.CTkLabel(
            self.list_frame, text_color=C_MUTED, justify="center",
            text=T("清單是空的\n按「➕ 加入 APK／XAPK」多選檔案，或把 APK／XAPK／APKS／資料夾拖進程式視窗"),
        )
        self.empty_label.grid(row=0, column=0, columnspan=4, pady=40)

        opts = ctk.CTkFrame(self, fg_color="transparent")
        opts.grid(row=2, column=0, padx=12, pady=(2, 0), sticky="ew")
        self.opt_d = ctk.CTkCheckBox(opts, text=T("允許降版安裝 (-d)"))
        self.opt_g = ctk.CTkCheckBox(opts, text=T("自動授予權限 (-g)"))
        self.opt_t = ctk.CTkCheckBox(opts, text=T("允許測試版 (-t)"))
        self.opt_v = ctk.CTkCheckBox(opts, text=T("暫時關閉安裝驗證"))
        for c in (self.opt_d, self.opt_g, self.opt_t, self.opt_v):
            c.pack(side="left", padx=(0, 14))

        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.grid(row=3, column=0, padx=12, pady=10, sticky="ew")
        foot.grid_columnconfigure(0, weight=1)
        self.status_label = ctk.CTkLabel(foot, text="", anchor="w", justify="left", text_color=C_MUTED)
        self.status_label.grid(row=0, column=0, sticky="w")
        self.btn_start = ctk.CTkButton(foot, text=T("▶ 開始安裝"), width=120, command=self.start,
                                       fg_color="#10B981", hover_color="#059669")
        self.btn_start.grid(row=0, column=1, padx=4)
        ctk.CTkButton(foot, text=T("關閉"), width=80, command=self.destroy,
                      fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER).grid(row=0, column=2)
        self.refresh_count()
        self.after(100, self.lift)
        self.after(150, self.register_drop)

    def register_drop(self):
        """這個視窗也能直接拖放：一個檔案一個檔案拖進來都會累加到清單"""
        if not getattr(self.app, "dnd_ok", False):
            return

        def reg(widget):
            try:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self.on_drop)
            except Exception:
                log_exc()
            for c in widget.winfo_children():
                if not isinstance(c, (ctk.CTkToplevel, tk.Toplevel, tk.Menu)):
                    reg(c)

        try:
            if self.winfo_exists():
                reg(self)
        except Exception:
            log_exc()

    def on_drop(self, event):
        try:
            paths = list(self.app.tk.splitlist(event.data))
        except Exception:
            log_exc()
            paths = [event.data]
        self.after(10, self.add_files, paths)
        return getattr(event, "action", "copy")

    # ---- 清單
    def pick_files(self):
        paths = filedialog.askopenfilenames(
            parent=self, initialdir=get_exe_dir(), title=T("選擇要安裝的 APK"),
            filetypes=[("APK / XAPK / APKS", "*.apk *.xapk *.apks *.apkm"), ("APK", "*.apk"), ("XAPK / APKS / APKM", "*.xapk *.apks *.apkm")]
        )
        self.add_files(list(paths))

    def pick_folder(self):
        d = filedialog.askdirectory(parent=self, initialdir=get_exe_dir(), title=T("選擇含有 APK 的資料夾"))
        if not d:
            return
        found = []
        for root, _dirs, files in os.walk(d):
            found += [os.path.join(root, f) for f in sorted(files) if f.lower().endswith(APK_EXTS)]
        if not found:
            messagebox.showinfo(T("批次安裝 APK"), T("這個資料夾裡沒有 .apk 檔案"), parent=self)
        self.add_files(found)

    def add_files(self, paths):
        have = {os.path.normcase(os.path.abspath(i["path"])) for i in self.items}
        for p in paths:
            if os.path.isdir(p):
                sub = []
                for root, _d, files in os.walk(p):
                    sub += [os.path.join(root, f) for f in sorted(files) if f.lower().endswith(APK_EXTS)]
                self.add_files(sub)
                continue
            if not p.lower().endswith(APK_EXTS) or not os.path.isfile(p):
                continue
            key = os.path.normcase(os.path.abspath(p))
            if key in have:
                continue
            have.add(key)
            self.items.append({"path": p, "size": os.path.getsize(p), "status": "wait", "meta": package_info(p)})
        self.rebuild()
        threading.Thread(target=self.check_installed_versions, daemon=True).start()

    def check_installed_versions(self):
        """查手機上已安裝的版本，標示「新安裝／升級／同版本／降版」"""
        app = self.app
        if app.dev_mode != "adb":
            return
        for it in list(self.items):
            pkg = (it.get("meta") or {}).get("package")
            if not pkg or "phone_ver" in it:
                continue
            try:
                out = app.run_capture(app.adb("shell", "dumpsys", "package", pkg), timeout=20).stdout or ""
            except Exception:
                log_exc()
                continue
            m = re.search(r"versionName=(\S+)", out)
            c = re.search(r"versionCode=(\d+)", out)
            it["phone_ver"] = (m.group(1) if m else "", int(c.group(1)) if c else 0) if "Package [" in out else None
        app.ui(self.rebuild)

    def describe(self, it):
        """清單第二行：App 名稱、版本，以及跟手機上已安裝版本的比較"""
        meta = it.get("meta") or {}
        if not meta.get("package"):
            return ""
        txt = (meta.get("label") or meta["package"]) + (f"  v{meta['versionName']}" if meta.get("versionName") else "")
        if meta.get("label"):
            txt += f"  ({meta['package']})"
        pv = it.get("phone_ver", "?")
        if pv is None:
            txt += "  · " + T("新安裝")
        elif pv != "?":
            try:
                new_code = int(meta.get("versionCode") or 0)
            except (TypeError, ValueError):
                log_exc(logging.DEBUG)
                new_code = 0
            if new_code and pv[1]:
                rel = T("升級") if new_code > pv[1] else T("同版本") if new_code == pv[1] else T("⚠️ 降版")
            else:
                rel = T("已安裝")
            txt += "  · " + T("手機上 v{v}，{r}", v=pv[0] or "?", r=rel)
        return txt

    def remove(self, item):
        if self.running:
            return
        if item in self.items:
            self.items.remove(item)
        self.rebuild()

    def clear(self):
        if self.running:
            return
        self.items.clear()
        self.rebuild()

    ICONS = {"wait": "⏳", "run": "⏬", "ok": "✅", "fail": "❌", "skip": "⏹"}

    def rebuild(self):
        for w in self.list_frame.winfo_children():
            if w is not self.empty_label:
                w.destroy()
        if not self.items:
            self.empty_label.grid(row=0, column=0, columnspan=4, pady=40)
        else:
            self.empty_label.grid_forget()
        for r, it in enumerate(self.items):
            it["icon"] = ctk.CTkLabel(self.list_frame, text=self.ICONS[it["status"]], width=26)
            it["icon"].grid(row=r, column=0, padx=(2, 4), pady=2)
            desc = self.describe(it)
            it["name"] = ctk.CTkLabel(self.list_frame, text=os.path.basename(it["path"]) + (("\n" + desc) if desc else ""),
                                      anchor="w", justify="left")
            it["name"].grid(row=r, column=1, sticky="ew", pady=2)
            it["info"] = ctk.CTkLabel(self.list_frame, text=f"{it['size'] / 1048576:.1f} MB", text_color=C_MUTED, width=170)
            it["info"].grid(row=r, column=2, padx=4)
            ctk.CTkButton(self.list_frame, text="✕", width=28, height=24, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                          command=lambda it=it: self.remove(it)).grid(row=r, column=3, padx=(0, 2))
        self.refresh_count()
        if hasattr(self, "list_frame") and getattr(self.app, "dnd_ok", False):
            self.after(50, self.register_drop)

    def refresh_count(self):
        n = len(self.items)
        total = sum(i["size"] for i in self.items) / 1048576
        self.count_label.configure(text=T("共 {n} 個 · {m:.1f} MB", n=n, m=total) if n else "")
        self.btn_start.configure(state="normal" if n and not self.running else "disabled")

    # ---- 安裝
    def start(self):
        if self.running:
            return
        if not self.app.require_mode(("adb",), T("安裝 APK")):
            return
        for it in self.items:
            if it["status"] != "ok":
                it["status"] = "wait"
        self.rebuild()
        self.running = True
        self.stop_flag = False
        self.tracker = ProgressTracker(sum(i["size"] for i in self.items))
        self.cur = None
        self.after(500, self._tick)
        self.btn_start.configure(text=T("⏹ 停止"), state="normal", command=self.stop,
                                 fg_color="#EF4444", hover_color="#DC2626")
        flags = []
        if self.opt_d.get():
            flags.append("-d")
        if self.opt_g.get():
            flags.append("-g")
        if self.opt_t.get():
            flags.append("-t")
        threading.Thread(target=self.worker, args=(flags,), daemon=True).start()

    def retry_failed(self):
        """只重新安裝失敗或被略過的項目（成功的不會重裝）"""
        if self.running:
            return
        if not any(it["status"] in ("fail", "skip") for it in self.items):
            messagebox.showinfo(T("批次安裝 APK"), T("沒有失敗的項目"), parent=self)
            return
        self.start()

    def stop(self):
        self.stop_flag = True
        self.btn_start.configure(state="disabled", text=T("停止中..."))

    def _tick(self):
        """安裝中每秒更新：整體已用時間、速度、剩餘時間，以及目前這個 APK 的已用時間"""
        if not self.running:
            return
        try:
            cur = self.cur
            if cur and cur[0].get("status") == "run":
                it, t0 = cur
                it["info"].configure(text=f"⏱ {fmt_duration(time.time() - t0)}", text_color=C_MUTED)
            self.status_label.configure(text=self.status_text + "\n" + self.tracker.line())
        except Exception:
            log_exc()
        self.after(1000, self._tick)

    status_text = ""

    def _set(self, it, status, info=None):
        def apply():
            it["status"] = status
            try:
                it["icon"].configure(text=self.ICONS[status])
                if info is not None:
                    it["info"].configure(text=info[:22], text_color=C_MUTED if status != "fail" else "#F87171")
            except Exception:
                log_exc()
        self.app.ui(apply)

    INSTALL_HINTS = {
        "VERIFICATION_FAILURE": "手機的安裝驗證擋下了這個 APK。小米 / Redmi：開發人員選項 → 開啟「USB 安裝」（需登入小米帳號）並關閉「MIUI/HyperOS 最佳化」；或勾選下方「暫時關閉安裝驗證」再試一次；也可能是 Play 安全防護，到 Play 商店關閉「掃描應用程式」。",
        "UPDATE_INCOMPATIBLE": "簽章與手機上已安裝的版本不同，需要先解除安裝舊版（資料會一併清除）。",
        "VERSION_DOWNGRADE": "手機上的版本比較新；勾選「允許降版安裝 (-d)」再試。",
        "TEST_ONLY": "這是測試版 APK；勾選「允許測試版 (-t)」再試。",
        "INSUFFICIENT_STORAGE": "手機儲存空間不足。",
        "NO_MATCHING_ABIS": "APK 的 CPU 架構與手機不符（例如只有 x86 版）。",
        "OLDER_SDK": "手機的 Android 版本太舊，裝不了這個 APK。",
        "USER_RESTRICTED": "手機的使用者限制禁止了安裝（小米請開啟「USB 安裝」）。",
    }

    def verifier_prepare(self):
        """暫時關閉 ADB 安裝驗證，回傳原本的設定值供還原"""
        app = self.app
        saved = {}
        for key in ("verifier_verify_adb_installs", "package_verifier_enable"):
            r = app.run_capture(app.adb("shell", "settings", "get", "global", key), timeout=15)
            saved[key] = (r.stdout or "").strip()
            app.run_capture(app.adb("shell", "settings", "put", "global", key, "0"), timeout=15)
        app.tlog(T("🛡️ 已暫時關閉安裝驗證（裝完會還原）"))
        return saved

    def verifier_restore(self, saved):
        app = self.app
        for key, val in saved.items():
            try:
                if val in ("", "null"):
                    app.run_capture(app.adb("shell", "settings", "delete", "global", key), timeout=15)
                else:
                    app.run_capture(app.adb("shell", "settings", "put", "global", key, val), timeout=15)
            except Exception:
                log_exc()
        app.tlog(T("🛡️ 已還原安裝驗證設定"))

    def worker(self, flags):
        app = self.app
        saved_verifier = None
        if self.opt_v.get():
            try:
                saved_verifier = self.verifier_prepare()
            except Exception as e:
                log_exc()
                app.tlog(T("⚠️ 無法關閉安裝驗證：{e}", e=e))
        todo = [it for it in self.items if it["status"] == "wait"]
        ok = fail = 0
        self.done_bytes = 0
        self.tracker = ProgressTracker(sum(i["size"] for i in todo))
        for i, it in enumerate(todo):
            if self.stop_flag:
                for rest in todo[i:]:
                    self._set(rest, "skip")
                break
            name = os.path.basename(it["path"])
            self._set(it, "run")
            t0 = time.time()
            self.cur = (it, t0)
            self.status_text = f"({i + 1}/{len(todo)}) {name}"
            app.tprogress(int(i * 100 / len(todo)), T("安裝 APK"), self.tracker)
            app.tlog(T("\n📥 安裝 {n} ...", n=name))
            try:
                if is_split_package(it["path"]):
                    good, out = install_split_package(app, it["path"], flags)
                else:
                    r = app.run_capture(app.adb("install", "-r", *flags, it["path"]), timeout=900)
                    out = app.proc_output(r)
                    good = r.returncode == 0 and "Success" in out
                app.tlog(out)
                dt = time.time() - t0
                self.done_bytes += it["size"]
                self.tracker.update(self.done_bytes)
                if good:
                    ok += 1
                    self._set(it, "ok", f"{fmt_duration(dt)} · {fmt_speed(it['size'] / max(dt, 0.001))}")
                else:
                    fail += 1
                    m = re.search(r"INSTALL_[A-Z_]+|Failure \[([^\]]+)\]", out or "")
                    self._set(it, "fail", (m.group(0) if m else T("失敗")).replace("INSTALL_FAILED_", ""))
                    for k, hint in self.INSTALL_HINTS.items():
                        if k in (out or ""):
                            app.tlog("💡 " + T(hint))
                            break
                app.tlog(T("⏱ 用時 {t}，平均速度 {s}", t=fmt_duration(dt), s=fmt_speed(it["size"] / max(dt, 0.001))))
            except Exception as e:
                log_exc()
                fail += 1
                app.tlog(T("❌ 安裝失敗：{e}", e=e))
                self._set(it, "fail", T("失敗"))
        if saved_verifier is not None:
            self.verifier_restore(saved_verifier)
        self.tracker.finish()
        app.tprogress(100, T("✅ 安裝完成"), self.tracker)
        app.tlog(T("📦 安裝完成：成功 {o} / 共 {n}　{line}", o=ok, n=ok + fail, line=self.tracker.line()))

        def done():
            self.running = False
            try:
                self.btn_start.configure(text=T("▶ 開始安裝"), command=self.start,
                                         fg_color="#10B981", hover_color="#059669")
                self.status_label.configure(text=T("完成：成功 {o}，失敗 {f}", o=ok, f=fail) + "\n" + self.tracker.line())
                self.refresh_count()
            except Exception:
                log_exc()
            if ok:
                app.refresh_packages()
        app.ui(done)


class _SerialApp:
    """把主程式的 adb / fastboot 指令綁定到某一支手機（多裝置同時操作用）"""

    def __init__(self, app, serial, log):
        self.app, self.serial, self.tlog = app, serial, log

    def adb(self, *args):
        return [self.app.get_tool_cmd("adb"), "-s", self.serial, *args]

    def fastboot(self, *args):
        return [self.app.get_tool_cmd("fastboot"), "-s", self.serial, *args]

    def run_capture(self, cmd, timeout=None):
        return self.app.run_capture(cmd, timeout=timeout)

    def proc_output(self, r):
        return self.app.proc_output(r)


class MultiDeviceWindow(ctk.CTkToplevel):
    """同時操作多支手機：勾選裝置後一起安裝 APK、刷入同一個鏡像、重新開機（每支手機各自一條執行緒並行）"""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title(T("多支手機同時操作"))
        self.geometry("760x520")
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self.rows = {}  # serial -> {"var","mode","status"}
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=0, column=0, padx=12, pady=(12, 4), sticky="ew")
        ctk.CTkButton(bar, text=T("🔄 重新偵測"), width=110, command=self.refresh).pack(side="left")
        ctk.CTkButton(bar, text=T("☑️ 全選"), width=80, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=lambda: [r["var"].set(True) for r in self.rows.values()]).pack(side="left", padx=6)
        self.hint = ctk.CTkLabel(bar, text="", text_color=C_MUTED)
        self.hint.pack(side="left", padx=8)
        self.list = ctk.CTkScrollableFrame(self)
        self.list.grid(row=1, column=0, padx=12, pady=4, sticky="nsew")
        self.list.grid_columnconfigure(2, weight=1)
        act = ctk.CTkFrame(self, fg_color="transparent")
        act.grid(row=2, column=0, padx=12, pady=(4, 12), sticky="ew")
        act.grid_columnconfigure((0, 1, 2), weight=1, uniform="m")
        ctk.CTkButton(act, text=T("📥 安裝 APK／XAPK 到勾選的手機"), command=self.install_apks,
                      fg_color="#10B981", hover_color="#059669").grid(row=0, column=0, padx=4, sticky="ew")
        ctk.CTkButton(act, text=T("⚡ 刷入鏡像到勾選的 Fastboot 手機"), command=self.flash_image,
                      fg_color="#DC2626", hover_color="#B91C1C").grid(row=0, column=1, padx=4, sticky="ew")
        ctk.CTkButton(act, text=T("🔁 勾選的手機重開到系統"), command=self.reboot_all,
                      fg_color="#475569", hover_color="#334155").grid(row=0, column=2, padx=4, sticky="ew")
        self.after(100, self.refresh)
        self.after(150, self.lift)

    def refresh(self):
        def task():
            found = []
            try:
                out = self.app.run_capture([self.app.get_tool_cmd("adb"), "devices", "-l"], timeout=20).stdout or ""
                for ln in out.splitlines()[1:]:
                    f = ln.split()
                    if len(f) >= 2 and f[1] in ("device", "recovery", "sideload", "unauthorized"):
                        model = next((x.split(":", 1)[1] for x in f if x.startswith("model:")), "")
                        found.append((f[0], f[1], model.replace("_", " ")))
            except Exception:
                log_exc()
            try:
                out = self.app.run_capture([self.app.get_tool_cmd("fastboot"), "devices"], timeout=20).stdout or ""
                for ln in out.splitlines():
                    f = ln.split()
                    if len(f) >= 2:
                        found.append((f[0], "fastboot", ""))
            except Exception:
                log_exc()
            self.app.ui(self.show, found)

        threading.Thread(target=task, daemon=True).start()

    def show(self, found):
        for w in self.list.winfo_children():
            w.destroy()
        old = {s: r["var"].get() for s, r in self.rows.items()}
        self.rows = {}
        if not found:
            ctk.CTkLabel(self.list, text=T("沒有偵測到手機"), text_color=C_MUTED).grid(row=0, column=0, pady=30)
        mode_txt = {"device": T("系統"), "recovery": "Recovery", "sideload": "Sideload", "fastboot": "Fastboot",
                    "unauthorized": T("未授權")}
        for i, (serial, mode, model) in enumerate(found):
            var = ctk.BooleanVar(value=old.get(serial, True))
            ctk.CTkCheckBox(self.list, text="", variable=var, width=24).grid(row=i, column=0, padx=4, pady=3)
            ctk.CTkLabel(self.list, text=f"{model or serial}", anchor="w", width=170).grid(row=i, column=1, sticky="w")
            ctk.CTkLabel(self.list, text=f"{serial} · {mode_txt.get(mode, mode)}", anchor="w", text_color=C_MUTED).grid(row=i, column=2, sticky="w")
            st = ctk.CTkLabel(self.list, text="", anchor="e", width=220)
            st.grid(row=i, column=3, padx=6, sticky="e")
            self.rows[serial] = {"var": var, "mode": mode, "status": st, "model": model or serial}
        self.hint.configure(text=T("偵測到 {n} 支", n=len(found)))

    def _targets(self, modes):
        t = [(s, r) for s, r in self.rows.items() if r["var"].get() and r["mode"] in modes]
        if not t:
            messagebox.showinfo(T("多支手機同時操作"), T("請先勾選符合模式的手機"), parent=self)
        return t

    def _status(self, row, text, color=None):
        self.app.ui(lambda: row["status"].configure(text=text, text_color=color or C_MUTED))

    def _run_parallel(self, targets, work, title):
        app = self.app

        def runner():
            threads, results = [], {}
            for serial, row in targets:
                def one(serial=serial, row=row):
                    log = lambda m, model=row["model"]: app.tlog(f"[{model}] {m}")
                    try:
                        results[serial] = work(_SerialApp(app, serial, log), row)
                    except Exception as e:
                        log_exc()
                        log(T("❌ {e}", e=e))
                        self._status(row, T("❌ 失敗"), "#EF4444")
                        results[serial] = False
                th = threading.Thread(target=one, daemon=True)
                th.start()
                threads.append(th)
            for th in threads:
                th.join()
            ok = sum(1 for v in results.values() if v)
            app.tlog(T("📱 {t}：成功 {o} / 共 {n} 支", t=title, o=ok, n=len(targets)))

        app.tlog(T("\n=== 📱 {t}（{n} 支手機同時進行）===", t=title, n=len(targets)))
        threading.Thread(target=runner, daemon=True).start()

    def install_apks(self):
        targets = self._targets(("device",))
        if not targets:
            return
        files = filedialog.askopenfilenames(parent=self, title=T("選擇要安裝的 APK"), initialdir=get_exe_dir(),
                                            filetypes=[("APK / XAPK / APKS", "*.apk *.xapk *.apks *.apkm")])
        if not files:
            return

        def work(sa, row):
            good = 0
            for k, f in enumerate(files):
                self._status(row, T("安裝中 {i}/{n}", i=k + 1, n=len(files)))
                if is_split_package(f):
                    ok, out = install_split_package(sa, f, log=sa.tlog)
                else:
                    r = sa.run_capture(sa.adb("install", "-r", f), timeout=900)
                    out = sa.proc_output(r)
                    ok = r.returncode == 0 and "Success" in out
                sa.tlog(("✅ " if ok else "❌ ") + os.path.basename(f) + ("" if ok else "：" + (out or "").strip()[-200:]))
                good += ok
            self._status(row, T("✅ {o}/{n} 個", o=good, n=len(files)) if good == len(files) else T("⚠️ {o}/{n} 個", o=good, n=len(files)),
                         "#10B981" if good == len(files) else "#F59E0B")
            return good == len(files)

        self._run_parallel(targets, work, T("安裝 APK"))

    def flash_image(self):
        targets = self._targets(("fastboot",))
        if not targets:
            return
        path = filedialog.askopenfilename(parent=self, title=T("選擇要刷入的鏡像"), initialdir=get_exe_dir(),
                                          filetypes=[("Image", "*.img"), ("All", "*.*")])
        if not path:
            return
        guess = os.path.splitext(os.path.basename(path))[0]
        part = (ask_text(self, T("刷入鏡像"), T("要刷到哪個分割區？"), guess) or "").strip()
        if not part:
            return
        names = "\n".join(f"  • {r['model']}" for _s, r in targets)
        if not messagebox.askyesno(T("刷入鏡像"), T("即將把 {f} 刷入以下 {n} 支手機的 {p}：\n\n{d}\n\n確定嗎？",
                                                   f=os.path.basename(path), n=len(targets), p=part, d=names), parent=self):
            return

        def work(sa, row):
            self._status(row, T("刷入中…"))
            r = sa.run_capture(sa.fastboot("flash", part, path), timeout=1800)
            out = sa.proc_output(r)
            ok = r.returncode == 0 and "FAILED" not in (out or "")
            sa.tlog(("✅ " if ok else "❌ ") + T("刷入 {p}", p=part) + ("" if ok else "：" + (out or "").strip()[-300:]))
            self._status(row, T("✅ 完成") if ok else T("❌ 失敗"), "#10B981" if ok else "#EF4444")
            return ok

        self._run_parallel(targets, work, T("刷入 {p}", p=part))

    def reboot_all(self):
        targets = self._targets(("device", "recovery", "sideload", "fastboot"))
        if not targets:
            return

        def work(sa, row):
            cmd = sa.fastboot("reboot") if row["mode"] == "fastboot" else sa.adb("reboot")
            r = sa.run_capture(cmd, timeout=60)
            self._status(row, T("🔁 已重開"))
            return r.returncode == 0

        self._run_parallel(targets, work, T("重新開機"))


class SideloadGuide(ctk.CTkToplevel):
    def __init__(self, app):
        super().__init__(app)
        self.title(T("Sideload 刷入 ROM 說明"))
        w, h = 760, 640
        try:
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            w, h = min(w, sw - 80), min(h, sh - 120)
        except Exception:
            log_exc()
        self.geometry(f"{w}x{h}")
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        box = ctk.CTkTextbox(self, wrap="word", font=ctk.CTkFont(size=14))
        box.grid(row=0, column=0, padx=12, pady=(12, 6), sticky="nsew")
        tb = box._textbox
        tb.tag_config("h", font=("", 16, "bold"), spacing1=12, spacing3=4)
        for title, body in sideload_guide_sections():
            tb.insert("end", title + "\n", "h")
            tb.insert("end", body + "\n")
        box.configure(state="disabled")
        ctk.CTkButton(self, text=T("關閉"), width=100, command=self.destroy).grid(row=1, column=0, pady=(0, 12))
        self.after(100, self.lift)


class LogcatWindow(ctk.CTkToplevel):
    LEVELS = ["V", "D", "I", "W", "E"]
    MAX_KEEP = 20000
    MAX_SHOW = 5000

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title(T("Logcat 檢視器") + f" — {app.dev_serial or ''}")
        self.geometry("980x620")
        self.lines = deque(maxlen=self.MAX_KEEP)
        self.q = queue.Queue()
        self.proc = None
        self.level = ctk.StringVar(value=T("I 資訊"))
        self.keyword = ctk.StringVar()
        self.autoscroll = ctk.BooleanVar(value=True)
        self.shown = 0

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=0, column=0, padx=10, pady=8, sticky="ew")
        bar.grid_columnconfigure(3, weight=1)
        self.level_names = [T("V 全部"), T("D 除錯"), T("I 資訊"), T("W 警告"), T("E 錯誤")]
        self.btn_start = ctk.CTkButton(bar, text=T("⏸ 暫停"), width=90, command=self.toggle)
        self.btn_start.grid(row=0, column=0, padx=(0, 4))
        ctk.CTkOptionMenu(bar, values=self.level_names, variable=self.level, width=110,
                          command=lambda _v: self.restart()).grid(row=0, column=1, padx=4)
        ctk.CTkCheckBox(bar, text=T("自動捲動"), variable=self.autoscroll, width=90).grid(row=0, column=2, padx=4)
        ent = ctk.CTkEntry(bar, placeholder_text=T("🔎 關鍵字篩選（例如套件名稱、錯誤訊息）"))
        ent.grid(row=0, column=3, padx=4, sticky="ew")
        ent.bind("<KeyRelease>", lambda _e: self.keyword.set(ent.get()) if ent.get() != self.keyword.get() else None)
        self.keyword.trace_add("write", lambda *_: self.after(250, self.rerender))
        ctk.CTkButton(bar, text=T("🧹 清空"), width=70, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=self.clear).grid(row=0, column=4, padx=4)
        ctk.CTkButton(bar, text=T("💾 儲存"), width=70, fg_color=C_GRAY_BTN, hover_color=C_GRAY_HOVER,
                      command=self.save).grid(row=0, column=5, padx=(4, 0))

        self.text = ctk.CTkTextbox(self, font=ctk.CTkFont(family="Consolas", size=12), wrap="none")
        self.text.grid(row=1, column=0, padx=10, pady=(0, 10), sticky="nsew")
        tb = self.text._textbox
        tb.tag_config("E", foreground="#F87171")
        tb.tag_config("F", foreground="#F87171")
        tb.tag_config("W", foreground="#FBBF24")
        self.apply_theme()

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.start()
        self.after(100, self.drain)

    def apply_theme(self):
        pass  # CTkTextbox 自動跟隨主題；顏色標籤在深淺色都看得清楚

    def level_code(self):
        try:
            return self.LEVELS[self.level_names.index(self.level.get())]
        except ValueError:
            log_exc(logging.DEBUG)
            return "I"

    def start(self):
        cmd = self.app.adb("logcat", "-v", "time", f"*:{self.level_code()}")
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                bufsize=0, **self.app.popen_kwargs(),
            )
        except Exception as e:
            log_exc()
            self.lines.append(f"[error] {e}")
            return
        self.btn_start.configure(text=T("⏸ 暫停"))
        proc = self.proc

        def reader():
            stream = io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace")
            for line in stream:
                self.q.put(line.rstrip("\r\n"))

        threading.Thread(target=reader, daemon=True).start()

    def stop(self):
        if self.proc is not None:
            self.app.kill_proc(self.proc)
            self.proc = None
        try:
            self.btn_start.configure(text=T("▶ 繼續"))
        except Exception:
            log_exc()

    def toggle(self):
        if self.proc is not None and self.proc.poll() is None:
            self.stop()
        else:
            self.start()

    def restart(self):
        self.stop()
        self.start()

    @staticmethod
    def line_level(line):
        m = re.match(r"^\S+\s+\S+\s+([VDIWEF])/", line)
        return m.group(1) if m else None

    def _insert(self, lines):
        tb = self.text._textbox
        for ln in lines:
            lvl = self.line_level(ln)
            tb.insert("end", ln + "\n", (lvl,) if lvl in ("E", "F", "W") else ())
        self.shown += len(lines)
        if self.shown > self.MAX_SHOW:
            extra = self.shown - self.MAX_SHOW
            tb.delete("1.0", f"{extra + 1}.0")
            self.shown = self.MAX_SHOW
        if self.autoscroll.get():
            tb.see("end")

    def matches(self, line):
        key = self.keyword.get().strip().lower()
        return not key or key in line.lower()

    def drain(self):
        if not self.winfo_exists():
            return
        batch = []
        try:
            for _ in range(2000):
                batch.append(self.q.get_nowait())
        except queue.Empty:
            pass
        if batch:
            self.lines.extend(batch)
            self._insert([ln for ln in batch if self.matches(ln)])
        self.after(150, self.drain)

    def rerender(self):
        self.text._textbox.delete("1.0", "end")
        self.shown = 0
        self._insert([ln for ln in self.lines if self.matches(ln)][-self.MAX_SHOW:])

    def clear(self):
        self.lines.clear()
        self.text._textbox.delete("1.0", "end")
        self.shown = 0

    def save(self):
        path = filedialog.asksaveasfilename(
            parent=self, initialdir=get_exe_dir(), initialfile=f"logcat_{timestamp()}.txt",
            defaultextension=".txt", filetypes=[("Text", "*.txt")],
        )
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(self.lines) + "\n")
            self.app.log(T("💾 Logcat 已儲存：{p}", p=path))

    def on_close(self):
        self.stop()
        self.app.logcat_win = None
        self.destroy()


HELP_TEXT = """
=== 命令列說明 ===
直接輸入任何指令後按 Enter 執行，輸出會即時顯示在日誌區。

  adb ... / fastboot ...      自動使用工具目錄裡的 adb / fastboot
  payload-dumper-go ...       使用已下載的 payload-dumper-go
  其他指令                     交給系統終端機執行 (Windows 為 cmd，可用 | > 等)

內建指令：
  help                        顯示本說明
  clear / cls                 清空日誌 (快捷鍵 Ctrl+L)
  cd <資料夾>                 切換命令列工作目錄 (只打 cd 顯示目前位置)
  tools                       顯示 adb / fastboot 實際路徑
  info                        顯示目前連線裝置的資訊
  history                     顯示最近 50 筆指令
  flash <分割區> <鏡像>       = fastboot flash，例如 flash init_boot magisk_patched.img
  sideload <zip>              = adb sideload，帶進度條
  savelog                     匯出日誌成 txt
  stop                        中斷所有執行中的程序 (也可按「停止」或 Ctrl+C)
  version / update            顯示目前版本 / 檢查 GitHub 上的新版
  rollback                    回到「檢查更新」之前的版本

小技巧：
  ↑ / ↓ 翻歷史指令 (會保存在 .flasher_history)，Esc 清空輸入框
  執行 adb shell 這類持續程序時，輸入的內容會送進該程序，可以連續下 shell 指令
  右側「⚡ 常用指令」可快速帶入，只會填入不會直接執行
  可以把 img / zip / apk 檔案直接拖進視窗，會自動填入對應欄位"""


def main():
    global LANG
    if "--selftest" in sys.argv:
        # 自動更新換檔前，先用新檔跑這個確認它能正常啟動（缺模組會在 import 時就失敗、傳回非 0）
        import socket, ssl, tkinter, zipfile, json, hashlib, sqlite3  # noqa: F401
        import customtkinter  # noqa: F401
        sys.exit(0)
    setup_error_log()
    settings = load_settings()
    LANG = "en" if settings.get("lang") == "en" else "zh"
    theme = settings.get("theme", "dark")
    ctk.set_appearance_mode({"light": "Light", "system": "System"}.get(theme, "Dark"))
    ctk.set_default_color_theme("blue")
    ctk.set_widget_scaling(FONT_SCALES.get(settings.get("font_size"), 1.0))
    app = FlasherApp(settings)
    try:  # 打包成 EXE 時的啟動畫面（PyInstaller --splash），主視窗建好就關掉
        import pyi_splash  # type: ignore
        if getattr(app, "_rest_built", True):
            app.after(200, pyi_splash.close)
        else:  # 主視窗畫出來就關掉啟動畫面（其他分頁接著在背景建）
            app._shown_cbs = getattr(app, "_shown_cbs", []) + [pyi_splash.close]
    except Exception:
        log_exc()
    app.mainloop()


HELP_TEXT_EN = """
=== Command line help ===
Type any command and press Enter. Output appears live in the log.

  adb ... / fastboot ...      Uses adb / fastboot from the tools folder
  payload-dumper-go ...       Uses the downloaded payload-dumper-go
  anything else               Runs in the system shell (cmd on Windows; | > work)

Built-in commands:
  help                        Show this help
  clear / cls                 Clear the log (Ctrl+L)
  cd <folder>                 Change the working folder (plain cd shows it)
  tools                       Show the real adb / fastboot paths
  info                        Show info about the connected device
  history                     Show the last 50 commands
  flash <partition> <image>   = fastboot flash, e.g. flash init_boot magisk_patched.img
  sideload <zip>              = adb sideload, with a progress bar
  savelog                     Export the log to a txt file
  stop                        Stop all running processes (or press Stop / Ctrl+C)
  version / update            Show the version / check GitHub for a new release
  rollback                    Go back to the version from before "Check for updates"

Tips:
  Up / Down browse history (saved in .flasher_history), Esc clears the input
  While adb shell is running, what you type is sent to it
  "⚡ Quick commands" only fills the input, it never runs anything by itself
  You can drag img / zip / apk files onto the window to fill the matching field"""

EN = {
    '指令面板': 'Command palette',
    '📤 匯出設定': '📤 Export settings',
    '📥 匯入設定': '📥 Import settings',
    '📱 安裝手機版 App 到這支手機': '📱 Install the mobile app on this phone',
    'Bootloader 已鎖定': 'Bootloader locked',
    '偵測到這支手機的 Bootloader 是「已鎖定」，{a}一定會失敗（fastboot 會回報 Flashing is not allowed in Lock State）。\n\n請先到「裝置工具 → 🔓 Bootloader 解鎖」解鎖（會清除所有資料）。\n\n如果你確定已經解鎖（有些機型會回報錯誤的狀態），可以按「是」繼續。': 'This phone\'s bootloader is reported as locked, so {a} will fail (fastboot replies "Flashing is not allowed in Lock State").\n\nUnlock it first under Device tools → 🔓 Bootloader unlock (this erases all data).\n\nIf you are sure it is already unlocked (some models report the wrong state), press Yes to continue.',
    '📥 已匯入 {n} 個設定檔': '📥 Imported {n} settings file(s)',
    '匯入設定': 'Import settings',
    '設定已匯入，要現在重新啟動程式嗎？': 'Settings imported. Restart the app now?',
    '🚀 一鍵完整刷機流程': '🚀 One-click full flash',
    '⚡ 刷入前置鏡像': '⚡ Flash pre-flash images',
    '📦 Sideload 刷入 ROM': '📦 Sideload ROM',
    '🔁 重新啟動到系統': '🔁 Reboot to system',
    '🔁 重新啟動到 Bootloader': '🔁 Reboot to bootloader',
    '🔁 重新啟動到 Recovery': '🔁 Reboot to recovery',
    '🔁 重新啟動到 Fastbootd': '🔁 Reboot to fastbootd',
    '🅰 切換到 A 槽': '🅰 Switch to slot A',
    '🅱 切換到 B 槽': '🅱 Switch to slot B',
    '🔀 切換到另一槽': '🔀 Switch to the other slot',
    '♻ 從備份還原': '♻ Restore from backup',
    '🎥 開始／停止錄影': '🎥 Start / stop recording',
    '📜 Logcat 系統日誌': '📜 Logcat',
    '📶 無線 ADB': '📶 Wireless ADB',
    '📷 QR code 配對': '📷 QR code pairing',
    '🔍 搜尋區網內的手機': '🔍 Find phones on the network',
    '📱 安裝手機版 App': '📱 Install mobile app',
    '⬇️ 下載 Magisk zip': '⬇️ Download Magisk zip',
    '⬇️ 下載 Root App 安裝到手機': '⬇️ Download root app to phone',
    '⬇️ 更新 ADB / Fastboot': '⬇️ Update ADB / Fastboot',
    '❓ 連不上？檢查步驟': '❓ Not detected? Checklist',
    '📦 App 管理：重新載入清單': '📦 App manager: reload list',
    '📐 調整視窗解析度': '📐 Window size',
    '🎨 切換主題': '🎨 Switch theme',
    '🧹 清空日誌': '🧹 Clear log',
    '⚡ 切到「刷機」分頁': '⚡ Go to the Flash tab',
    '🧰 切到「裝置工具」分頁': '🧰 Go to the Device tools tab',
    '📦 切到「App 管理」分頁': '📦 Go to the App manager tab',
    '輸入要做的事，例如 截圖、B 槽、recovery…': 'Type what you want to do, e.g. screenshot, slot b, recovery…',
    '把視窗大小、無線 IP 紀錄、App 名稱與分類、指令歷史、刷機紀錄打包成一個檔案，換電腦或重灌後可匯入': 'Pack window size, wireless IP history, app names and categories, command history and flash history into one file to import on another PC or after reinstalling',
    '從匯出的設定檔還原，完成後重新啟動程式': 'Restore from an exported settings file, then restart the app',
    '從 GitHub 下載最新的「刷機小幫手 手機版」APK，透過 USB／無線直接安裝到目前連線的手機': 'Download the latest FlasherTool mobile APK from GitHub and install it on the connected phone over USB / Wi-Fi',
    '修補 {p}': 'patch {p}',
    'ROM 檔案有問題': 'ROM file problem',
    '這個 ROM 檔案損毀或下載不完整，刷入一定會失敗，請重新下載：\n\n{f}': 'This ROM file is corrupted or incompletely downloaded, so flashing will fail. Please download it again:\n\n{f}',
    '匯出設定': 'Export settings',
    '📤 已匯出 {n} 個設定檔：{p}': '📤 Exported {n} settings file(s): {p}',
    '安裝手機版': 'Install mobile app',
    '請先讓手機開機進系統，並用 USB 或無線連上（狀態列顯示「系統 (ADB)」）。': 'Boot the phone into Android and connect it over USB or Wi-Fi first (the status bar shows "System (ADB)").',
    '❌ 匯入失敗：{e}': '❌ Import failed: {e}',
    '❌ 重新啟動失敗，請手動重開：{e}': '❌ Restart failed, please reopen the app: {e}',
    '❌ ROM 檔案損毀或下載不完整（不是有效的 zip），請重新下載': '❌ The ROM file is corrupted or incomplete (not a valid zip); please download it again',
    '❌ 無法讀取 ROM：{e}': '❌ Cannot read the ROM: {e}',
    '這個檔案裡沒有刷機小幫手的設定。': 'This file contains no FlasherTool settings.',
    '將以這個檔案覆蓋目前的設定：\n\n{f}\n\n完成後需要重新啟動程式，確定嗎？': 'The current settings will be replaced with:\n\n{f}\n\nThe app needs to restart afterwards. Continue?',
    '\n=== 安裝刷機小幫手手機版 ===': '\n=== Install FlasherTool mobile ===',
    '📥 下載 {n}（{s:.1f} MB）': '📥 Downloading {n} ({s:.1f} MB)',
    '📲 安裝到手機…（手機上如果跳出確認，請按允許）': '📲 Installing on the phone… (tap Allow if the phone asks)',
    '❌ GitHub 上還沒有手機版的 APK': '❌ No mobile APK on GitHub yet',
    '🎉 手機版已安裝，在手機的應用程式清單找「刷機小幫手」': '🎉 Mobile app installed; look for "刷機小幫手" in the app drawer',
    '❌ 手機上已有不同簽章的舊版（例如測試版），請先在手機上移除「刷機小幫手」再安裝': '❌ An older build with a different signature (e.g. a test build) is installed; uninstall "刷機小幫手" on the phone first',
    '下載手機版': 'Downloading mobile app',
    'Bootloader 還是鎖定狀態，不能刷入。請先到「裝置工具 → Bootloader 解鎖」解鎖（會清除所有資料）。': 'The bootloader is still locked, so flashing is refused. Unlock it under Device tools → Bootloader unlock (erases all data).',
    '手機沒有這個分割區：可能選錯了檔案、這支手機不是 A/B 機型，或 system/vendor 這類動態分割區要在 Fastbootd 模式刷（重新啟動 → Fastbootd）。': 'The phone has no such partition: the wrong file was picked, the phone is not A/B, or dynamic partitions like system/vendor must be flashed in fastbootd (Reboot → Fastbootd).',
    '分割區表讀不到：請確認是在 Bootloader（Fastboot）模式，換一條傳輸線或 USB 孔再試。': 'The partition table cannot be read: make sure the phone is in bootloader (fastboot) mode and try another cable or USB port.',
    '手機還沒允許這台電腦偵錯：請看手機螢幕，勾選「一律允許」後按「允許」；沒跳出來就把 USB 線拔掉重插。': 'The phone has not authorised this PC: check the phone screen, tick "Always allow" and tap Allow; if nothing appears, unplug and replug the cable.',
    '手機顯示離線：把 USB 線拔掉重插；還是不行就到手機「開發人員選項」撤銷 USB 偵錯授權後重新允許。': 'The device is offline: unplug and replug the cable; if that fails, revoke USB debugging authorisations in Developer options and allow again.',
    '找不到手機：確認 USB 線有接好、手機在正確的模式，Fastboot／Recovery 偵測不到多半是缺驅動（按狀態列的「❓ 連不上？」）。': 'No device found: check the cable and that the phone is in the right mode. Not detected in fastboot / recovery usually means a missing driver (press "❓ Not detected?" in the status bar).',
    '同時接了多支手機：請用狀態列的「📱 切換手機」選一支，或拔掉其他手機。': 'Several phones are connected: pick one with "📱 Switch phone" in the status bar, or unplug the others.',
    '鏡像檔格式或大小不對：可能下載不完整，或這個檔案不是給 fastboot 刷的（例如要 Sideload 的 zip）。': 'The image format or size is wrong: it may be incomplete, or it is not meant for fastboot (e.g. a zip meant for sideload).',
    '檔案超過手機一次可接收的大小：請更新 ADB／Fastboot（狀態列「⬇️ ADB」），新版會自動分段傳送。': 'The file exceeds what the phone accepts in one transfer: update ADB / Fastboot ("⬇️ ADB" in the status bar); newer versions split it automatically.',
    'ROM 簽章驗證失敗：官方 Recovery 只接受官方簽章的更新包，第三方 ROM 要先刷入第三方 Recovery。': 'ROM signature verification failed: the stock recovery only accepts officially signed packages; flash a custom recovery for custom ROMs.',
    'Sideload 連線中斷：確認手機停在 Recovery 的「Apply update from ADB」畫面，再重新開始。': 'Sideload connection lost: make sure the phone shows "Apply update from ADB" in recovery, then start again.',
    '權限不足：Windows 請重新安裝 USB 驅動；Linux 需要設定 udev 規則。': 'Insufficient permissions: reinstall the USB driver on Windows; set up udev rules on Linux.',
    '這支手機的 Bootloader 不支援這個指令：不同品牌指令不同（例如小米解鎖要用官方工具）。': 'This bootloader does not support the command; brands differ (e.g. Xiaomi unlocking needs the official tool).',
    'USB 傳輸失敗：換一條傳輸線、改插電腦背面的 USB 2.0 孔，避開 USB Hub 後再試。': 'USB transfer failed: try another cable and a USB 2.0 port on the back of the PC, without a hub.',
    '這支手機不是 A/B 機型，沒有 A／B 槽位可以切換。': 'This phone is not an A/B device, so there are no slots to switch.',
    '📷 QR code 配對（Android 11+）': '📷 Pair with QR code (Android 11+)',
    'QR code 配對': 'Pair with QR code',
    '不用 USB 線也不用打字：電腦顯示 QR code，手機在「無線偵錯 → 使用 QR code 配對裝置」掃描，自動配對並連線': 'No cable, no typing: the PC shows a QR code; scan it on the phone under Wireless debugging → Pair device with QR code to pair and connect automatically',
    '⏳ 等待手機掃描…': '⏳ Waiting for the phone to scan…',
    '📷 QR code 配對：等待手機掃描（{n}）…': '📷 QR pairing: waiting for the phone to scan ({n})…',
    '🔐 手機已掃描（{h}），配對中…': '🔐 Scanned by the phone ({h}), pairing…',
    '✅ 配對成功，正在連線…': '✅ Paired, connecting…',
    '✅ 配對成功，但沒找到連線埠號：請在「無線偵錯」主畫面看「IP 位址和通訊埠」，輸入到 IP 欄位後按連線。': '✅ Paired, but the connection port was not found. Check "IP address & port" on the Wireless debugging screen, enter it in the IP field and press Connect.',
    '找不到 QR code 元件，請改用「🔐 配對碼配對」。': 'The QR code component is missing; please use "🔐 Pair with code" instead.',
    '⏹ 已取消 QR code 配對': '⏹ QR code pairing cancelled',
    '❌ 3 分鐘內沒偵測到手機掃描。可能是網路擋了 mDNS（公司／訪客網路、AP 隔離），請改用「🔐 配對碼配對」。': '❌ No scan detected within 3 minutes. The network may block mDNS (office / guest network, AP isolation); use "🔐 Pair with code" instead.',
    '❌ QR code 配對逾時，沒偵測到手機': '❌ QR code pairing timed out; no phone detected',
    '❌ 配對失敗，請關閉視窗再試一次，或改用「🔐 配對碼配對」。': '❌ Pairing failed. Close the window and try again, or use "🔐 Pair with code".',
    '在手機：設定 → 開發人員選項 → 無線偵錯 → 「使用 QR code 配對裝置」，\n用手機掃描下面的 QR code（手機和電腦要在同一個 Wi-Fi）。': 'On the phone: Settings → Developer options → Wireless debugging → "Pair device with QR code",\nthen scan the QR code below (phone and PC must be on the same Wi-Fi).',
    '✅ 已連線 {h}': '✅ Connected to {h}',
    '用 IP 無線連線手機（跳到「裝置工具 → 無線 ADB」）': 'Connect the phone over Wi-Fi by IP (jumps to Device tools → Wireless ADB)',
    '🔍 自動搜尋區網內的手機': '🔍 Find phones on the local network',
    '無線連線中斷（手機螢幕關閉、Wi-Fi 短暫斷線）時，每 10 秒自動重新連線，直到按「⛔ 中斷」為止': 'When the wireless connection drops (screen off, brief Wi-Fi loss), reconnect every 10 seconds until you press "⛔ Disconnect"',
    '📶 找到 {n} 個可連線的位址，點一下就能連線': '📶 Found {n} address(es); click one to connect',
    '📶 無線': '📶 Wi-Fi',
    '用 mDNS 找出開著「無線偵錯」的手機，並掃描同網段開著 5555 埠的手機，找到後點一下就連線': 'Finds phones with Wireless debugging on (mDNS) and phones with port 5555 open on the same subnet; click one to connect',
    '斷線時自動重連': 'Reconnect automatically',
    '✅ 配對成功': '✅ Paired',
    '👉 請輸入「無線偵錯」主畫面上的「IP 位址和通訊埠」（跟配對用的埠號不同）來連線。': '👉 Enter the "IP address & port" from the main Wireless debugging screen (different from the pairing port) to connect.',
    '🔍 搜尋中…': '🔍 Searching…',
    '📶 區網內沒找到可連線的手機': '📶 No connectable phone found on the local network',
    '📶 無線連線 {h} 中斷，背景自動重連中…（按「⛔ 中斷」可停止）': '📶 Wireless connection {h} lost; reconnecting in the background… (press "⛔ Disconnect" to stop)',
    '📶 已重新連上 {h}': '📶 Reconnected to {h}',
    '點此配對': 'click to pair',
    '已開啟 5555 埠': 'port 5555 open',
    '無線偵錯（{n}）': 'Wireless debugging ({n})',
    '沒找到可連線的手機。請確認手機和電腦在同一個 Wi-Fi，並已開啟「無線偵錯」，或先用 USB 按「📡 用 USB 開啟無線並連線」。': 'No connectable phone found. Make sure the phone and PC are on the same Wi-Fi and Wireless debugging is on, or first use "📡 Enable wireless over USB and connect".',
    '等待配對（{n}）': 'waiting for pairing ({n})',
    '📶 無線 ADB（用 IP 連線）': '📶 Wireless ADB (connect by IP)',
    '輸入手機的 IP（可加 :埠號，沒寫預設 5555），按 Enter 或「連線」。下拉可選之前連過的 IP': 'Enter the phone IP (optionally :port, default 5555) and press Enter or Connect. The drop-down lists IPs used before',
    '用 adb connect 連到這個 IP（手機和電腦要在同一個 Wi-Fi）': 'Connect to this IP with adb connect (phone and PC must be on the same Wi-Fi)',
    '中斷這個 IP 的無線連線（欄位空白時中斷全部）': 'Disconnect this IP (disconnects all when the field is empty)',
    '📡 用 USB 開啟無線並連線': '📡 Enable wireless over USB and connect',
    '🔐 配對碼配對（Android 11+）': '🔐 Pair with code (Android 11+)',
    '配對碼配對': 'Pair with code',
    '在手機：設定 → 開發人員選項 → 無線偵錯 → 「使用配對碼配對裝置」\n\n請輸入彈窗上的「IP 位址和通訊埠」（例如 192.168.1.23:37155）：': 'On the phone: Settings → Developer options → Wireless debugging → "Pair device with pairing code"\n\nEnter the "IP address & port" shown in that dialog (e.g. 192.168.1.23:37155):',
    '請輸入手機上顯示的 6 位數配對碼：': 'Enter the 6-digit pairing code shown on the phone:',
    '🔗 連線': '🔗 Connect',
    '⛔ 中斷': '⛔ Disconnect',
    '手機先用 USB 連著（系統 ADB 模式）：自動抓手機 IP、開啟 5555 埠並連線，之後就能拔掉 USB 線': 'With the phone on USB (Android, ADB mode): reads its IP, opens port 5555 and connects; then you can unplug the cable',
    '不用 USB 線：在手機「開發人員選項 → 無線偵錯 → 使用配對碼配對裝置」，輸入畫面上的 IP:埠號與 6 位數配對碼': 'No cable needed: on the phone open Developer options → Wireless debugging → Pair device with pairing code, then enter the IP:port and 6-digit code',
    '開啟程式時自動重新連線上次的 IP': 'Reconnect to the last IP when the app starts',
    '✅ 已用無線連上 {h}': '✅ Connected wirelessly to {h}',
    '缺少 IP': 'IP missing',
    '請輸入手機的 IP，例如 192.168.1.23:5555': 'Enter the phone IP, e.g. 192.168.1.23:5555',
    '需要 USB 連線': 'USB connection needed',
    '請先用 USB 線連接手機，並開機到系統（狀態列顯示「系統 (ADB)」）再按一次。': 'Connect the phone with a USB cable and boot into Android (the status bar shows "System (ADB)"), then press again.',
    '已是無線連線': 'Already wireless',
    '目前已經是用無線連線（{s}）。': 'Already connected wirelessly ({s}).',
    '\n=== 用 USB 開啟無線 ADB ===': '\n=== Enable wireless ADB over USB ===',
    '📶 手機 Wi-Fi IP：{ip}': '📶 Phone Wi-Fi IP: {ip}',
    '格式不對': 'Wrong format',
    '配對要包含埠號，例如 192.168.1.23:37155（看手機配對畫面上的數字）。': 'Pairing needs the port too, e.g. 192.168.1.23:37155 (see the pairing dialog on the phone).',
    '📶 自動重新連線上次的無線 IP：{h}': '📶 Reconnecting to the last wireless IP: {h}',
    '❌ 無法連到 {h}。請確認：\n  1. 手機和電腦在同一個 Wi-Fi（不能一個用行動網路）\n  2. 手機已開啟「無線偵錯」，或先用 USB 按「📡 用 USB 開啟無線並連線」開啟 5555 埠\n  3. Android 11 以上的「無線偵錯」埠號每次會變，請看手機畫面上的 IP:埠號\n  4. 第一次連線要在手機上按「允許」；新手機可能要先「🔐 配對碼配對」': '❌ Could not connect to {h}. Check that:\n  1. Phone and PC are on the same Wi-Fi (not mobile data)\n  2. Wireless debugging is on, or open port 5555 first with "📡 Enable wireless over USB and connect"\n  3. On Android 11+ the wireless debugging port changes each time; use the IP:port shown on the phone\n  4. Tap "Allow" on the phone the first time; new phones may need "🔐 Pair with code" first',
    '❌ 抓不到手機的 Wi-Fi IP：請確認手機已連上 Wi-Fi（行動網路不行）。': '❌ Could not read the phone Wi-Fi IP. Make sure the phone is on Wi-Fi (mobile data will not work).',
    '❌ 配對失敗：配對碼約 1 分鐘就會失效，埠號也每次不同，請在手機上重新產生後再試。': '❌ Pairing failed. The code expires after about a minute and the port changes each time; generate a new one on the phone and try again.',
    '✅ 已中斷': '✅ Disconnected',
    '💡 現在可以拔掉 USB 線了；手機重開機後要重新用 USB 開啟一次（Android 11 以上也可用無線偵錯配對）。': '💡 You can unplug the USB cable now. After the phone reboots, enable it over USB again (or pair via Wireless debugging on Android 11+).',
    '輸入指令，例如 adb devices、fastboot getvar all（help 查看說明，↑↓ 翻歷史，Tab 補全）': 'Type a command, e.g. adb devices, fastboot getvar all (help for usage, ↑↓ history, Tab to complete)',
    '請依序檢查：\n\n1. 手機在系統畫面時：設定 → 關於手機 → 連點「版本號碼」7 次開啟開發人員選項，再到開發人員選項開啟「USB 偵錯」。\n2. 接上電腦後，手機會跳出「允許 USB 偵錯嗎？」，請勾選「一律允許」再按允許。\n3. 下拉通知列，把 USB 用途改成「檔案傳輸」，不要用「僅充電」。\n4. 換一條傳輸線（很多線只能充電），並改插電腦背面的 USB 孔，避開 USB Hub。\n5. 手機在 Fastboot／Recovery 模式卻偵測不到：多半是 Windows 缺驅動，按下面「檢查 USB 驅動」。\n6. 還是不行：按「匯出診斷報告」，把檔案傳給開發者。': 'Check these in order:\n\n1. With the phone booted: Settings → About phone → tap "Build number" 7 times to enable Developer options, then turn on "USB debugging" there.\n2. After plugging in, the phone asks "Allow USB debugging?". Tick "Always allow" and tap Allow.\n3. Pull down the notification shade and set USB to "File transfer", not "Charging only".\n4. Try another cable (many only charge) and a USB port on the back of the PC, not a hub.\n5. Phone in Fastboot / Recovery but not detected: usually a missing Windows driver. Use "Check USB driver" below.\n6. Still stuck: use "Export diagnostic report" and send the file to the developer.',
    '上下拖曳調整日誌區大小，雙擊可最大化／還原': 'Drag up or down to resize the log; double-click to maximize / restore',
    '偵測不到手機時的檢查步驟': 'What to check when the phone is not detected',
    '🧾 匯出診斷報告': '🧾 Export diagnostic report',
    '📂 開啟錯誤日誌': '📂 Open error log',
    '程式內部被略過或沒被抓到的錯誤都記在 logs/flasher_error.log，刷機失敗找原因時可以看這裡（匯出診斷報告也會附上）': 'Errors the app skipped over or did not catch are recorded in logs/flasher_error.log. Look here to find out why a flash failed (the diagnostic report includes it too)',
    '📂 錯誤日誌：{p}': '📂 Error log: {p}',
    '📂 目前沒有錯誤紀錄，日誌會寫在：{p}': '📂 No errors recorded yet. The log will be written to: {p}',
    '❌ 程式內部錯誤：{e}（詳細內容已記到錯誤日誌）': '❌ Internal error: {e} (details were written to the error log)',
    '輸入 adb / fastboot 指令…（Tab 補全）': 'adb / fastboot command… (Tab to complete)',
    '偵測不到手機？': 'Phone not detected?',
    '🛟 刷入前先自動備份原本的：{p}': '🛟 Backing up the current {p} before flashing',
    '❓ 連不上？': '❓ Not detected?',
    '把程式版本、系統、裝置資訊、偵測紀錄、刷機紀錄與日誌打包成 zip，回報問題時傳給開發者': 'Pack the app version, OS, device info, detection details, flash history and log into a zip to send to the developer',
    '匯出診斷報告': 'Export diagnostic report',
    '🧾 診斷報告已匯出：{p}': '🧾 Diagnostic report exported: {p}',
    '⏭️ 沒有 Root 權限，略過自動備份（要備份可先在 Magisk / KSU 允許 Shell 的 Root 請求）': '⏭️ No Root access, skipping the automatic backup (allow Shell root access in Magisk / KSU to enable it)',
    '⚠️ 自動備份失敗，繼續刷入：{e}': '⚠️ Automatic backup failed, continuing to flash: {e}',
    '執行日誌': 'Log',
    '🔌 檢查 USB 驅動': '🔌 Check USB driver',
    '🔄 重新偵測': '🔄 Detect again',
    '💡 Fastboot 模式讀不到分割區，無法自動備份；想先備份請改用「一鍵完整流程」從系統開始，或先到「裝置工具 → 分割區備份」。': '💡 Partitions cannot be read in Fastboot mode, so there is no automatic backup. To back up first, start the one-click flow from Android, or use Device tools → Partition backup.',
    '（實際 {w}×{h}）': ' (actual {w}×{h})',
    '刷機紀錄': 'Flash history',
    '✅ 成功': '✅ Success',
    '❌ 失敗': '❌ Failed',
    '❔ 未確認': '❔ Unconfirmed',
    '🗒 刷機紀錄': '🗒 Flash history',
    '切換槽位 → {l}': 'Switch slot → {l}',
    '刷入 Root / 附加元件': 'Flash Root / add-on',
    '還沒有紀錄。刷鏡像、Sideload、一鍵流程、解鎖、切槽位、還原備份都會自動記錄在這裡。': 'No records yet. Flashing images, sideloading, the one-click flow, unlocking, switching slots and restoring backups are all recorded here automatically.',
    '每次刷鏡像、Sideload、一鍵流程、解鎖、切槽位、還原的時間、機型、檔案與成功或失敗': 'Time, device, files and result of every image flash, sideload, one-click flow, unlock, slot switch and restore',
    '💽 預計需要 {n:.1f} MB，電腦剩餘 {f:.1f} GB': '💽 Needs about {n:.1f} MB; {f:.1f} GB free on this PC',
    '🎨 主題：深色': '🎨 Theme: dark',
    '🎨 主題：淺色': '🎨 Theme: light',
    '🎨 主題：跟隨 Windows 設定': '🎨 Theme: follow Windows',
    '電腦空間不足': 'Not enough disk space',
    '備份約需 {n:.1f} MB，但這台電腦的磁碟只剩 {f:.1f} MB。\n空間不夠會備份到一半失敗。\n\n仍要繼續嗎？': 'The backup needs about {n:.1f} MB, but only {f:.1f} MB is free on this PC.\nThe backup will fail partway if it runs out of space.\n\nContinue anyway?',
    '💡 可用：{c}': '💡 Options: {c}',
    '\u3000耗時 {s} 秒': '   took {s}s',
    '📂 開啟紀錄檔': '📂 Open log folder',
    '⏹ 已取消備份（電腦空間不足）': '⏹ Backup cancelled (not enough disk space)',
    '同時接了多支手機：選擇要操作哪一支': 'Several phones connected: choose which one to work with',
    '📱 改為操作：{s}': '📱 Now working with: {s}',
    '未知機型': 'Unknown model',
    '目標裝置：{n}\u3000序號：{s}': 'Target device: {n}   Serial: {s}',
    '電量偏低': 'Low battery',
    '手機電量只剩 {p}%。\n{a}途中沒電可能讓手機無法開機（變磚），建議先充到 50% 以上。\n\n仍要繼續嗎？': 'The phone battery is only {p}%.\nRunning out of power during {a} can leave the phone unable to boot (bricked). Charge it to 50% or more first.\n\nContinue anyway?',
    '📱 切換手機': '📱 Switch phone',
    '把勾選的分割區從手機讀出存到電腦（需 Root 開機進系統，或在 Recovery）': 'Read the checked partitions from the phone and save them on this PC (needs Root in system, or Recovery)',
    '把之前備份的分割區刷回手機目前的槽位（需 Fastboot 模式）': 'Flash a previous backup back to the current slot (needs Fastboot mode)',
    '開啟電腦上存放備份檔的資料夾': 'Open the folder with your backups on this PC',
    '把開機槽位設為 A，下次開機從 A 槽啟動（需 Fastboot 模式）': 'Set the active slot to A; the next boot uses slot A (needs Fastboot mode)',
    '把開機槽位設為 B，下次開機從 B 槽啟動（需 Fastboot 模式）': 'Set the active slot to B; the next boot uses slot B (needs Fastboot mode)',
    '切到目前沒在用的那個槽位，常用於刷壞後退回舊系統（需 Fastboot 模式）': 'Switch to the inactive slot, often used to fall back to the old system after a bad flash (needs Fastboot mode)',
    '重新開機進入 Android 系統（任何模式都可用）': 'Reboot into Android (works from any mode)',
    '重啟到 Bootloader（Fastboot 模式），刷鏡像、解鎖、切槽位用': 'Reboot to the bootloader (Fastboot mode) for flashing images, unlocking, switching slots',
    '重啟到 Recovery，Sideload 刷 ROM 或 Magisk 用': 'Reboot to Recovery for sideloading a ROM or Magisk',
    '重啟到 Fastbootd（使用者空間 Fastboot），刷 system / vendor 等動態分割區用': 'Reboot to fastbootd (userspace Fastboot) for flashing dynamic partitions like system / vendor',
    '擷取手機目前畫面存到電腦（需開機進系統）': 'Capture the phone screen to this PC (phone must be booted into Android)',
    '錄製手機畫面，再按一次停止並存到電腦（需開機進系統）': 'Record the phone screen; press again to stop and save it (phone must be booted into Android)',
    '開啟電腦上存放截圖與錄影的資料夾': 'Open the folder with screenshots and recordings',
    '即時查看手機系統日誌，可篩選、暫停、存檔（系統或 Recovery 模式）': 'View the phone system log live, with filter, pause and save (system or Recovery mode)',
    '列出 Fastboot 模式下偵測到的手機': 'List phones detected in Fastboot mode',
    '列出 ADB 偵測到的手機與 ADB 版本': 'List phones detected by ADB and the ADB version',
    '檢查 Windows 是否缺少手機的 USB 驅動，缺的話協助下載安裝': 'Check whether Windows is missing the phone USB driver and help install it',
    '重新掃描 USB 裝置，並嘗試從 Windows Update 自動找驅動': 'Rescan USB devices and try to find drivers through Windows Update',
    '安裝小米驅動，或選擇其他品牌的驅動資料夾手動安裝': 'Install the Xiaomi driver, or pick another brand driver folder to install',
    '解鎖 Bootloader：會清除手機所有資料（需 Fastboot 模式，會再次確認）': 'Unlock the bootloader: erases all data on the phone (needs Fastboot mode; asks again before starting)',
    '解鎖前要先在手機上開啟的設定與注意事項': 'Settings to enable on the phone and things to know before unlocking',
    '小米 / Redmi / POCO 官方解鎖流程的步驟說明與工具': 'Steps and tools for the official Xiaomi / Redmi / POCO unlock process',
    '📱 偵測到 {n} 支手機，目前操作：{s}。可按狀態列的「📱 切換手機」改選。': '📱 {n} phones detected, working with: {s}. Use "📱 Switch phone" in the status bar to change.',
    '（電量偏低）': ' (low battery)',
    'Sideload 刷入 ROM': 'sideloading the ROM',
    '❌ SHA-256 校驗不符，檔案可能損毀，已刪除，請重新下載': '❌ SHA-256 mismatch: the file may be corrupted. Deleted it; please download again',
    "自動拖曳合併資料夾的功能，在實機測試中會讓圖示從桌面消失"
    "（App 不會被移除安裝，捷徑通常會回到「往上滑的抽屜」裡），換了兩種不同的模擬拖曳方式結果都一樣，"
    "所以這個功能改成手動教學，不會再自動對手機操作：\n\n"
    "1. 在手機桌面找到：{n}\n"
    "   （如果有的圖示不在桌面上，先到抽屜把它拖到桌面）\n"
    "2. 長按其中一個圖示，拖到另一個圖示上方放開，手機就會自動建立資料夾\n"
    "3. 再把其他圖示依序拖進同一個資料夾\n"
    "4. 點開資料夾可以自行命名":
    "The automatic drag-to-merge-folder feature was found in real-device testing to make icons disappear "
    "from the home screen (the app itself is NOT uninstalled — the shortcut usually ends up back in the "
    "swipe-up app drawer). Two different simulated-drag techniques both had the same result, so this feature "
    "now only shows manual steps and no longer sends any drag commands to the phone:\n\n"
    "1. On the home screen, find: {n}\n"
    "   (If an icon isn't on the home screen, drag it there from the app drawer first)\n"
    "2. Long-press one icon and drop it onto another icon; the phone will create a folder automatically\n"
    "3. Drag the remaining icons into the same folder one by one\n"
    "4. Tap the folder to rename it",
    HELP_TEXT: HELP_TEXT_EN,
    "視窗 {w}×{h}": "Window {w}×{h}",
    "💡 如果桌面上沒有變化：可能是桌面程式沒有判定成「拖進資料夾」而只是移動了位置，請直接到手機桌面看圖示實際的新位置；如果位置也沒變，代表這支手機的桌面程式不接受模擬拖曳；如果圖示整個不見了，請到「往上滑的抽屜」找，App 不會被移除安裝。": "💡 If nothing changed on the home screen: the launcher may have just moved the icon instead of merging it into a folder — check the icon's actual new position on the phone; if that didn't change either, this launcher doesn't accept simulated drags; if an icon is completely gone, check the swipe-up app drawer — the app itself isn't uninstalled.",
    "Sideload 刷入 Magisk / KSU": "Sideload Magisk / KSU",
    "📦 已下載並填入「Magisk / KSU」欄位，但手機目前不在 Sideload 模式（目前狀態：{n}）。": "📦 Downloaded and filled into the \"Magisk / KSU\" field, but the phone isn't in Sideload mode right now (current state: {n}).",
    "已下載並填入「Magisk / KSU」欄位。\n\n手機目前在系統中，要先幫你重啟到 Recovery 嗎？\n進入 Recovery 後請手動選「Apply update → Apply from ADB」，再按「4b」刷入。": "Downloaded and filled into the \"Magisk / KSU\" field.\n\nThe phone is in the system now — reboot it to Recovery for you?\nOnce in Recovery, choose \"Apply update → Apply from ADB\" manually, then press \"4b\" to flash it.",
    "👉 請在手機 Recovery 選「Apply update → Apply from ADB」後，再按「4b」。": "👉 In Recovery, choose \"Apply update → Apply from ADB\", then press \"4b\".",
    "🟠 小米 / Redmi / POCO 解鎖助手": "🟠 Xiaomi / Redmi / POCO unlock assistant",
    "小米 / Redmi / POCO 解鎖助手": "Xiaomi / Redmi / POCO unlock assistant",
    "小米的 Bootloader 解鎖由小米官方伺服器審核：要綁定小米帳號、等待小米規定的時間，再用官方 Mi Unlock 工具解鎖。本程式幫你準備好每一步，但解鎖本身由官方工具完成。": "Xiaomi bootloader unlocking is approved by Xiaomi's servers: bind a Xiaomi account, wait the required time, then unlock with the official Mi Unlock tool. This tool prepares each step, but the unlock itself is done by the official tool.",
    "在手機綁定小米帳號": "Bind a Xiaomi account on the phone",
    "設定 → 關於手機 → 連點「版本號碼」開啟開發人員選項 → 開發人員選項 → 「Mi Unlock 狀態」→ 綁定帳號與裝置（需插 SIM 卡並開啟行動數據；小米可能要求等待一段時間）。": "Settings → About phone → tap \"Build number\" repeatedly to enable Developer options → Developer options → \"Mi Unlock status\" → bind the account and device (needs a SIM card and mobile data; Xiaomi may require a waiting period).",
    "下載官方 Mi Unlock 工具": "Download the official Mi Unlock tool",
    "只從小米官方頁面下載（miflash_unlock），解壓縮到任意資料夾。不要用不明來源的「解鎖工具」。": "Download it only from Xiaomi's official page (miflash_unlock) and extract it anywhere. Don't use \"unlock tools\" from unknown sources.",
    "🌐 開啟官方解鎖頁面": "🌐 Open the official unlock page",
    "選擇 Mi Unlock 的位置": "Pick where Mi Unlock is",
    "📁 選擇 miflash_unlock.exe": "📁 Choose miflash_unlock.exe",
    "手機重啟到 Fastboot": "Reboot the phone to Fastboot",
    "手機要在系統中並已開啟 USB 偵錯；也可以自己關機後按 電源鍵 + 音量減。": "The phone must be in the system with USB debugging on; or power it off and press Power + Volume Down yourself.",
    "🔄 重啟到 Fastboot": "🔄 Reboot to Fastboot",
    "啟動 Mi Unlock 完成解鎖": "Start Mi Unlock to finish the unlock",
    "在官方工具登入「同一個」小米帳號，依畫面指示解鎖（會清除手機所有資料）。": "Sign in to the official tool with the SAME Xiaomi account and follow its prompts (this erases all data on the phone).",
    "🚀 啟動 Mi Unlock": "🚀 Start Mi Unlock",
    "確認解鎖結果": "Check the result",
    "✅ 檢查解鎖狀態": "✅ Check unlock state",
    "還沒找到。下載並解壓縮後，按右邊按鈕選擇 miflash_unlock.exe。": "Not found yet. After downloading and extracting, press the button on the right to choose miflash_unlock.exe.",
    "選擇 miflash_unlock.exe": "Choose miflash_unlock.exe",
    "小米解鎖助手": "Xiaomi unlock assistant",
    "手機已經在 Fastboot 模式。": "The phone is already in Fastboot mode.",
    "手機不在系統（ADB）模式。請先開機進系統並開啟 USB 偵錯，或自己進入 Fastboot（關機後按 電源鍵 + 音量減）。": "The phone is not in system (ADB) mode. Boot into the system with USB debugging on, or enter Fastboot yourself (power off, then Power + Volume Down).",
    "已送出重啟到 Bootloader 指令，畫面出現 FASTBOOT 圖示後再進行下一步。": "Reboot-to-bootloader sent; continue once the FASTBOOT screen appears.",
    "Mi Unlock 是 Windows 程式，請在 Windows 電腦上執行。": "Mi Unlock is a Windows program; run it on a Windows PC.",
    "請先完成步驟 3：選擇 miflash_unlock.exe。": "Finish step 3 first: choose miflash_unlock.exe.",
    "目前沒偵測到手機在 Fastboot 模式，Mi Unlock 會顯示「未連接設備」。仍要啟動嗎？": "The phone isn't detected in Fastboot mode, so Mi Unlock will show \"no device\". Start it anyway?",
    "🚀 已啟動小米官方 Mi Unlock：{p}": "🚀 Started Xiaomi's official Mi Unlock: {p}",
    "無法啟動：{e}": "Could not start: {e}",
    "檢查中...": "Checking...",
    "沒有偵測到手機，請確認連線與驅動。": "No phone detected; check the connection and drivers.",
    "🎉 Bootloader 已解鎖。": "🎉 Bootloader unlocked.",
    "🔒 Bootloader 仍然上鎖（還沒完成解鎖，或在等待期內）。": "🔒 Bootloader is still locked (unlock not finished, or still in the waiting period).",
    "讀不到解鎖狀態：{o}": "Could not read the unlock state: {o}",
    "手機在系統中，請先重啟到 Fastboot 再檢查（步驟 4）。": "The phone is in the system; reboot to Fastboot first, then check (step 4).",
    "🔓 Bootloader 解鎖（會清除手機所有資料）": "🔓 Bootloader unlock (erases all data on the phone)",
    "🔓 解鎖 Bootloader": "🔓 Unlock Bootloader",
    "📖 解鎖前須知": "📖 Before you unlock",
    "【解鎖前請先確認】\n1. 解鎖會「清除手機所有資料」並讓原廠保固失效，請先備份。\n2. 手機要先開機進系統：設定 → 關於手機 → 連點「版本號碼」開啟開發人員選項，再到開發人員選項開啟「OEM 解鎖」與「USB 偵錯」。\n   （「OEM 解鎖」是灰色的，代表廠商或電信商不允許解鎖，本程式無法處理。）\n3. 一般機型（Pixel 等）：程式會重啟到 Bootloader，執行 fastboot flashing unlock，再請你在手機上用音量鍵選「Unlock」、電源鍵確認。\n4. 小米 / Redmi / POCO：必須使用小米官方的 Mi Unlock 工具、綁定小米帳號並等待小米規定的時間，無法由本程式代為解鎖。\n5. 解鎖完成後第一次開機會重置資料，需要 5~10 分鐘。": "[Check before unlocking]\n1. Unlocking ERASES ALL DATA on the phone and voids the factory warranty. Back up first.\n2. Boot the phone into the system: Settings → About phone → tap \"Build number\" repeatedly to enable Developer options, then turn on \"OEM unlocking\" and \"USB debugging\".\n   (If \"OEM unlocking\" is greyed out, the maker or carrier doesn't allow unlocking and this tool can't help.)\n3. Regular models (Pixel etc.): the tool reboots to the bootloader, runs fastboot flashing unlock, then asks you to pick \"Unlock\" with the volume keys and confirm with the power key.\n4. Xiaomi / Redmi / POCO: you must use Xiaomi's official Mi Unlock tool, bind a Xiaomi account and wait the required time; this tool cannot unlock for you.\n5. The first boot after unlocking resets the data and takes 5~10 minutes.",
    "解鎖 Bootloader 須知": "Before unlocking the bootloader",
    "解鎖 Bootloader": "Unlock Bootloader",
    "請先讓手機開機進系統（已開啟 USB 偵錯與 OEM 解鎖），或進入 Fastboot 模式。\n目前狀態：{now}": "Boot the phone into the system (with USB debugging and OEM unlocking on), or enter Fastboot mode.\nCurrent state: {now}",
    "小米 / Redmi / POCO 手機": "Xiaomi / Redmi / POCO phone",
    "小米的 Bootloader 只能用小米官方的 Mi Unlock 工具解鎖，需要綁定小米帳號並等待小米規定的時間，本程式無法代為解鎖。\n\n要開啟小米官方解鎖頁面嗎？\n{u}": "Xiaomi bootloaders can only be unlocked with Xiaomi's official Mi Unlock tool, which needs a bound Xiaomi account and Xiaomi's waiting period. This tool cannot unlock it for you.\n\nOpen Xiaomi's official unlock page?\n{u}",
    "目前回報 Bootloader 已經解鎖了，仍要繼續嗎？": "Bootloader is already reported as unlocked. Continue anyway?",
    "⚠️ 解鎖 Bootloader": "⚠️ Unlock Bootloader",
    "解鎖會清除手機所有資料，確定要繼續嗎？": "Unlocking erases all data on the phone. Continue?",
    "最後確認": "Final confirmation",
    "你已經備份好資料，並且了解解鎖後無法復原（會清除資料、保固失效）？\n\n按「是」開始解鎖。": "Have you backed up your data and do you understand this cannot be undone (data is erased, warranty voided)?\n\nPress Yes to start unlocking.",
    "\n🔓 === 開始解鎖 Bootloader ===": "\n🔓 === Starting bootloader unlock ===",
    "🔄 重啟到 Bootloader...": "🔄 Rebooting to the bootloader...",
    "⏳ 等待手機進入 Fastboot 模式...": "⏳ Waiting for the phone to enter Fastboot mode...",
    "❌ 手機沒有進入 Fastboot 模式，已中止。": "❌ The phone did not enter Fastboot mode; aborted.",
    "✅ Bootloader 已經是解鎖狀態，不需要再解鎖。": "✅ The bootloader is already unlocked; nothing to do.",
    "▶ fastboot flashing unlock": "▶ fastboot flashing unlock",
    "👉 請看手機畫面：用音量鍵選「Unlock the bootloader」，按電源鍵確認。": "👉 Look at the phone: pick \"Unlock the bootloader\" with the volume keys and confirm with the power key.",
    "↪ 這個機型不支援 flashing unlock，改試 fastboot oem unlock": "↪ This model doesn't support flashing unlock; trying fastboot oem unlock",
    "⚠️ 手機拒絕解鎖：請回系統到「開發人員選項」開啟「OEM 解鎖」後再試（灰色代表廠商不允許）。": "⚠️ The phone refused to unlock: go back to the system, turn on \"OEM unlocking\" in Developer options and retry (greyed out means the maker doesn't allow it).",
    "🎉 Bootloader 已解鎖！手機會清除資料，可按「重啟進系統」開機（首次開機約需 5~10 分鐘）。": "🎉 Bootloader unlocked! The phone erases its data; reboot to the system (the first boot takes 5~10 minutes).",
    "ℹ️ 還沒確認到解鎖成功。若手機仍在等你確認，請在手機上完成；之後按「🔄 重新整理」查看 Bootloader 狀態。": "ℹ️ Unlock not confirmed yet. If the phone is still waiting for you, finish on the phone, then press \"🔄 Refresh\" to check the bootloader state.",
    "❌ 解鎖失敗：{e}": "❌ Unlock failed: {e}",
    "Magisk Manager App（官方 · 安裝到手機）": "Magisk Manager App (official · install to phone)",
    "下載官方 Magisk APK，直接用 ADB 安裝到手機系統（已經有 Magisk Root 要更新 App、或修補 boot 用）": "Downloads the official Magisk APK and installs it into the phone's system via ADB (to update the app if you already have Magisk root, or to patch boot)",
    "⚠️ 手機目前不在系統（ADB）模式，沒辦法安裝。APK 已存在：{p}": "⚠️ The phone is not in system (ADB) mode, so it can't be installed. The APK is saved at: {p}",
    "   開機進系統並開啟 USB 偵錯後，到「App 管理 → 安裝 APK」加入它即可。": "   Boot into the system with USB debugging on, then add it in \"Apps → Install APK\".",
    "\n📥 安裝 {n} 到手機 ...": "\n📥 Installing {n} to the phone ...",
    "✅ 安裝完成（用時 {t}）。請在手機桌面或 App 清單找到它並開啟。": "✅ Installed (took {t}). Find and open it on the phone's home screen or app list.",
    "⏹ 桌面這一頁一個都找不到；請先把其中一個 App 放到桌面當作資料夾的位置（或翻到它所在的桌面頁面），再按一次。": "⏹ None of the apps are on this home screen page; put one of them on the home screen as the folder's spot (or swipe to its page) and try again.",
    "  🗂 到抽屜找 {n} ...": "  🗂 Looking for {n} in the app drawer ...",
    "  ❌ 抽屜裡找不到 {n}（可能名稱不同，或抽屜不是上下捲動）": "  ❌ {n} not found in the drawer (the name may differ, or the drawer doesn't scroll vertically)",
    "  ↪ 從抽屜拖曳 {n} → {t}": "  ↪ Dragging {n} from the drawer → {t}",
    "桌面資料夾": "Desktop folder",
    "請先在清單選取至少 2 個 App。": "Select at least 2 apps in the list first.",
    "程式會回到手機桌面，並模擬手指把 {n} 個 App 的圖示拖成一個資料夾。\n\n• 至少要有 1 個 App 的圖示已在桌面這一頁（當作資料夾的位置）；不在桌面的會到抽屜往下捲動尋找再拖過來\n• 過程中請不要碰手機，也不要讓螢幕關閉\n• 需要 Android 12 以上；各家桌面程式差異大，可能失敗，也可能讓圖示從桌面消失（App 不會被移除安裝，圖示通常會回到抽屜裡）\n\n要開始嗎？": "The tool will go to the phone's home screen and simulate finger drags to merge the icons of {n} apps into one folder.\n\n• At least 1 app's icon must already be on this home screen page (it becomes the folder's spot); apps not on the home screen are looked up by scrolling the app drawer and dragged over\n• Don't touch the phone and keep the screen on\n• Needs Android 12+; launchers differ a lot, so it may fail, and icons may disappear from the home screen (the app itself isn't uninstalled — the icon usually ends up back in the app drawer)\n\nStart?",
    "❌ 這支手機是 Android {v} 以下，不支援模擬拖曳（需要 Android 12 以上）。": "❌ This phone runs Android {v} or lower; simulated dragging needs Android 12+.",
    "\n📂 === 把 {n} 個 App 圖示合併成桌面資料夾 ===": "\n📂 === Merging {n} app icons into a desktop folder ===",
    "（在桌面上）": " (on the home screen)",
    "（桌面這一頁找不到）": " (not found on this home screen page)",
    "⏹ 桌面這一頁找到的圖示少於 2 個；請先在手機翻到那些圖示所在的桌面頁面，再按一次。": "⏹ Fewer than 2 icons found on this home screen page; swipe the phone to the page that has them and try again.",
    "  ↪ 拖曳 {n} → {t}": "  ↪ Dragging {n} → {t}",
    "❌ 拖曳指令失敗：{e}": "❌ Drag command failed: {e}",
    "❌ 拖曳指令失敗": "❌ Drag command failed",
    "📂 完成 {d} 次拖曳。請看手機桌面確認結果；資料夾名稱請在手機上點開後自行命名。": "📂 Done, {d} drag(s). Check the phone's home screen; open the folder on the phone to name it.",
    "❌ 桌面整理失敗：{e}": "❌ Desktop tidy-up failed: {e}",
    "📂 把選取的 App 在手機桌面合併成資料夾": "📂 Merge selected apps into a folder on the phone's home screen",
    "全部分類": "All categories",
    "未分類": "Uncategorized",
    "分類": "Category",
    "🏷 分類": "🏷 Category",
    "新增分類": "New category",
    "分類名稱（例如 銀行、遊戲、Root 工具）：": "Category name (e.g. Banking, Games, Root tools):",
    "🏷 替選取的 {n} 個 App 設定分類：": "🏷 Set category for the {n} selected apps:",
    "    ＋ 新增分類...": "    ＋ New category...",
    "    ✖ 清除分類": "    ✖ Clear category",
    "（先在清單選取 App，才能設定分類）": "(select apps in the list first)",
    "✏️ 重新命名分類": "✏️ Rename category",
    "🗑 刪除分類（App 保留）": "🗑 Delete category (apps are kept)",
    "重新命名分類": "Rename category",
    "「{o}」的新名稱：": "New name for \"{o}\":",
    "刪除分類": "Delete category",
    "刪除分類「{n}」？裡面的 App 會變成未分類（不會解除安裝）。": "Delete category \"{n}\"? Its apps become uncategorized (nothing is uninstalled).",
    "　（點一下收合）": "  (click to collapse)",
    "　（手動指定檔案、ADB 路徑、Root 分割區；平常直接拖拉即可）": "  (pick files manually, ADB path, root partition; normally just drag & drop)",
    "📁 選擇檔案（已放入 {n} 個）": "📁 Choose files ({n} set)",
    "從 GitHub 下載 Magisk 官方 zip，放進「Magisk / KSU」欄位，給 Recovery／Sideload 刷入用": "Download the official Magisk zip from GitHub into the Magisk / KSU field, for flashing via Recovery / Sideload",
    "下載 Root App（Magisk／KernelSU／KernelSU Next／APatch）的最新版 APK，推送到手機並直接安裝": "Download the latest Root app APK (Magisk / KernelSU / KernelSU Next / APatch), push it to the phone and install it",
    "KernelSU Next Manager": "KernelSU Next Manager",
    "📦 {n}：{c} 個 APK{o}": "📦 {n}: {c} APK(s){o}",
    "➕ 加入 APK／XAPK": "➕ Add APK / XAPK",
    "不支援的 bsdiff 壓縮方式 {k}": "Unsupported bsdiff compression {k}",
    "🧪 進階工具": "🧪 Advanced tools",
    "🔍 驗證分割區（比對鏡像）": "🔍 Verify partition (compare image)",
    "📤 從 OTA 提取鏡像（含增量包）": "📤 Extract images from OTA (incl. incremental)",
    "🗄 備份 App 資料": "🗄 Back up app data",
    "♻️ 還原 App 資料": "♻️ Restore app data",
    "📱 多支手機同時操作": "📱 Work on multiple phones",
    "從 OTA 提取鏡像": "Extract images from OTA",
    "要提取哪個分割區？（增量包需要提供更新前的舊版鏡像）": "Which partition? (incremental packages need the pre-update image)",
    "不是 payload.bin（開頭不是 CrAU）": "Not a payload.bin (does not start with CrAU)",
    "payload.bin 的 manifest 大小不正確，檔案可能損壞": "payload.bin manifest size is invalid; the file may be corrupt",
    "多支手機同時操作": "Work on multiple phones",
    "未授權": "Unauthorized",
    "\n=== 📱 {t}（{n} 支手機同時進行）===": "\n=== 📱 {t} ({n} phones in parallel) ===",
    "刷入 {p}": "Flash {p}",
    "刷完開機後，比對手機上的分割區跟電腦上的鏡像是否完全相同，確認真的寫進去了（需 Root）": "After flashing and booting, check the partition on the phone is identical to the image on the PC (needs root)",
    "從 OTA 更新包或 payload.bin 提取 boot 等鏡像；增量包需要提供更新前的舊版鏡像，完成後自動用 SHA-256 驗證": "Extract boot and other images from an OTA package or payload.bin; incremental packages need the pre-update image; verified with SHA-256",
    "把「App 管理」選取的 App 資料打包存到電腦（需 Root），換機或刷機後可以還原": "Save the data of apps selected in App manager to the PC (needs root) to restore after flashing or switching phones",
    "把之前備份的 App 資料寫回手機（需 Root，App 要先安裝好）": "Write backed-up app data back to the phone (needs root; install the app first)",
    "同時接多支手機時，勾選後一起安裝 APK、刷入同一個鏡像或重開機": "With several phones connected, tick them to install APKs, flash the same image or reboot together",
    "驗證分割區": "Verify partition",
    "選擇要比對的鏡像（剛刷進去的 .img）": "Choose the image to compare (the .img you just flashed)",
    "備份 App 資料": "Back up app data",
    "請先在「App 管理」清單選取 App（可按住 Ctrl / Shift 多選）。": "Select apps in the App manager list first (Ctrl / Shift for multiple).",
    "還原 App 資料": "Restore app data",
    "選擇 App 資料備份（.tar.gz）": "Choose app data backups (.tar.gz)",
    "檔名看不出是哪個 App（應該是 套件名稱_日期_時間.tar.gz）": "Can't tell the app from the file name (expected package_date_time.tar.gz)",
    "即將用備份覆蓋以下 App 目前的資料：\n\n{n}\n\n確定要還原嗎？": "This will overwrite the current data of these apps:\n\n{n}\n\nRestore?",
    "選擇 OTA 更新包（.zip）或 payload.bin": "Choose an OTA package (.zip) or payload.bin",
    "增量": "Incremental",
    "完整": "Full",
    "{p} 用到目前不支援的增量格式：{k}": "{p} uses unsupported incremental operations: {k}",
    "{p} 是增量更新：接下來請選擇「更新前」手機上的 {p}.img（例如之前備份的，或舊版完整包提取的）。": "{p} is an incremental update: next, choose the pre-update {p}.img from the phone (e.g. a backup, or extracted from the old full package).",
    "♻️ 還原 App 資料...（需 Root）": "♻️ Restore app data... (root)",
    "payload.bin 被壓縮過，無法直接讀取": "payload.bin is compressed and can't be read directly",
    "不是 bsdiff 修補檔": "Not a bsdiff patch",
    "bsdiff 修補檔損壞": "Corrupt bsdiff patch",
    "payload 裡沒有 {p}": "{p} is not in the payload",
    "🔁 重試失敗的": "🔁 Retry failed",
    "新安裝": "new install",
    "沒有失敗的項目": "No failed items",
    "偵測到 {n} 支": "{n} found",
    "請先勾選符合模式的手機": "Tick phones in the right mode first",
    "📱 {t}：成功 {o} / 共 {n} 支": "📱 {t}: {o} of {n} phones succeeded",
    "選擇要刷入的鏡像": "Choose the image to flash",
    "即將把 {f} 刷入以下 {n} 支手機的 {p}：\n\n{d}\n\n確定嗎？": "Flash {f} to {p} on these {n} phones:\n\n{d}\n\nContinue?",
    "刷入中…": "Flashing…",
    "🔁 已重開": "🔁 Rebooted",
    "🗄 App 資料備份完成：成功 {o} / 共 {n}，資料夾：{f}": "🗄 App data backup done: {o} of {n}, folder: {f}",
    "💡 還原前要先裝好同一個 App（可用「💾 備份所選 APK」一起備份 APK）": "💡 Install the same app before restoring (use \"💾 Back up selected APKs\" to keep the APK too)",
    "♻️ App 資料還原完成：成功 {o} / 共 {n}": "♻️ App data restore done: {o} of {n}",
    "不支援：{k}": "unsupported: {k}",
    "選擇更新前的 {p}.img": "Choose the pre-update {p}.img",
    "🗄 備份選取 App 的資料（需 Root）": "🗄 Back up data of selected apps (root)",
    "payload.bin 的 manifest 損壞": "payload.bin manifest is corrupt",
    "不是 ROM zip，也找不到 payload.bin（非 A/B 機型的 ROM 沒有 payload.bin）": "Not a ROM zip and no payload.bin found (non-A/B ROMs have no payload.bin)",
    "這個增量包用 Brotli 壓縮，缺少 brotli 模組": "This incremental package uses Brotli, but the brotli module is missing",
    "{p} 是增量更新，需要目前手機上的舊版 {p}.img": "{p} is an incremental update and needs the phone's current {p}.img",
    "舊版 {p}.img 跟這個增量包要求的版本不同（SHA-256 不符），請改用更新前手機上的 {p}": "The old {p}.img is not the version this package expects (SHA-256 mismatch); use the phone's pre-update {p}",
    "提取出的 {p}.img 驗證失敗（SHA-256 不符）": "Extracted {p}.img failed verification (SHA-256 mismatch)",
    "已安裝": "installed",
    "手機上 v{v}，{r}": "on phone v{v}, {r}",
    "安裝中 {i}/{n}": "Installing {i}/{n}",
    "✅ {o}/{n} 個": "✅ {o}/{n}",
    "⚠️ {o}/{n} 個": "⚠️ {o}/{n}",
    "✅ 完成": "✅ Done",
    "要比對哪個分割區？（例如 boot、init_boot，會自動加上目前槽位）": "Which partition? (e.g. boot, init_boot; the current slot is added automatically)",
    "\n=== 🔍 驗證分割區 {p} ===": "\n=== 🔍 Verify partition {p} ===",
    "電腦上的鏡像：{h}": "Image on PC: {h}",
    "手機上 {d}：{h}": "On phone {d}: {h}",
    "❌ 驗證失敗：{e}": "❌ Verification failed: {e}",
    "❌ 備份 App 資料需要 Root：請在 Magisk／KernelSU 允許「Shell」的 Root 請求": "❌ Backing up app data needs root: allow Shell's root request in Magisk / KernelSU",
    "App 資料備份": "App data backup",
    "❌ 還原 App 資料需要 Root：請在 Magisk／KernelSU 允許「Shell」的 Root 請求": "❌ Restoring app data needs root: allow Shell's root request in Magisk / KernelSU",
    "\n=== 📤 從 OTA 提取 {p} ===": "\n=== 📤 Extract {p} from OTA ===",
    "✅ 提取完成": "✅ Extraction done",
    "✅ {p}.img 已提取並通過 SHA-256 驗證：{f}": "✅ {p}.img extracted and verified (SHA-256): {f}",
    "❌ 提取失敗：{e}": "❌ Extraction failed: {e}",
    "升級": "upgrade",
    "☑️ 全選": "☑️ Select all",
    "📥 安裝 APK／XAPK 到勾選的手機": "📥 Install APK / XAPK on ticked phones",
    "⚡ 刷入鏡像到勾選的 Fastboot 手機": "⚡ Flash image to ticked Fastboot phones",
    "🔁 勾選的手機重開到系統": "🔁 Reboot ticked phones to system",
    "要刷到哪個分割區？": "Which partition?",
    "❌ 需要 Root：請在 Magisk／KernelSU 允許「Shell」的 Root 請求": "❌ Needs root: allow Shell's root request in Magisk / KernelSU",
    "❌ 手機上找不到 {p} 分割區": "❌ Partition {p} not found on the phone",
    "✅ 驗證通過": "✅ Verified",
    "✅ 完全相同：{p} 已正確寫入": "✅ Identical: {p} was written correctly",
    "❌ 驗證失敗": "❌ Verification failed",
    "❌ 不相同：手機上的 {d} 跟這個鏡像內容不一樣（可能刷到另一個槽位、刷入失敗，或手機已被修改）": "❌ Different: {d} on the phone does not match this image (other slot, failed flash, or modified since)",
    "✅ {p} → {f}（{s}）": "✅ {p} → {f} ({s})",
    "⏭️ {p}：手機上沒有安裝這個 App，請先安裝再還原": "⏭️ {p}: not installed on the phone; install it first",
    "❌ {p}：推送失敗 {e}": "❌ {p}: push failed {e}",
    "✅ 已還原 {p}": "✅ Restored {p}",
    "❌ 還原 {p} 失敗：{e}": "❌ Restoring {p} failed: {e}",
    "提取 {p}": "Extract {p}",
    "📌 已填入「{p}」欄位": "📌 Filled into the \"{p}\" field",
    "同版本": "same version",
    "⚠️ 降版": "⚠️ downgrade",
    "沒有偵測到手機": "No phones detected",
    "⚠️ 這是 sparse 格式的鏡像，內容跟分割區上的不會逐位元相同，無法用這個方式比對": "⚠️ This is a sparse image; it won't match the partition byte for byte, so it can't be compared this way",
    "❌ {p}：沒有讀到資料（{e}）": "❌ {p}: no data read ({e})",
    "❌ {p}：{e}": "❌ {p}: {e}",
    "payload.bin 不完整": "payload.bin is incomplete",
    "❌ {e}": "❌ {e}",
    "清單是空的\n按「➕ 加入 APK／XAPK」多選檔案，或把 APK／XAPK／APKS／資料夾拖進程式視窗": "The list is empty\nClick \"➕ Add APK / XAPK\" to pick files, or drag APK / XAPK / APKS files or folders into the window",
    "不是有效的安裝包（不是 zip 格式）": "Not a valid package (not a zip file)",
    "安裝包裡沒有 APK": "No APK inside the package",
    "這個 .apkm 有加密，請用 APKMirror Installer 安裝": "This .apkm is encrypted; install it with APKMirror Installer",
    "，{k} 個 OBB 資料檔": ", {k} OBB data file(s)",
    "📁 已放入 OBB：{p}": "📁 OBB placed: {p}",
    "⚠️ OBB 推送失敗：{p}": "⚠️ Failed to push OBB: {p}",
    "KernelSU 的分支（支援更多核心）；只有 Manager App，在系統中用 ADB 安裝，Root 需要先刷入對應的核心或修補後的 boot": "A KernelSU fork supporting more kernels; Manager app only, installed via ADB while in the system — rooting needs a matching kernel or a patched boot first",
    "⬇️ 自動下載": "⬇️ Auto-download",
    "⬇️ Root": "⬇️ Root",
    "要自動下載哪一個？（從 GitHub 官方 Releases 取得最新版；下載後會取代欄位目前的檔案）": "Which one should be downloaded? (latest version from the official GitHub Releases; it replaces the file currently in the field)",
    "Magisk（官方 · topjohnwu）": "Magisk (official · topjohnwu)",
    "下載官方 Magisk APK，在 Recovery 的 Apply from ADB 狀態直接 Sideload 刷入（最通用）": "Downloads the official Magisk APK and sideloads it from Recovery's Apply from ADB state (most universal)",
    "KernelSU Manager（tiann）": "KernelSU Manager (tiann)",
    "只有 Manager App，在系統中用 ADB 安裝；Root 本身需要先刷入對應的 KernelSU 核心或修補後的 boot": "Manager app only, installed via ADB in the system; root itself needs the matching KernelSU kernel or a patched boot flashed first",
    "APatch Manager（bmax121）": "APatch Manager (bmax121)",
    "只有 Manager App，在系統中用 ADB 安裝；Root 本身需要先用它修補 boot 再刷入": "Manager app only, installed via ADB in the system; for root, patch boot with it and flash that first",
    "自動下載 Root 工具": "Auto-download root tool",
    "下載 Root 工具 APK 並安裝": "Download root tool APK and install",
    "選擇要下載並直接安裝到目前這支手機的 App（從 GitHub 官方 Releases 取得最新版）：": "Choose which app to download and install straight to this phone (latest version from GitHub Releases):",
    "「Magisk / KSU」欄位是空的。要自動下載哪一個？（從 GitHub 官方 Releases 取得最新版）": "The \"Magisk / KSU\" field is empty. Which one should be downloaded automatically? (latest version from the official GitHub Releases)",
    "取消": "Cancel",
    "⬇️ 下載": "⬇️ Download",
    "\n⬇️ 查詢 {n} 最新版本...": "\n⬇️ Checking the latest version of {n}...",
    "❌ 這個版本沒有找到 APK 檔案，請到 {u} 手動下載。": "❌ No APK found in this release; please download manually from {u}.",
    "選擇下載的 APK": "Choose the APK to download",
    "這個版本有多個 APK，要下載哪一個？": "This release has several APKs. Which one?",
    "⏹ 已取消下載": "⏹ Download cancelled",
    "🌐 下載 {n}（{t}，{s:.1f} MB）": "🌐 Downloading {n} ({t}, {s:.1f} MB)",
    "下載 Root 工具": "Downloading root tool",
    "✅ 下載完成": "✅ Download finished",
    "📦 已存到：{p}": "📦 Saved to: {p}",
    "已下載並填入「Magisk / KSU」欄位。\n\n手機現在是否已在 Recovery 的「Apply update → Apply from ADB」？\n按「是」立即刷入；按「否」稍後再按 4b。": "Downloaded and filled into the \"Magisk / KSU\" field.\n\nIs the phone now in Recovery's \"Apply update → Apply from ADB\"?\nYes = flash now; No = press 4b later.",
    "已下載 Manager App。\n\n手機目前在系統中（USB 偵錯已開啟）嗎？按「是」立即用 ADB 安裝。": "Manager app downloaded.\n\nIs the phone booted into the system with USB debugging on? Yes = install now via ADB.",
    "📥 已加入批次安裝清單，請按「▶ 開始安裝」。": "📥 Added to the batch install list; press \"▶ Start install\".",
    "❌ 自動下載失敗：{e}": "❌ Auto-download failed: {e}",
    "暫時關閉安裝驗證": "Temporarily disable install verification",
    "🛡️ 已暫時關閉安裝驗證（裝完會還原）": "🛡️ Install verification turned off temporarily (restored afterwards)",
    "🛡️ 已還原安裝驗證設定": "🛡️ Install verification settings restored",
    "⚠️ 無法關閉安裝驗證：{e}": "⚠️ Could not turn off install verification: {e}",
    "手機的安裝驗證擋下了這個 APK。小米 / Redmi：開發人員選項 → 開啟「USB 安裝」（需登入小米帳號）並關閉「MIUI/HyperOS 最佳化」；或勾選下方「暫時關閉安裝驗證」再試一次；也可能是 Play 安全防護，到 Play 商店關閉「掃描應用程式」。": "The phone's install verification blocked this APK. Xiaomi / Redmi: Developer options → turn on \"Install via USB\" (needs a Mi account) and turn off \"MIUI/HyperOS optimization\"; or tick \"Temporarily disable install verification\" below and retry; it can also be Play Protect — turn off \"Scan apps\" in the Play Store.",
    "簽章與手機上已安裝的版本不同，需要先解除安裝舊版（資料會一併清除）。": "The signature differs from the installed version; uninstall the old one first (its data will be erased).",
    "手機上的版本比較新；勾選「允許降版安裝 (-d)」再試。": "The phone has a newer version; tick \"Allow downgrade (-d)\" and retry.",
    "這是測試版 APK；勾選「允許測試版 (-t)」再試。": "This is a test-only APK; tick \"Allow test packages (-t)\" and retry.",
    "手機儲存空間不足。": "Not enough storage on the phone.",
    "APK 的 CPU 架構與手機不符（例如只有 x86 版）。": "The APK's CPU architecture does not match the phone (e.g. x86 only).",
    "手機的 Android 版本太舊，裝不了這個 APK。": "The phone's Android version is too old for this APK.",
    "手機的使用者限制禁止了安裝（小米請開啟「USB 安裝」）。": "A user restriction on the phone blocks installs (Xiaomi: turn on \"Install via USB\").",
    "⏱ 用時 {t}，平均速度 {s}": "⏱ Took {t}, average {s}",
    "批次安裝 APK": "Batch install APK",
    "➕ 加入 APK（可多選）": "➕ Add APKs (multi-select)",
    "📁 加入資料夾": "📁 Add folder",
    "🧹 清空清單": "🧹 Clear list",
    "清單是空的\n按「➕ 加入 APK」多選檔案，或把 APK / 資料夾拖進程式視窗": "The list is empty\nPress \"➕ Add APKs\" to multi-select files, or drag APKs / a folder onto the program window",
    "允許降版安裝 (-d)": "Allow downgrade (-d)",
    "自動授予權限 (-g)": "Grant all permissions (-g)",
    "允許測試版 (-t)": "Allow test packages (-t)",
    "▶ 開始安裝": "▶ Start install",
    "⏹ 停止": "⏹ Stop",
    "停止中...": "Stopping...",
    "選擇含有 APK 的資料夾": "Choose a folder containing APKs",
    "這個資料夾裡沒有 .apk 檔案": "No .apk files in this folder",
    "共 {n} 個 · {m:.1f} MB": "{n} files · {m:.1f} MB",
    "成功": "Success",
    "失敗": "Failed",
    "完成：成功 {o}，失敗 {f}": "Done: {o} succeeded, {f} failed",
    "📋 複製": "📋 Copy",
    "📌 貼上": "📌 Paste",
    "✅ 已複製": "✅ Copied",
    "❔ 未知（進 Fastboot 確認）": "❔ Unknown (check in Fastboot)",
    "（Fastboot 記錄）": " (from Fastboot)",
    "🔎 Bootloader 判斷依據：vbmeta.device_state={a} · verifiedbootstate={b} · flash.locked={c}": "🔎 Bootloader detection: vbmeta.device_state={a} · verifiedbootstate={b} · flash.locked={c}",
    "🔎 Bootloader 判斷依據：unlocked={a} · securestate={b}": "🔎 Bootloader detection: unlocked={a} · securestate={b}",
    "📐 一鍵調整解析度": "📐 Resize window",
    "📐 解析度": "📐 Size",
    "✨ 自動最佳（{w}×{h}）": "✨ Best fit ({w}×{h})",
    "（螢幕放不下，會自動縮小）": " (too big for this screen, will shrink)",
    "⛶ 最大化視窗": "⛶ Maximize window",
    "↩ 還原預設（依螢幕比例 {w}×{h}）": "↩ Restore default (scaled to screen, {w}×{h})",
    " · 螢幕 {w}×{h}": " · Screen {w}×{h}",
    " · 縮放 {p}%": " · Scale {p}%",
    "找不到可以解壓縮的工具": "No tool found to extract the archive",
    "\n=== 安裝小米 USB 驅動 ===": "\n=== Installing Xiaomi USB driver ===",
    "📦 解壓縮 {a}": "📦 Extracting {a}",
    "❌ 解壓縮失敗：{e}": "❌ Extraction failed: {e}",
    "   rar 需要安裝 7-Zip 或 WinRAR（Windows 內建的 tar 有時也能解）。也可以自己解壓縮後，再按這顆按鈕選那個資料夾。": "   A .rar needs 7-Zip or WinRAR (Windows' built-in tar can sometimes do it). You can also extract it yourself and press this button to pick the folder.",
    "✅ 已解壓縮到 {d}（使用 {t}）": "✅ Extracted to {d} (using {t})",
    "請選擇放有原廠驅動 (.inf) 的資料夾（小米 Mi Flash 的 Driver 資料夾也可以）。\n\n也可以把 xiaomi_usb_driver.rar 放在程式（FlasherTool）的同一個資料夾，再按一次這顆按鈕。": "Choose a folder with vendor driver (.inf) files (Mi Flash's Driver folder works too).\n\nYou can also put xiaomi_usb_driver.rar in the same folder as the program (FlasherTool) and press this button again.",
    "安裝小米驅動": "Install Xiaomi driver",
    "程式資料夾裡沒有 xiaomi_usb_driver.rar。\n\n要從刷機小幫手的 GitHub 下載小米驅動嗎？（約 {s}，下載後會核對 SHA-256，內容不符就不安裝）\n\n選「否」可改用 Mi Flash 的驅動資料夾，或自己選資料夾。": "xiaomi_usb_driver.rar is not in the program folder.\n\nDownload the Xiaomi driver from FlasherTool's GitHub? (about {s}; its SHA-256 is checked and it is not installed if it doesn't match)\n\nChoose \"No\" to use Mi Flash's driver folder or pick a folder yourself.",
    "🌐 正在從刷機小幫手的 GitHub 下載小米驅動：{u}": "🌐 Downloading the Xiaomi driver from FlasherTool's GitHub: {u}",
    "下載小米驅動": "Downloading Xiaomi driver",
    "❌ 下載小米驅動失敗：{e}": "❌ Xiaomi driver download failed: {e}",
    "   可以改用 Mi Flash 的驅動資料夾，或把 xiaomi_usb_driver.rar 放在程式資料夾後再按一次。": "   You can use Mi Flash's driver folder instead, or put xiaomi_usb_driver.rar in the program folder and press the button again.",
    "✅ 下載完成，SHA-256 核對正確：{p}": "✅ Download complete, SHA-256 verified: {p}",
    "下載的檔案內容不符（SHA-256 {g}），已刪除": "The downloaded file does not match (SHA-256 {g}); it was deleted",
    "手機目前的模式": "Phone's current mode",
    "手機現在是停在 Fastboot (Bootloader) 畫面嗎？\n\n是：綁定 Android Bootloader Interface\n否：綁定 Android ADB Interface（系統或 Recovery）": "Is the phone on the Fastboot (Bootloader) screen right now?\n\nYes: bind Android Bootloader Interface\nNo: bind Android ADB Interface (system or Recovery)",
    "❌ 找不到 android_winusb.inf，請先按「🔌 檢查 / 安裝 USB 驅動」下載驅動。": "❌ android_winusb.inf not found; press \"🔌 Check / install USB driver\" to download it first.",
    "🪄 自動綁定驅動：{w}": "🪄 Auto-binding driver: {w}",
    "🔐 即將綁定驅動，請在 Windows 跳出的視窗按「是」...": "🔐 About to bind the driver; press Yes in the Windows window...",
    "❌ 自動綁定失敗: {e}": "❌ Auto-bind failed: {e}",
    "❌ 沒有完成綁定（可能在 Windows 視窗按了「否」）。返回碼 {rc}": "❌ Binding not completed (maybe you pressed No). Return code {rc}",
    "自動綁定驅動": "Auto-bind driver",
    "要讓程式自動把驅動綁到這支手機嗎？\n（等同在裝置管理員手動「從磁片安裝」，會跳出 Windows「是否允許變更」視窗）": "Let the tool bind the driver to this phone automatically?\n(Same as Device Manager's \"Have Disk\"; Windows will ask for permission)",
    "🎉 驅動已綁定！目前偵測結果：{m}": "🎉 Driver bound! Detection now: {m}",
    "⚠️ 自動綁定沒有成功，改用手動步驟。": "⚠️ Auto-bind didn't work; falling back to the manual steps.",
    "📦 安裝小米驅動（xiaomi_usb_driver.rar）/ 其他品牌選資料夾": "📦 Install Xiaomi driver (xiaomi_usb_driver.rar) / pick a folder for other brands",
    "找到 Mi Flash 的驅動資料夾：\n{d}\n\n要安裝這個資料夾裡的驅動嗎？\n（選「否」可改選別的資料夾）": "Found the Mi Flash driver folder:\n{d}\n\nInstall the drivers in it?\n(Choose No to pick another folder)",
    "安裝原廠驅動": "Install vendor driver",
    "選擇驅動資料夾": "Choose driver folder",
    "請選擇放有原廠驅動 (.inf) 的資料夾。\n\n小米：先安裝官方 Mi Flash 工具，驅動在它的 Driver 資料夾（常見位置 C:\\XiaoMi\\MiFlash\\Driver）。\n其他品牌：解壓縮原廠驅動後選那個資料夾。\n\n程式只會安裝你選的資料夾，不會自己從網路下載來路不明的驅動。": "Choose the folder containing the vendor driver (.inf) files.\n\nXiaomi: install the official Mi Flash tool first; the drivers are in its Driver folder (usually C:\\XiaoMi\\MiFlash\\Driver).\nOther brands: extract the vendor driver and pick that folder.\n\nThe tool only installs the folder you choose; it never downloads unknown drivers by itself.",
    "這個資料夾裡找不到 .inf 驅動檔：\n{d}": "No .inf driver files found in this folder:\n{d}",
    "\n=== 安裝原廠驅動 ===": "\n=== Installing vendor driver ===",
    "📁 {d}（{n} 個 .inf）": "📁 {d} ({n} .inf files)",
    "⚠️ 部分驅動沒有安裝成功（返回碼 {rc}）；其他品牌的驅動不適用於這台電腦是正常的，繼續檢查手機。": "⚠️ Some drivers failed to install (return code {rc}); drivers for hardware this PC doesn't have are expected to be skipped. Checking the phone anyway.",
    "⚠️ 驅動已裝進系統，但手機還沒綁上：{d}": "⚠️ The drivers are in the system, but the phone isn't bound yet: {d}",
    "   請重新插拔手機；還是不行，按「🔄 重新掃描裝置」，或在裝置管理員對「Android」→ 更新驅動程式 →「讓我從清單中挑選」手動選這個品牌的驅動。": "   Replug the phone; if that fails, press \"🔄 Rescan devices\", or in Device Manager right-click \"Android\" → Update driver → \"Let me pick\" and choose this vendor's driver.",
    "🔄 重新掃描裝置 / 從 Windows Update 找驅動": "🔄 Rescan devices / find driver via Windows Update",
    "小米手機的驅動提示：\n• Fastboot 畫面通常可用 Google 驅動的「Android Bootloader Interface」綁定（見上方手動綁定）\n• 小米有些驅動由 Windows Update 提供：按「🔄 重新掃描裝置 / 從 Windows Update 找驅動」，並確認 Windows 允許下載裝置驅動\n• 還是不行：安裝官方 Mi Flash 工具（附小米的 ADB / Fastboot 驅動），或直接按「📦 安裝小米驅動」（會從刷機小幫手的 GitHub 下載 xiaomi_usb_driver.rar）": "Xiaomi driver tips:\n• In Fastboot it can usually be bound to Google's \"Android Bootloader Interface\" (see manual binding above)\n• Some Xiaomi drivers come from Windows Update: press \"🔄 Rescan devices / find driver via Windows Update\" and make sure Windows may download device drivers\n• Still no luck: install the official Mi Flash tool (it bundles Xiaomi's ADB / Fastboot drivers), or just press \"📦 Install Xiaomi driver\" (it downloads xiaomi_usb_driver.rar from FlasherTool's GitHub)",
    "\n=== 重新掃描裝置並讓 Windows 找驅動 ===": "\n=== Rescanning devices and letting Windows find drivers ===",
    "🔐 即將請 Windows 重新掃描硬體，請在跳出的視窗按「是」...": "🔐 Asking Windows to rescan hardware; press Yes in the window that appears...",
    "❌ 重新掃描失敗: {e}": "❌ Rescan failed: {e}",
    "❌ 沒有完成掃描（可能在 Windows 視窗按了「否」）。返回碼 {rc}": "❌ Scan not completed (maybe you pressed No in the Windows window). Return code {rc}",
    "⏳ 等待 Windows 套用驅動（最多約 20 秒）...": "⏳ Waiting for Windows to apply drivers (up to ~20 s)...",
    "🎉 Windows 已經替手機配好驅動！目前偵測結果：{m}": "🎉 Windows matched a driver for the phone! Detection now: {m}",
    "⚠️ 掃描完了，但手機仍缺驅動。可以到 Windows Update 的「進階選項 → 選用更新」看有沒有驅動程式更新，或用「🔌 檢查 / 安裝 USB 驅動」手動綁定。": "⚠️ Scan finished but the phone still lacks a driver. Check Windows Update → Advanced options → Optional updates for driver updates, or bind manually via \"🔌 Check / install USB driver\".",
    "到 Windows Update 找驅動": "Find a driver in Windows Update",
    "Windows 還沒替手機找到驅動。\n\n要開啟 Windows Update 的「選用更新」頁面嗎？\n（若有「驅動程式更新」，勾選並安裝；之後重新插拔手機）": "Windows hasn't found a driver for the phone yet.\n\nOpen the Windows Update \"Optional updates\" page?\n(If a driver update is listed, tick and install it, then replug the phone)",
    "❌ 無法開啟設定：{e}": "❌ Couldn't open Settings: {e}",
    "⚠️ 驅動已放進 Windows，但這支手機還沒綁上驅動：{d}": "⚠️ The driver is in Windows, but the phone isn't bound to it yet: {d}",
    "   先試試重新插拔手機（或重新開機）；還是不行就照下面的步驟手動綁定。": "   Try replugging the phone (or rebooting); if that fails, bind it manually with the steps below.",
    "   這支手機的 USB 識別碼不在 Google 驅動的自動配對名單內，需要手動綁定，或改用原廠驅動。": "   This phone's USB ID isn't in the Google driver's auto-match list; bind it manually or use the vendor driver.",
    "🧭 手動綁定步驟：": "🧭 Manual binding steps:",
    "在「裝置管理員」找到帶黃色驚嘆號的「Android」，依序操作：\n1. 按右鍵 →「更新驅動程式」→「瀏覽我的電腦以尋找驅動程式」→「讓我從清單中挑選」\n2. 選「Android Device」（沒有就選「顯示所有裝置」），按「從磁片安裝」\n3. 瀏覽並選這個檔案（路徑已複製，可直接貼上）：\n   {inf}\n4. 型號選「Android Bootloader Interface」（Fastboot 用）；系統裡用 ADB 則選「Android ADB Interface」\n5. 出現警告按「是」，完成後輸入 fastboot devices 確認": "In Device Manager find \"Android\" with the yellow warning, then:\n1. Right-click → Update driver → Browse my computer → Let me pick from a list\n2. Choose \"Android Device\" (or \"Show all devices\") and click Have Disk\n3. Browse to this file (path already copied, just paste):\n   {inf}\n4. Pick \"Android Bootloader Interface\" (for Fastboot); for ADB in the system pick \"Android ADB Interface\"\n5. Press Yes at the warning, then run fastboot devices to confirm",
    "手動綁定驅動": "Bind driver manually",
    "要幫你開啟「裝置管理員」和驅動資料夾嗎？": "Open Device Manager and the driver folder for you?",
    "❌ 無法開啟裝置管理員：{e}": "❌ Couldn't open Device Manager: {e}",
    "✅ 必要檔案齊全，可以開始刷機": "✅ All required files are ready",
    "剛剛拖入 {t} 個檔案：{o} 個已歸類": "Just dropped {t} file(s): {o} sorted",
    "❌ 還缺少：{n}": "❌ Still missing: {n}",
    "⚠️ 檔案都有了，但有 {c} 項需要確認（見上方標示）": "⚠️ All files are present, but {c} item(s) need a check (marked above)",
    "✅ ROM 已就緒。沒有選前置鏡像：若手機已經在 Recovery 可直接 Sideload，否則請先放 recovery / boot 鏡像": "✅ ROM is ready. No pre-flash images selected: if the phone is already in Recovery you can sideload now, otherwise add a recovery / boot image first",
    "❓ Sideload 說明": "❓ Sideload guide",
    "；{b} 個沒辦法歸類（{n}）": "; {b} could not be sorted ({n})",
    "壓縮檔內有鏡像": "Images inside the archive",
    "{z} 不是 ROM，但裡面有這些鏡像：\n\n{n}\n\n要解壓出來並自動填入對應欄位嗎？\n（選「否」會把它當成 Magisk / KSU 附加元件）": "{z} is not a ROM, but it contains these images:\n\n{n}\n\nExtract them and fill in the matching fields?\n(Choose No to treat it as a Magisk / KSU add-on)",
    "📖 什麼是 Sideload？": "📖 What is Sideload?",
    "Sideload 是「由電腦把 ROM 的 .zip 檔，透過 USB 線直接傳給手機的 Recovery 去安裝」。\n不需要先把 ROM 複製進手機儲存空間；手機停在 Recovery 的「Apply from ADB」畫面，等電腦送檔案過來。": "Sideload sends the ROM .zip from your computer over USB straight to the phone's Recovery, which installs it.\nYou don't copy the ROM onto the phone first; the phone waits on the Recovery \"Apply from ADB\" screen for the computer to send the file.",
    "✅ 開始前先確認": "✅ Check before you start",
    "• Bootloader 已解鎖，而且手機已經刷好可以 Sideload 的 Recovery（步驟 1 的鏡像）\n• 電腦偵測得到手機；偵測不到請先到「裝置工具」按「🔌 檢查 / 安裝 USB 驅動」\n• ROM 要符合手機機型（程式會比對，不符會警告）\n• 手機電量 50% 以上，並使用品質好的 USB 線（建議插機殼後方的 USB 孔）\n• 重要資料先備份：依 ROM 說明做 Format Data 會清空手機": "• The bootloader is unlocked and the phone already has a Recovery that supports sideload (the images from step 1)\n• The computer can see the phone; if not, open the Tools tab and press \"🔌 Check / install USB driver\"\n• The ROM must match your phone model (the tool compares them and warns on a mismatch)\n• Battery above 50% and a good USB cable (use a port on the back of the PC)\n• Back up important data: Format Data, if your ROM asks for it, wipes the phone",
    "🪜 操作步驟": "🪜 Steps",
    "1. 手機進入 Recovery（步驟 1 刷完鏡像後按「2. Fastboot 重啟進 Recovery」）\n2. 如果 ROM 說明要求，先在 Recovery 選「Factory reset → Format data / Factory reset」（會清除資料）\n3. 在 Recovery 選「Apply update → Apply from ADB」，畫面會出現 Now send the package… 的提示\n4. 回到本程式，上方狀態變成「🟣 Sideload 模式」後，按「3. 開始 ADB Sideload 刷入 ROM」\n5. 若手機跳出簽名驗證警告（Signature verification failed），第三方 ROM 這是正常的，選 Yes / Install anyway\n6. 等進度條跑完；下方會顯示已用時間、剩餘時間與傳輸速度\n7. 刷完之後：\n    • 不刷 Root：按「5. 重啟進入系統」\n    • 要刷 Magisk / KernelSU：先按「4a. 重啟至 Recovery」切換到新系統所在的槽位，再選一次 Apply from ADB，然後按「4b」": "1. Boot the phone into Recovery (after step 1, press \"2. Fastboot reboot to Recovery\")\n2. If your ROM instructions say so, choose \"Factory reset → Format data / Factory reset\" in Recovery (this erases data)\n3. In Recovery choose \"Apply update → Apply from ADB\"; a \"Now send the package…\" message appears\n4. Back in this tool, once the status at the top shows \"🟣 Sideload mode\", press \"3. ADB sideload the ROM\"\n5. If the phone shows a signature warning (Signature verification failed), that is normal for third-party ROMs; choose Yes / Install anyway\n6. Wait for the progress bar; elapsed time, time left and speed are shown below it\n7. Afterwards:\n    • No root: press \"5. Reboot system\"\n    • Magisk / KernelSU: press \"4a. Reboot to Recovery\" first to switch to the slot of the new system, choose Apply from ADB again, then press \"4b\"",
    "⏳ 進度怎麼看": "⏳ Reading the progress",
    "• 傳輸的百分比是手機向電腦要資料的進度。有些機型會停在 47% 或 94% 很久，那是手機在驗證與安裝，不是當機\n• 看到 Total xfer: 1.00x 就是傳輸完成；最後以手機畫面的 Install completed 為準\n• 大型 ROM 通常需要數分鐘到十幾分鐘，速度受 USB 線與孔位影響很大\n• 最後一行出現 adb: failed to read command: Success 通常是正常結束": "• The percentage is how much the phone has requested from the computer. Some models sit at 47% or 94% for a long time; the phone is verifying and installing, it hasn't frozen\n• Total xfer: 1.00x means the transfer is complete; the phone showing Install completed is the final word\n• Large ROMs usually take a few minutes to over ten; the cable and port matter a lot for speed\n• A last line of adb: failed to read command: Success is usually a normal ending",
    "🛠 常見問題": "🛠 Troubleshooting",
    "• 找不到裝置 / 一直停在 0%：手機沒有停在「Apply from ADB」畫面、USB 驅動沒裝好，或線材 / 孔位不良\n• 手機顯示 Installation aborted、Error 7：ROM 與機型不符，或版本比目前系統舊（被擋降級）\n• 卡住超過 10 分鐘沒有任何變化：看手機畫面，必要時按「⏹ 停止」，重新進入 Apply from ADB 再試\n• 刷完開機一直卡在 Logo：多半需要 Format Data 後重刷\n• 「payload.bin」不能單獨 Sideload，請選整個 ROM 的 .zip": "• Device not found / stuck at 0%: the phone isn't on the \"Apply from ADB\" screen, the USB driver isn't installed, or the cable / port is bad\n• Phone shows Installation aborted or Error 7: the ROM doesn't match the model, or it's older than the current system (downgrade blocked)\n• No change for over 10 minutes: look at the phone, press \"⏹ Stop\" if needed, enter Apply from ADB again and retry\n• Stuck on the logo after flashing: usually needs Format Data and a re-flash\n• payload.bin can't be sideloaded on its own; choose the whole ROM .zip",
    "Sideload 刷入 ROM 說明": "Sideload guide",
    "⏹ 已中斷，用時 {t}": "⏹ Interrupted after {t}",
    "必要：ROM 刷機包 (.zip)，沒有它無法 Sideload": "Required: the ROM package (.zip); without it nothing can be sideloaded",
    "找不到檔案：{n}": "File not found: {n}",
    "選填，不刷 Root 可略過": "Optional; skip it if you don't want root",
    "📥 把鏡像 (.img)、ROM (.zip)、Magisk / KSU 或整個資料夾，拖到這裡（拖到視窗任何位置都可以）": "📥 Drop images (.img), the ROM (.zip), Magisk / KSU or a whole folder here (anywhere on the window works)",
    "程式會依檔名與檔案內容自動歸類到對應欄位，下面清單會顯示已放入與還缺少的檔案。": "Files are sorted into the right fields by name and by content; the list below shows what is in place and what is still missing.",
    "選擇放有鏡像 / ROM 的資料夾": "Choose the folder with the images / ROM",
    "無法辨識這是哪個分割區（檔名與內容都看不出來），請手動選擇欄位": "Can't tell which partition this is (neither name nor content says), please pick the field manually",
    "✅ 手機已在 Sideload 模式（Apply from ADB），可以按下按鈕開始傳送。": "✅ The phone is in Sideload mode (Apply from ADB); press the button to start sending.",
    "還沒選 ROM 刷機包 (.zip)：請在上方「ROM 刷機包」欄位選擇，或把檔案拖進視窗。": "No ROM package (.zip) selected yet: choose one in the \"ROM package\" field above, or drop the file onto the window.",
    "手機還沒進入 Sideload 模式": "The phone isn't in Sideload mode yet",
    "目前偵測到：{m}\n\nSideload 需要手機停在 Recovery 的「Apply update → Apply from ADB」畫面，否則 adb 會回報找不到裝置。\n\n是：看操作說明\n否：仍然嘗試傳送\n取消：先不要": "Detected now: {m}\n\nSideload needs the phone on the Recovery \"Apply update → Apply from ADB\" screen, otherwise adb reports no device.\n\nYes: show the guide\nNo: try to send anyway\nCancel: not now",
    "⏱ 共用時 {t}": "⏱ Took {t}",
    "⏱ 已用 {t}": "⏱ Elapsed {t}",
    "選填，沒選就不刷": "Optional; not flashed if empty",
    "ROM 刷機包": "ROM package",
    "📂 掃描資料夾 {d}：找到 {n} 個可用檔案": "📂 Scanned folder {d}: found {n} usable file(s)",
    "（依檔案內容判斷）": "(detected from file contents)",
    "→ 修補後鏡像": "→ patched image",
    "→ ROM 刷機包": "→ ROM package",
    "👉 手機在 Recovery：請選「Apply update → Apply from ADB」，畫面出現後這裡會變成可以開始。": "👉 The phone is in Recovery: choose \"Apply update → Apply from ADB\"; once that screen shows, this turns ready.",
    "💡 進度停在 47% 或 94% 很久是正常的（手機在驗證 / 安裝），看到 Total xfer: 1.00x 才是傳輸完成。": "💡 Sitting at 47% or 94% for a long time is normal (the phone is verifying / installing); Total xfer: 1.00x means the transfer is done.",
    "平均 {s}": "avg {s}",
    "剩餘約 {t}": "about {t} left",
    "剩餘 計算中…": "time left: calculating…",
    "🚀 {s}": "🚀 {s}",
    "{i}　⚠️ payload.bin 不能直接 Sideload，請選整個 .zip": "{i}  ⚠️ payload.bin can't be sideloaded directly, choose the whole .zip",
    "Magisk / KSU 或修補檔": "Magisk / KSU or a patched image",
    "📂 掃描資料夾": "📂 Scan folder",
    "🧹 全部清空": "🧹 Clear all",
    "Root (Magisk / KSU / 修補檔)": "Root (Magisk / KSU / patched)",
    "vbmeta 不在前置鏡像清單，已略過": "vbmeta isn't in the pre-flash list, skipped",
    "不是檔案，已略過": "not a file, skipped",
    "也像 ROM，但已選較大的那個，這個略過": "looks like a ROM too, but the larger one was chosen; skipped",
    "解壓失敗：{e}": "Extraction failed: {e}",
    "👉 手機在系統中：先按「4a. 重啟至 Recovery」，再選「Apply update → Apply from ADB」。": "👉 The phone is booted into the system: press \"4a. Reboot to Recovery\" first, then choose \"Apply update → Apply from ADB\".",
    "ROM 類型：A/B 更新包 (payload.bin)。刷完會自動切到另一個槽位，要刷 Root 請先按 4a 重啟 Recovery。": "ROM type: A/B update package (payload.bin). It switches to the other slot when done; for root, press 4a to reboot Recovery first.",
    "ROM 類型：傳統 Recovery 刷機包 (update-binary)。刷完可直接重啟。": "ROM type: classic Recovery package (update-binary). You can reboot right after.",
    "⚠️ 這是單獨的 payload.bin，無法直接 Sideload，請改選整個 ROM 的 .zip。": "⚠️ This is a bare payload.bin and can't be sideloaded directly; choose the whole ROM .zip instead.",
    "ADB Sideload 中斷": "ADB Sideload interrupted",
    "關閉": "Close",
    "{i}　⚠️ 內容看起來是 {k}，不是 {p}": "{i}  ⚠️ Contents look like {k}, not {p}",
    "{i}　⚠️ 看起來不是 ROM 刷機包": "{i}  ⚠️ Doesn't look like a ROM package",
    "　⚠️ 適用 {t}，目前是 {c}": "  ⚠️ For {t}, but the device is {c}",
    "{k} 欄位已有檔案，無法確定這個是哪一個，請手動放入": "The {k} field already has a file and this one can't be told apart; please place it manually",
    "→ Magisk / KSU": "→ Magisk / KSU",
    "→ {k}.img（已從壓縮檔解出）": "→ {k}.img (extracted from the archive)",
    "👉 手機在 Fastboot：先按「2. Fastboot 重啟進 Recovery」，再選「Apply update → Apply from ADB」。": "👉 The phone is in Fastboot: press \"2. Fastboot reboot to Recovery\" first, then choose \"Apply update → Apply from ADB\".",
    "⚪ 尚未偵測到手機：請接上 USB，手機進入 Recovery 的「Apply from ADB」畫面。不確定怎麼做可按「❓ Sideload 說明」。": "⚪ No phone detected: connect USB and put the phone on the Recovery \"Apply from ADB\" screen. Press \"❓ Sideload guide\" if unsure.",
    "{i}　⚠️ 內容看起來是 init_boot，請確認": "{i}  ⚠️ Contents look like init_boot, please check",
    "{i}　⚠️ 內容看起來是 boot，請確認": "{i}  ⚠️ Contents look like boot, please check",
    "傳送 {s}": "send {s}",
    "寫入 {s}": "write {s}",
    "{i}　⚠️ 檔案格式不像 Android 鏡像": "{i}  ⚠️ Doesn't look like an Android image",
    "→ 附加元件（不是 ROM 包，已放到 Magisk / KSU 欄位）": "→ add-on (not a ROM, put in the Magisk / KSU field)",
    "不支援的檔案類型": "unsupported file type",
    "APK 已略過（資料夾掃描不安裝 APK）": "APK skipped (folder scans don't install APKs)",
    "輸入指令，例如 adb devices、fastboot getvar all（help 查看說明，↑↓ 翻歷史）": "Type a command, e.g. adb devices, fastboot getvar all (help for help, ↑↓ history)",
    "系統 (ADB)": "System (ADB)",
    "這個功能需要手機在「{need}」模式。\n目前狀態：{now}": "This needs the phone in \"{need}\" mode.\nCurrent state: {now}",
    "🚀 新手": "🚀 Easy",
    "① 連接手機": "① Connect phone",
    "偵測手機並讀取資訊。安全，不會改動手機。": "Detects the phone and reads its info. Safe, changes nothing.",
    "② 取出 boot 並修補": "② Extract & patch boot",
    "從 ROM 取出 boot，推到手機用 Magisk 修補。安全，還沒有刷入。": "Extract boot from the ROM and patch it with Magisk on the phone. Safe, nothing is flashed yet.",
    "③ 刷入修補檔": "③ Flash patched boot",
    "⚠ 會寫入手機。刷入前會再確認。": "⚠ Writes to the phone. You will be asked to confirm first.",
    "連接手機": "Connect phone",
    "取得並修補 boot": "Get & patch boot",
    "刷入": "Flash",
    "先用 USB 線接上手機，並在手機上允許 USB 偵錯。": "Connect the phone with a USB cable and allow USB debugging on it.",
    "手機已連線。下一步：選 ROM 取出 boot，推到手機用 Magisk 修補。": "Phone connected. Next: pick the ROM, extract boot and patch it with Magisk on the phone.",
    "修補完成。最後一步：把修補好的 boot 刷回手機。": "Patched. Last step: flash the patched boot back to the phone.",
    "🛟 一直重開？救援": "🛟 Bootloop? Rescue",
    "🧰 進階功能（完整刷機、工具、App）": "🧰 Advanced (full flash, tools, apps)",
    "顏色說明：藍＝安全（只讀取、不改手機）\u3000紅＝會寫入手機\u3000橘＝救援\u3000灰＝說明或進階": "Colors: blue = safe (read-only)  red = writes to the phone  orange = rescue  gray = help/advanced",
    '② 取出 boot 並推到手機': '② Extract boot & push to phone',
    '從 ROM 取出 boot 推到手機，再用手機上的 Magisk 修補。安全，還沒有刷入。': 'Extract boot from the ROM, push it to the phone, then patch it with Magisk there. Safe, nothing is flashed yet.',
    '歡迎使用': 'Welcome',
    '第一次使用？照「🚀 新手」首頁三步驟走就好：\n\n① 連接手機：USB 線接上，手機允許 USB 偵錯\n② 選 ROM → 取出 boot 並推到手機，用 Magisk 修補\n③ 刷入修補檔（刷入前會再讓你確認）\n\n顏色：藍＝安全、紅＝會寫入手機、橘＝救援。\n一直重開？按「🛟 一直重開？救援」。': 'First time? Just follow the three steps on the 🚀 Easy tab:\n\n① Connect: plug in USB and allow USB debugging on the phone\n② Pick the ROM → extract boot and push it to the phone, patch it with Magisk\n③ Flash the patched file (you\'ll be asked to confirm first)\n\nColors: blue = safe, red = writes to the phone, orange = rescue.\nBootloop? Press "🛟 Bootloop? Rescue".',
    '選擇 ROM': 'Choose ROM',
    'ROM 檔案：': 'ROM file:',
    '選擇手機目前裝的那版 ROM（.zip 或 payload.bin）': 'Pick the ROM version currently on the phone (.zip or payload.bin)',
    '即將刷入：\n分割區：{p}\n檔案：{f}（{m:.1f} MB）': 'About to flash:\nPartition: {p}\nFile: {f} ({m:.1f} MB)',
    '確定要刷入嗎？刷壞可用「🛟 救援」刷回原廠。': 'Flash now? If it goes wrong, "🛟 Rescue" flashes the original back.',
    '⚠ 有幾點要注意：\n{w}': '⚠ Things to note:\n{w}',
    '📥 從手機提取目前 boot': '📥 Extract current boot from phone',
    '從手機提取 boot': 'Extract boot from phone',
    'Fastboot 模式讀不出分割區內容。\n\n請開機進系統（手機需已 Root）或進 Recovery 再試；沒有 Root 的話，請用「② 取出 boot 並推到手機」從 ROM 取得原廠 boot。': 'Fastboot mode cannot read partitions.\n\nBoot into the system (rooted phone) or Recovery and try again. Without root, use "② Extract boot & push to phone" to get the stock boot from the ROM.',
    '📥 已提取目前的 {p}：{f}': '📥 Extracted the current {p}: {f}',
    '提取完成': 'Extraction done',
    '已從手機提取目前的 {p}.img：\n{f}\n\n注意：這是手機「現在」的 {p}。如果手機已經 Root，這份就是修補過的，不能當原廠救援檔；原廠檔請從 ROM 取出。': "Extracted the phone's current {p}.img:\n{f}\n\nNote: this is the {p} on the phone right now. If the phone is already rooted it is the patched one and cannot serve as the stock rescue file; get the stock file from the ROM.",
    '❌ 提取發生錯誤：{e}': '❌ Extraction error: {e}',
    '📥 嘗試用 fastboot fetch 讀出 {p}{s}（不需 Root，只有部分機型支援）': '📥 Trying fastboot fetch for {p}{s} (no root needed, only some devices support it)',
    '✅ 已提取：{f}（{s:.1f} MB）': '✅ Extracted: {f} ({s:.1f} MB)',
    '❌ 這支手機的 Fastboot 不支援讀出分割區：{e}': "❌ This phone's Fastboot cannot read partitions: {e}",
    '這支手機的 Fastboot 不支援 fetch（多數機型只能寫入）。\n\n請改用：\n• 開機進系統（手機需已 Root）或進 Recovery 再提取\n• 沒有 Root：用「② 取出 boot 並推到手機」從 ROM 取得 boot': 'This phone\'s Fastboot does not support fetch (most devices are write-only).\n\nInstead:\n• Boot into the system (rooted) or Recovery and extract there\n• No root: use "② Extract boot & push to phone" to get boot from the ROM',
    '🔓 我要 Root（系統不變）': '🔓 I want Root (keep system)',
    '📦 我要刷 ROM（換系統）': '📦 I want to flash a ROM (new system)',
    '選擇要刷入的 ROM 刷機包（.zip）': 'Choose the ROM package to flash (.zip)',
    '② 重啟到 Recovery': '② Reboot to Recovery',
    '讓手機進 Recovery，再選「Apply update → Apply from ADB」停在 Sideload 畫面。不會改動資料。': 'Boots the phone into Recovery; then choose "Apply update → Apply from ADB" to reach the Sideload screen. Changes no data.',
    '③ Sideload 刷入 ROM': '③ Sideload the ROM',
    '⚠ 整包換系統，原本的 Root 會消失。刷入前會檢查機型與電量。': '⚠ Replaces the whole system; existing root is lost. Model and battery are checked first.',
    '第一次使用？在「🚀 新手」首頁最上面先選要做什麼：\n\n🔓 我要 Root（系統不變）：① 連接手機 → ② 取出 boot 推到手機用 Magisk 修補 → ③ 刷入修補檔\n\n📦 我要刷 ROM（換系統）：① 連接手機 → ② 選 ROM、重啟到 Recovery → ③ Sideload 刷入\n\n顏色：藍＝安全、紅＝會寫入手機、橘＝救援。\n一直重開？按「🛟 一直重開？救援」。': 'First time? At the top of the 🚀 Easy tab, choose what you want to do:\n\n🔓 I want Root (keep system): ① Connect → ② Extract boot, push it to the phone and patch with Magisk → ③ Flash the patched file\n\n📦 I want to flash a ROM (new system): ① Connect → ② Pick the ROM, reboot to Recovery → ③ Sideload it\n\nColors: blue = safe, red = writes to the phone, orange = rescue.\nBootloop? Press "🛟 Bootloop? Rescue".',
    '選 ROM、進 Recovery': 'Pick ROM, enter Recovery',
    'Sideload 刷入': 'Sideload',
    '刷入修補檔': 'Flash patched file',
    '重啟到 Recovery': 'Reboot to Recovery',
    '手機已經在 Sideload 畫面，可以直接按「③ Sideload 刷入 ROM」。': 'The phone is already on the Sideload screen; press "③ Sideload the ROM".',
    '📦 刷 ROM：整包換系統（升級、降級或換成其他 ROM），原本的 Root 會消失，有些 ROM 需要清除資料。要連 Recovery、Root 一起刷，請用「⚡ 刷機」分頁的一鍵流程。': '📦 Flash ROM: replace the whole system (upgrade, downgrade or switch ROM). Existing root is lost and some ROMs need a data wipe. To flash Recovery and root together, use the one-click flow on the ⚡ Flash tab.',
    '🔓 刷 Root：取得 Root 權限，手機系統與資料都不變，只修補並刷入 boot。要換系統請切到「📦 我要刷 ROM」。': '🔓 Root: gain root access while keeping the system and data; only boot is patched and flashed. To change the system, switch to "📦 I want to flash a ROM".',
    '手機已連線。下一步：選要刷入的 ROM 刷機包（.zip）。': 'Phone connected. Next: choose the ROM package (.zip) to flash.',
    'ROM 已選好。下一步：按「② 重啟到 Recovery」，在手機選「Apply update → Apply from ADB」。': 'ROM chosen. Next: press "② Reboot to Recovery" and choose "Apply update → Apply from ADB" on the phone.',
    '手機已在 Sideload 畫面。最後一步：按「③ Sideload 刷入 ROM」。': 'The phone is on the Sideload screen. Last step: press "③ Sideload the ROM".',
    '系統更新（OTA）會換掉 boot，Root 就會消失。兩種做法：\n\n方法 A（還沒重開機時，A/B 機型最快）：\n1. 系統更新下載安裝完，先不要按「重新啟動」\n2. 打開 Magisk → 安裝 → 選「安裝到未使用的槽位（OTA 後）」\n3. 完成後在 Magisk 按重新啟動，更新完 Root 還在\n\n方法 B（已經重開機、Root 不見了）：\n1. 下載「更新後這一版」的完整 ROM（版本要和手機現在一樣）\n2. 回到新手首頁「🔓 我要 Root」，選這個 ROM\n3. 照 ① ② ③ 重新修補並刷入 boot\n\n⚠ 用舊版 ROM 的 boot 刷到新系統，很容易一直重開。': 'A system update (OTA) replaces boot, so root is lost. Two ways to get it back:\n\nMethod A (before rebooting, fastest on A/B devices):\n1. Let the update download and install, but do not tap "Restart" yet\n2. Open Magisk → Install → "Install to inactive slot (after OTA)"\n3. Reboot from Magisk; root survives the update\n\nMethod B (already rebooted, root is gone):\n1. Download the full ROM of the new version (must match the phone exactly)\n2. Go to the Easy tab "🔓 I want Root" and pick that ROM\n3. Follow ① ② ③ to patch and flash boot again\n\n⚠ Flashing an old ROM\'s boot onto the new system often causes a bootloop.',
    '🛡️ 備份基頻／IMEI': '🛡️ Back up modem / IMEI',
    '💡 這支手機還沒備份過基頻／IMEI。刷壞時 IMEI 可能消失，建議先取消，在系統（需 Root）或 Recovery 按「🛡️ 備份基頻／IMEI」。': '💡 This phone has no modem / IMEI backup yet. A bad flash can wipe the IMEI; consider cancelling and pressing "🛡️ Back up modem / IMEI" in the system (rooted) or Recovery first.',
    '系統更新後重新 Root': 'Re-root after a system update',
    '📦 解壓線刷包到：{d}（檔案很大，請稍候）': '📦 Extracting the fastboot ROM to: {d} (large file, please wait)',
    '解壓完成': 'Extraction finished',
    '把基頻與 IMEI 相關分割區（modemst、fsg、persist、efs、nvram…）存到電腦。刷壞時 IMEI 消失，可以用「從備份還原」刷回': 'Save the modem and IMEI partitions (modemst, fsg, persist, efs, nvram…) to the PC. If the IMEI is lost, flash them back with "Restore from backup"',
    '備份基頻／IMEI': 'Back up modem / IMEI',
    '🔁 這支手機的系統版本變了，上次刷的 Root 可能已經消失。要重新 Root，請按新手首頁的「🔁 系統更新後重新 Root」。\n   上次：{a}\n   現在：{b}': '🔁 This phone\'s system version changed, so the root you flashed may be gone. To re-root, press "🔁 Re-root after a system update" on the Easy tab.\n   Before: {a}\n   Now: {b}',
    '刷入線刷包': 'Flash fastboot ROM',
    '選擇線刷包': 'Choose a fastboot ROM',
    '📦 使用已解壓的資料夾：{d}': '📦 Using the already extracted folder: {d}',
    '❌ 磁碟空間不足：解壓約需 {n:.1f} GB，剩 {r:.1f} GB': '❌ Not enough disk space: extraction needs about {n:.1f} GB, {r:.1f} GB left',
    '要保留手機資料嗎？\n\n是：保留資料（只換系統）\n否：清除全部資料（換成不同 ROM、降級或救磚時建議）\n取消：先不要刷': "Keep the phone's data?\n\nYes: keep data (replace the system only)\nNo: wipe all data (recommended for a different ROM, downgrade or unbricking)\nCancel: don't flash now",
    '過程中不要拔線，也不要碰手機。上鎖 Bootloader 的指令會自動略過。確定要刷入嗎？': 'Do not unplug or touch the phone during flashing. Bootloader lock commands are skipped automatically. Flash now?',
    '\n=== 開始刷入線刷包（{n} 個步驟）===': '\n=== Flashing fastboot ROM ({n} steps) ===',
    '✅ 線刷包刷入完成': '✅ Fastboot ROM flashed',
    '🎉 線刷包刷入完成，手機正在重新開機。第一次開機比較久（5～10 分鐘）是正常的。': '🎉 Fastboot ROM flashed; the phone is rebooting. The first boot can take 5–10 minutes.',
    '❌ 刷入線刷包發生錯誤：{e}': '❌ Fastboot ROM flashing error: {e}',
    '手上的是「線刷包」（小米 .tgz、Pixel 原廠映像 .zip，裡面有 flash_all）？不用進 Recovery，在 Fastboot 直接刷：': 'Have a fastboot ROM (Xiaomi .tgz, Pixel factory image .zip with flash_all inside)? Flash it directly in Fastboot, no Recovery needed:',
    '🧰 刷入線刷包': '🧰 Flash fastboot ROM',
    '🛡️ 備份基頻／IMEI（刷機前建議）': '🛡️ Back up modem / IMEI (before flashing)',
    '🔁 系統更新後重新 Root': '🔁 Re-root after a system update',
    '用方法 B：選新版 ROM': 'Method B: pick the new ROM',
    '線刷包': 'Fastboot ROM',
    '解壓線刷包': 'Extracting fastboot ROM',
    '❌ 找不到 flash_all 腳本，這不是線刷包（Fastboot ROM）。卡刷包請用「③ Sideload 刷入 ROM」。': '❌ No flash_all script found; this is not a fastboot ROM. For a recovery ROM use "③ Sideload the ROM".',
    '⏹ 已取消刷入線刷包': '⏹ Fastboot ROM flashing cancelled',
    '❌ 線刷包裡找不到可用的 flash_all 腳本': '❌ No usable flash_all script in the fastboot ROM',
    '❌ 腳本裡沒有找到刷入指令：{s}': '❌ No flash commands found in the script: {s}',
    '❌ 線刷包不完整，缺少檔案：\n{m}': '❌ The fastboot ROM is incomplete; missing files:\n{m}',
    '刷入線刷包前確認': 'Confirm fastboot ROM flashing',
    '刷入線刷包 {i}/{n}': 'Flashing fastboot ROM {i}/{n}',
    '🛡️ 基頻／IMEI 已備份：{f}\n   請把這個資料夾另外存一份（雲端或隨身碟）。IMEI 消失時，到「裝置工具 → 從備份還原」選這個資料夾刷回。': '🛡️ Modem / IMEI backed up: {f}\n   Keep a second copy of this folder (cloud or USB drive). If the IMEI is lost, use "Device tools → Restore from backup" with this folder.',
    '❌ 沒有偵測到 Fastboot 裝置。請手動進入 Fastboot（關機後按住 電源＋音量下）再試一次。': '❌ No Fastboot device found. Enter Fastboot manually (power off, then hold power + volume down) and try again.',
    '機型不符': 'Model mismatch',
    '這個線刷包是給「{a}」用的，但手機是「{b}」。\n刷錯機型很可能變磚，已停止。': 'This fastboot ROM is for "{a}", but the phone is "{b}".\nFlashing the wrong model can brick it, so flashing was stopped.',
    '❌ 機型不符（線刷包 {a}／手機 {b}），已停止': '❌ Model mismatch (ROM {a} / phone {b}); stopped',
    '❌ 這一步失敗，已停止：fastboot {c}\n   手機還在 Fastboot，可以排除問題後再刷一次。': '❌ This step failed, stopped: fastboot {c}\n   The phone is still in Fastboot; fix the problem and flash again.',
    '即將用線刷包刷入：\n腳本：{s}\n機型：{p}\n步驟：刷入 {n} 個檔案，{d}': 'About to flash the fastboot ROM:\nScript: {s}\nModel: {p}\nSteps: flash {n} files, {d}',
    '⏳ 等待手機重新進入 Fastboot...': '⏳ Waiting for the phone to return to Fastboot...',
    '❌ 手機沒有回到 Fastboot，已停止。重新進入 Fastboot 後可以再刷一次。': '❌ The phone did not return to Fastboot; stopped. Enter Fastboot again and retry.',
    '⚠️ 清除 {p} 失敗，繼續下一步（有些機型沒有這個分割區）': '⚠️ Erasing {p} failed; continuing (some devices lack this partition)',
    '（腳本沒有寫機型）': '(not specified in the script)',
    '保留資料': 'keep data',
    '⚠ 會清除全部資料': '⚠ wipes all data',
    '全選': 'Select all',
    '複製全部': 'Copy all',
    '✂ 剪下': '✂ Cut',
    '📥 貼上': '📥 Paste',
    '清除': 'Clear',
    '放到命令列': 'Put in command line',
    '手機開不了機：刷回原廠 boot': "Phone won't boot: flash the stock boot back",
    '偵測不到手機時的檢查清單': 'Checklist when the phone is not detected',
    '🛡️ 備份 IMEI': '🛡️ Back up IMEI',
    '刷機前建議：備份基頻與 IMEI 相關分割區（需 Root 或 Recovery）': 'Recommended before flashing: back up the modem and IMEI partitions (root or Recovery needed)',
    '🔁 更新後重新 Root': '🔁 Re-root after update',
    '系統更新（OTA）後 Root 不見了怎麼辦': 'What to do when root is gone after a system update (OTA)',
    '🧰 進階功能': '🧰 Advanced',
    '完整刷機、裝置工具、App 管理': 'Full flashing, device tools, app manager',
    '📦 整包換系統：原本的 Root 會消失，有些 ROM 要清資料；要連 Root 一起刷用「⚡ 刷機」的一鍵流程。': '📦 Replace the whole system: existing root is lost and some ROMs need a data wipe. To flash root too, use the one-click flow on ⚡ Flash.',
    '🔓 取得 Root：手機系統和資料都不變，只修補並刷入 boot。要換系統請選「📦 我要刷 ROM」。': '🔓 Get root: the system and data stay; only boot is patched and flashed. To change the system, pick "📦 I want to flash a ROM".',
    '線刷包（小米 .tgz、Pixel 原廠映像）：在 Fastboot 直接刷，不用進 Recovery': 'Fastboot ROM (Xiaomi .tgz, Pixel factory image): flash in Fastboot, no Recovery needed',
    '📂 {p}：{n} 個項目': '📂 {p}: {n} items',
    '📁 檔案': '📁 Files',
    '在電腦上看手機畫面，用滑鼠鍵盤操作（scrcpy，第一次使用會自動下載）': 'Show and control the phone screen on the PC (scrcpy, downloaded automatically the first time)',
    '⚠️ 讀不到這個資料夾：{e}': '⚠️ Cannot read this folder: {e}',
    '📁 已建立：{p}': '📁 Created: {p}',
    '✏️ 已重新命名：{a} → {b}': '✏️ Renamed: {a} → {b}',
    '🗑️ 已刪除 {n} 個項目': '🗑️ Deleted {n} items',
    '螢幕投影': 'Screen mirroring',
    '要用哪一種方式？': 'Which mode?',
    '🖥️ 已開啟手機畫面視窗（關掉視窗就結束）': '🖥️ Phone screen window opened (close it to stop)',
    '🖥️ 投影': '🖥️ Mirror',
    '用 Fastboot 刷 payload.bin': 'Flash payload.bin with Fastboot',
    '名稱': 'Name',
    '大小': 'Size',
    '修改時間': 'Modified',
    '💡 雙擊資料夾進入；雙擊檔案會下載並打開；也可以把電腦的檔案直接拖進來上傳': '💡 Double-click a folder to open it; double-click a file to download and open it; drag files from the PC here to upload',
    '下載到電腦': 'Download to PC',
    '請先在清單選擇要下載的檔案或資料夾（可以按住 Ctrl 多選）。': 'Select the files or folders to download first (hold Ctrl to select several).',
    '存到電腦的哪個資料夾？': 'Save to which folder on the PC?',
    '重新命名': 'Rename',
    '請選擇一個要重新命名的項目。': 'Select one item to rename.',
    '新名稱（原本：{n}）：': 'New name (was: {n}):',
    '刪除': 'Delete',
    '確定要從手機刪除這 {n} 個項目嗎？資料夾會連同裡面的檔案一起刪除，刪了救不回來。\n\n{l}': 'Delete these {n} items from the phone? Folders are deleted with everything inside, and this cannot be undone.\n\n{l}',
    '手機畫面 - 刷機小幫手': 'Phone screen - FlasherTool',
    '要刷入目前選的 ROM 嗎？\n{f}\n\n選「否」可以改選其他檔案。': 'Flash the currently selected ROM?\n{f}\n\nChoose "No" to pick another file.',
    '選擇完整 ROM（含 payload.bin）': 'Choose a full ROM (with payload.bin)',
    '\n📦 讀取 payload：{f}': '\n📦 Reading payload: {f}',
    '要保留手機資料嗎？\n\n是：保留資料（同一個 ROM 升級）\n否：清除全部資料（換成不同 ROM、降級或救磚時建議）\n取消：先不要刷': "Keep the phone's data?\n\nYes: keep data (upgrading the same ROM)\nNo: wipe all data (recommended for a different ROM, downgrade or unbricking)\nCancel: don't flash now",
    '會先在電腦解出所有分割區（需要約 {s:.1f} GB 空間），再讓手機進 fastbootd 逐一刷入。過程中不要拔線。確定要開始嗎？': 'All partitions are extracted on the PC first (about {s:.1f} GB of space), then the phone enters fastbootd and each one is flashed. Do not unplug during flashing. Start now?',
    '✅ 全部 {n} 個分割區已解出：{d}': '✅ All {n} partitions extracted: {d}',
    '✅ 刷入完成': '✅ Flashing finished',
    '🎉 完整 ROM 刷入完成，手機正在重新開機。第一次開機比較久（5～10 分鐘）是正常的。\n💡 解出的鏡像在 {d}，確認開機正常後可以刪除。': '🎉 Full ROM flashed; the phone is rebooting. The first boot can take 5–10 minutes.\n💡 The extracted images are in {d}; delete them once the phone boots fine.',
    '❌ 刷入發生錯誤：{e}': '❌ Flashing error: {e}',
    '⬇️ 下載到電腦': '⬇️ Download to PC',
    '⬆️ 上傳檔案': '⬆️ Upload files',
    '📁 新資料夾': '📁 New folder',
    '✏️ 重新命名': '✏️ Rename',
    '🗑️ 刪除': '🗑️ Delete',
    '⚠️ 手機要開機進系統（或在 Recovery）才能管理檔案': '⚠️ The phone must be booted into the system (or Recovery) to manage files',
    '❌ 失敗：{e}': '❌ Failed: {e}',
    '開啟': 'Open',
    '複製路徑': 'Copy path',
    '請先安裝 scrcpy（例如 sudo apt install scrcpy 或 brew install scrcpy），再按一次。': 'Install scrcpy first (e.g. sudo apt install scrcpy or brew install scrcpy), then press again.',
    '第一次使用要下載 scrcpy（開源投影工具，約 10 MB，從 GitHub 官方 Releases 下載）。要下載嗎？': 'The first use needs scrcpy (open-source mirroring tool, about 10 MB, from the official GitHub Releases). Download it now?',
    '錄影存到哪裡？': 'Save the recording where?',
    '❌ 無法啟動 scrcpy：{e}': '❌ Cannot start scrcpy: {e}',
    '❌ scrcpy 結束（返回碼 {rc}）：\n{t}': '❌ scrcpy exited (code {rc}):\n{t}',
    '🌐 下載 {n}（{s:.1f} MB）': '🌐 Downloading {n} ({s:.1f} MB)',
    '✅ scrcpy 已安裝：{d}': '✅ scrcpy installed: {d}',
    '❌ 下載 scrcpy 失敗：{e}': '❌ scrcpy download failed: {e}',
    '只有 payload.bin 的完整 ROM（一加等），Recovery 刷不了時：在 fastbootd 直接刷': 'Full ROM with only payload.bin (OnePlus etc.) that Recovery cannot flash: flash it in fastbootd',
    '📦 Fastboot 刷 payload': '📦 Fastboot payload',
    '🛡️ 防回滾版本：手機 {d}／線刷包 {r}': '🛡️ Anti-rollback version: phone {d} / ROM {r}',
    '❌ payload 裡沒有分割區': '❌ No partitions in the payload',
    '這是「增量更新包」（只有差異），不能整包刷入。\n請下載「完整 ROM」（通常檔案比較大，名稱有 full）。': 'This is an incremental update (differences only) and cannot be flashed as a whole.\nDownload the full ROM (usually larger, often with "full" in its name).',
    '❌ 增量更新包不能用 Fastboot 整包刷入': '❌ Incremental updates cannot be flashed with Fastboot',
    '❌ 這個 payload 用到目前不支援的格式：{k}': '❌ This payload uses an unsupported format: {k}',
    '這個 ROM 是給「{a}」用的，但手機是「{b}」。\n刷錯機型很可能變磚，已停止。': 'This ROM is for "{a}", but the phone is "{b}".\nFlashing the wrong model can brick it, so flashing was stopped.',
    '❌ 機型不符（ROM {a}／手機 {b}），已停止': '❌ Model mismatch (ROM {a} / phone {b}); stopped',
    '⏹ 已取消': '⏹ Cancelled',
    '刷入前確認': 'Confirm before flashing',
    '📤 解出 {p}（{s:.0f} MB）': '📤 Extracting {p} ({s:.0f} MB)',
    '🔄 這支手機使用動態分割區，切換到 fastbootd（使用者空間 Fastboot）...': '🔄 This phone uses dynamic partitions; switching to fastbootd (userspace Fastboot)...',
    '刷入 {p}（{i}/{n}）': 'Flashing {p} ({i}/{n})',
    '🔄 有 {n} 個分割區在 fastbootd 刷不進去，改回 Bootloader 再試：{p}': '🔄 {n} partitions could not be flashed in fastbootd; retrying in the bootloader: {p}',
    '⏳ 等待手機回到 Bootloader...': '⏳ Waiting for the phone to return to the bootloader...',
    '❌ 這些分割區刷入失敗：{p}\n   手機還在 Fastboot，先不要重開機。可以再刷一次，或改用 Recovery 的 Sideload。': "❌ These partitions failed to flash: {p}\n   The phone is still in Fastboot; don't reboot yet. Flash again, or use Recovery sideload instead.",
    '🧹 清除資料（fastboot -w）...': '🧹 Wiping data (fastboot -w)...',
    '✅ 已下載到：{d}': '✅ Downloaded to: {d}',
    '❌ 下載發生錯誤：{e}': '❌ Download error: {e}',
    '選擇要上傳到手機的檔案': 'Choose files to upload to the phone',
    '❌ 上傳發生錯誤：{e}': '❌ Upload error: {e}',
    '新資料夾': 'New folder',
    '資料夾名稱：': 'Folder name:',
    '❌ 找不到 Windows 版 scrcpy，請到 {u} 手動下載。': '❌ No Windows scrcpy found; download it manually from {u}.',
    '防回滾保護': 'Anti-rollback protection',
    '這個線刷包的防回滾版本（{r}）比手機目前的（{d}）舊。\n\n小米手機刷入防回滾版本較舊的 ROM 會直接變磚、只能送修，已停止。\n請改用防回滾版本 ≥ {d} 的 ROM（通常是比較新的版本）。': "This ROM's anti-rollback version ({r}) is older than the phone's ({d}).\n\nFlashing it on a Xiaomi phone hard-bricks the device (service center repair only), so flashing was stopped.\nUse a ROM with anti-rollback version ≥ {d} (usually a newer release).",
    '❌ 防回滾版本較舊（手機 {d}／線刷包 {r}），已停止，避免變磚': '❌ Older anti-rollback version (phone {d} / ROM {r}); stopped to avoid a brick',
    '❌ 磁碟空間不足：需要 {n:.1f} GB，剩 {r:.1f} GB': '❌ Not enough disk space: {n:.1f} GB needed, {r:.1f} GB left',
    '解出分割區': 'Extracting partitions',
    '⏳ 等待手機進入 fastbootd...': '⏳ Waiting for the phone to enter fastbootd...',
    '❌ 手機沒有進入 fastbootd，已停止。': '❌ The phone did not enter fastbootd; stopped.',
    '⬇️ 下載 {p}': '⬇️ Downloading {p}',
    '⬆️ 上傳 {f} → {t}': '⬆️ Uploading {f} → {t}',
    '✅ 上傳完成（{n} 個）': '✅ Upload finished ({n} files)',
    '下載 scrcpy': 'Downloading scrcpy',
    '❌ 下載失敗：{p}': '❌ Download failed: {p}',
    '❌ 上傳失敗：{f}': '❌ Upload failed: {f}',
    '即將用 Fastboot 刷入完整 ROM：\n檔案：{f}\n分割區：{n} 個，共 {s:.1f} GB\n資料：{d}': 'About to flash the full ROM with Fastboot:\nFile: {f}\nPartitions: {n}, {s:.1f} GB total\nData: {d}',
    '\n機型：{m}': '\nModel: {m}',
    '\n⚠ 這個檔案沒有寫適用機型，請自己確認 ROM 是給這支手機的': "\n⚠ This file doesn't name its target model; make sure the ROM is for this phone",
    '保留': 'keep',
    '⚠ 清除全部資料': '⚠ wipe all data',
    '📱 內部儲存': '📱 Internal storage',
    '⬇️ Download': '⬇️ Download',
    '📷 DCIM': '📷 DCIM',
    '🖼 Pictures': '🖼 Pictures',
    '🧪 /data/local/tmp': '🧪 /data/local/tmp',
    '一般：看畫面＋用滑鼠鍵盤操作': 'Normal: view and control with mouse and keyboard',
    '只看不操作': 'View only',
    '關掉手機螢幕操作（省電、手機螢幕壞掉時）': 'Phone screen off (saves power, broken screens)',
    '錄影存檔（同時顯示畫面）': 'Record to a file (while showing the screen)',
    '💡 adb 回報了錯誤碼，但檔案已經在電腦上：{f}': '💡 adb reported an error code, but the file is on the PC: {f}',
    '⚠️ 部分下載完成（{n} 個失敗），存在：{d}': '⚠️ Partly downloaded ({n} failed), saved in: {d}',
    '💡 adb 回報了錯誤碼，但手機上的檔案大小核對正確，視為成功': '💡 adb reported an error code, but the file size on the phone matches, so it counts as uploaded',
    '⚠️ 上傳完成 {ok} 個，失敗 {n} 個': '⚠️ Uploaded {ok}, failed {n}',
    '逾時': 'Timed out',
    '❌ 下載失敗：{p}（{e}）': '❌ Download failed: {p} ({e})',
    '⚠️ 沒能把手機上的檔名改回來，請手動改回：{a} → {b}': "⚠️ Couldn't rename the file on the phone back; please rename it manually: {a} → {b}",
    '❌ 檔案已傳到手機，但改名失敗：{e}': '❌ The file reached the phone, but renaming it failed: {e}',
    '原始大小': 'Original size',
    '自動': 'Auto',
    '小米／HyperOS 精簡': 'Xiaomi / HyperOS debloat',
    '🧾 問題回報已產生：{p}\n   摘要（版本、手機、最近 25 行日誌）已複製，可以直接貼給我；需要完整資料再附上這個 zip。': '🧾 Problem report created: {p}\n   A summary (versions, phone, last 25 log lines) was copied to the clipboard; attach the zip if full details are needed.',
    '🧾 問題回報（自動存檔＋複製摘要）': '🧾 Problem report (auto-save + copy summary)',
    '🧹 小米／HyperOS 精簡': '🧹 Xiaomi / HyperOS debloat',
    '⏳ 準備拖出的檔案...': '⏳ Preparing files to drag out...',
    '📂 拖到想放的地方就會複製過去': '📂 Drop where you want the copy',
    '（搜尋「{q}」，共 {t} 個）': ' (search "{q}", {t} total)',
    '{l}完成': '{l} finished',
    '方式': 'Mode',
    '畫面大小（長邊）': 'Screen size (long edge)',
    '畫質（位元率）': 'Quality (bit rate)',
    '建議': 'Recommended',
    '可選': 'Optional',
    '⚠️ 檔案超過 200 MB，請用「⬇️ 下載到電腦」': '⚠️ Over 200 MB; use "⬇️ Download to PC"',
    '{l} {n}：{d:.1f}/{t:.1f} MB · {s:.1f} MB/s · 剩 {r:.0f} 秒': '{l} {n}: {d:.1f}/{t:.1f} MB · {s:.1f} MB/s · {r:.0f} s left',
    '要移除這 {n} 個預載 App 嗎？之後可以在這裡按「恢復」裝回來。\n\n{l}': 'Remove these {n} preinstalled apps? You can bring them back here with "Restore".\n\n{l}',
    '沒有需要恢復的 App。': 'Nothing to restore.',
    '要把這 {n} 個被移除的預載 App 裝回來嗎？\n\n{l}': 'Reinstall these {n} removed preinstalled apps?\n\n{l}',
    '🧾 問題回報': '🧾 Report',
    '🧹 小米精簡': '🧹 Debloat',
    '🔍 搜尋這個資料夾': '🔍 Search this folder',
    '把手機的聲音也傳到電腦（Android 11 以上）': 'Forward phone audio to the PC (Android 11+)',
    '投影時手機不休眠': 'Keep the phone awake while mirroring',
    '視窗保持在最上層': 'Keep the window on top',
    '💡 畫面卡頓時，把畫面大小調小、畫質調低。': '💡 If it stutters, lower the size and quality.',
    '🖥️ 開始投影': '🖥️ Start mirroring',
    '勾選要移除的預載 App（只移除這個使用者，不用 Root；系統檔案還在，隨時可以一鍵恢復）。\n「建議」是廣告、分析、回饋這類；「可選」是你可能還在用的 App，確認不用再勾。': 'Tick the preinstalled apps to remove (for this user only, no root needed; the system files stay, so you can restore them anytime).\n"Recommended" are ads, analytics and feedback; "Optional" are apps you may still use — tick only if you don\'t.',
    '🧹 移除勾選的': '🧹 Remove ticked',
    '↩ 恢復（{n}）': '↩ Restore ({n})',
    '✅ 已移除 {n} 個預載 App；有問題隨時可以在「🧹 小米精簡」按「恢復」。': '✅ Removed {n} preinstalled apps; use "Restore" in "🧹 Debloat" anytime.',
    '✅ 已恢復 {n} 個 App。': '✅ Restored {n} apps.',
    '⚠️ {n} 個沒有成功（有些系統 App 不允許移除）：{l}': '⚠️ {n} failed (some system apps cannot be removed): {l}',
    '❌ 發生錯誤：{e}': '❌ Error: {e}',
    '這支手機上沒有清單裡的預載 App（可能已經精簡過，或不是小米／HyperOS）。': 'None of the listed preinstalled apps are on this phone (already debloated, or not Xiaomi / HyperOS).',
    '上傳': 'Upload',
    '精簡中': 'Debloating',
    '恢復中': 'Restoring',
    '⚠️ {p}：{e}': '⚠️ {p}: {e}',
    '小米分析': 'Xiaomi Analytics',
    '使用資料統計上傳': 'Uploads usage statistics',
    'MSA 系統廣告': 'MSA system ads',
    '系統 App 裡的廣告推播': 'Ads inside system apps',
    '廣告服務': 'Ad service',
    '開機與 App 內的廣告': 'Splash and in-app ads',
    '背景收集使用資料': 'Collects usage data in the background',
    '問題回饋': 'Bug report',
    '錯誤回報上傳': 'Uploads error reports',
    '服務與意見回饋': 'Services & feedback',
    '客服與回饋頁面': 'Support and feedback pages',
    '快應用服務框架': 'Quick apps framework',
    '免安裝小程式，常跳通知': 'Instant mini apps, frequent notifications',
    '快應用附件': 'Quick apps accessory',
    '快應用的附加元件': 'Add-on for quick apps',
    '黃頁': 'Yellow pages',
    '號碼黃頁與廣告': 'Caller yellow pages and ads',
    '預載的 Facebook 更新服務': 'Preinstalled Facebook updater',
    '預載的 Facebook 背景服務': 'Preinstalled Facebook background service',
    '預載的 Facebook 安裝器': 'Preinstalled Facebook installer',
    'Netflix 啟用服務': 'Netflix activation',
    '預載的 Netflix 合作程式': 'Preinstalled Netflix partner app',
    '鎖定畫面畫報': 'Lock screen wallpaper carousel',
    '鎖屏換圖與廣告內容': 'Lock screen images and ad content',
    '負一屏（App Vault）': 'App Vault (left screen)',
    '主畫面最左邊的資訊頁': 'Info page left of the home screen',
    '小米瀏覽器': 'Mi Browser',
    '有用 Chrome 等其他瀏覽器再移除': 'Remove if you use Chrome or another browser',
    '小米瀏覽器（中國版）': 'Mi Browser (China)',
    '有用其他瀏覽器再移除': 'Remove if you use another browser',
    '小米影片': 'Mi Video',
    '內建影片播放器': 'Built-in video player',
    '小米音樂': 'Mi Music',
    '內建音樂播放器': 'Built-in music player',
    'GetApps 應用商店': 'GetApps store',
    '用 Google Play 就可以移除': 'Remove if you use Google Play',
    '小米遊戲': 'Mi Games',
    '遊戲中心': 'Game center',
    '指南針': 'Compass',
    '不用可以移除': 'Remove if unused',
    '小米運動健康': 'Mi Fitness',
    '沒有小米手環／手錶再移除': 'Remove if you have no Mi Band / watch',
    "⚡ 刷機": "⚡ Flash",
    "🧰 裝置工具": "🧰 Device tools",
    "📦 App 管理": "📦 Apps",
    "ROM 刷機包 (.zip):": "ROM package (.zip):",
    "Magisk / KSU (.zip/.apk):": "Magisk / KSU (.zip/.apk):",
    "修補後鏡像 (*_patched.img):": "Patched image (*_patched.img):",
    "【步驟 1：Fastboot 模式 (多數機型為 電源鍵 + 音量減)】": "[Step 1: Fastboot mode (usually Power + Volume Down)]",
    "⚡ 1. 刷入前置鏡像 (有選的都刷)": "⚡ 1. Flash selected images",
    "🔄 2. Fastboot 重啟進 Recovery": "🔄 2. Fastboot → reboot to Recovery",
    "🔄 Fastboot 重啟進系統": "🔄 Fastboot → reboot to system",
    "【步驟 2：Recovery 刷入主系統 (視 ROM 說明先 Format Data，再選 Apply Update → Apply from ADB)】": "[Step 2: Flash the ROM in Recovery (Format Data if the ROM says so, then Apply Update → Apply from ADB)]",
    "🚀 3. 開始 ADB Sideload 刷入 ROM": "🚀 3. ADB sideload the ROM",
    "【步驟 3：Recovery Sideload 選刷 Magisk / KernelSU 與重啟控制】": "[Step 3: Optional Magisk / KernelSU sideload and reboot]",
    "🔄 4a. 重啟至 Recovery (切換槽位)": "🔄 4a. Reboot to Recovery (switch slot)",
    "💡 這裡只有 Magisk 能在 Recovery 直接 Sideload 刷入。KernelSU／KernelSU Next／APatch 沒有 Recovery 刷入包：請按上方狀態列的「⬇️ Root」把 Manager 裝到手機，再用「6a–6c」修補 boot 後刷入。": "💡 Only Magisk can be sideloaded straight from Recovery here. KernelSU / KernelSU Next / APatch have no Recovery-flashable zip: press \"⬇️ Root\" in the status bar to install the Manager on the phone, then patch boot with \"6a–6c\" and flash it.",
    "啟動自測": "startup self-test",
    "校驗": "verification",
    "換檔": "file swap",
    "下載": "download",
    "🧪 試跑新版確認能正常啟動...": "🧪 Test-running the new version to make sure it starts...",
    "新版 90 秒內沒有啟動完成（可能被防毒軟體攔截），已保留目前版本": "The new version didn't finish starting within 90 s (possibly blocked by antivirus); keeping the current version",
    "新版無法啟動（{e}），已保留目前版本，沒有換檔": "The new version can't start ({e}); kept the current version, nothing was swapped",
    "✅ 新版啟動自測通過": "✅ New version passed the startup self-test",
    "💡 如果新版有問題，在下方命令列輸入 rollback 可以回到更新前的版本": "💡 If the new version misbehaves, type rollback in the command line below to go back",
    "❌ 更新失敗（{s}階段）: {e}": "❌ Update failed (during {s}): {e}",
    "ℹ️ 以原始碼執行，沒有可回復的 EXE 版本": "ℹ️ Running from source; there's no EXE version to roll back to",
    "ℹ️ 找不到更新前的版本（{p}）": "ℹ️ Can't find the pre-update version ({p})",
    "回到上一版": "Roll back",
    "要換回更新前的版本，並重新啟動嗎？": "Switch back to the pre-update version and restart?",
    "❌ 回復失敗：{e}": "❌ Rollback failed: {e}",
    "✅ 已換回更新前的版本，即將重新啟動...": "✅ Switched back to the pre-update version, restarting...",
    "非 A/B（沒有 payload.bin，提取時直接從 zip 取 .img）": "non-A/B (no payload.bin; images are taken straight from the zip)",
    "⚡ 刷入": "⚡ Flash",
    "請先選擇要刷入 {p} 的鏡像檔！": "Choose the image file to flash to {p} first!",
    "\n\n⚠️ 這是修補過的鏡像（Root 用）。若刷了之後一直重開，請改刷原廠、沒修補的鏡像。": "\n\n⚠️ This is a patched (root) image. If the phone bootloops afterwards, flash the original unpatched image instead.",
    "\n=== 刷入 {p} ===": "\n=== Flashing {p} ===",
    "✅ {p} 刷入完成": "✅ {p} flashed",
    "🎉 {p} 刷入成功！需要的話按「🔄 Fastboot 重啟進系統」。": "🎉 {p} flashed! Use the Fastboot reboot-to-system button when ready.",
    "🛟 7. 救援：刷回原廠鏡像": "🛟 7. Rescue: flash the original image back",
    "刷了 Root 一直重開時：把 6b 記下的原廠（沒修補）鏡像，或最近一次備份，刷回去": "If it bootloops after rooting: flash back the original (unpatched) image recorded at 6b, or the latest backup",
    "📖 一直重開怎麼辦": "📖 Bootloop help",
    "🔓 刷入 vbmeta（關閉驗證）": "🔓 Flash vbmeta (verification off)",
    "刷了修改過的 boot 卻一直重開，有些機型要關閉 vbmeta 驗證才能開機": "Some devices need vbmeta verification disabled to boot a modified boot image",
    "當時推送去修補的原廠鏡像（來源 ROM：{r}）": "The original image pushed for patching (source ROM: {r})",
    "最近一次的分割區備份": "Latest partition backup",
    "• 沒有這個修補檔的來源紀錄（不是用新手頁 ② 或刷機頁 6b 推送的），無法確認它跟手機目前的 ROM 版本相符。修補檔必須來自手機現在裝的同一版 ROM 的 boot。": "• No source record for this patched file (it wasn't pushed with ② on the Beginner tab or 6b on the Flash tab), so we can't confirm it matches the ROM on the phone. The patched file must come from the boot of the exact ROM version currently installed.",
    "• 修補用的原廠鏡像來自 ROM「{a}」，但目前 ROM 欄位是「{b}」，版本可能不一致。": "• The original image used for patching came from ROM \"{a}\", but the ROM field is now \"{b}\"; the versions may not match.",
    "• 這個修補檔比最近一次推送（② 或 6b）還舊，可能是之前別個版本修補的。": "• This patched file is older than the latest push (② or 6b); it may have been patched from a different version.",
    "• 沒有找到原廠 {p} 備份或還原點，刷壞時要自己找原廠鏡像（可先用新手頁 ② 或刷機頁 6a 提取）。": "• No original {p} backup or restore point found; if it bootloops you'll have to find the original image yourself (extract it first with ② on the Beginner tab or 6a on the Flash tab).",
    "救援": "Rescue",
    "救援：刷回原廠": "Rescue: flash the original back",
    "要把原廠 {p} 刷回去嗎？\n\n檔案：{f}\n來源：{s}\n\n刷完手機會失去 Root，但應該能正常開機。": "Flash the original {p} back?\n\nFile: {f}\nSource: {s}\n\nThe phone will lose root but should boot normally.",
    "救援刷回原廠": "Rescue flash",
    "❌ 等待逾時，未偵測到 Fastboot 裝置。請手動進入 Fastboot（電源鍵 + 音量減）後再按一次。": "❌ Timed out; no Fastboot device found. Enter Fastboot manually (Power + Volume Down) and press again.",
    "\n=== 🛟 救援：刷回原廠 {p} ===": "\n=== 🛟 Rescue: flashing original {p} back ===",
    "✅ 已刷回原廠": "✅ Original restored",
    "🎉 已刷回原廠 {p}，正在重啟進入系統...": "🎉 Original {p} restored, rebooting...",
    "❌ 救援失敗: {e}": "❌ Rescue failed: {e}",
    "一直重開怎麼辦": "What to do if it bootloops",
    "選擇 vbmeta.img（從 ROM 提取的原廠檔）": "Choose vbmeta.img (the original from the ROM)",
    "刷入 vbmeta": "Flash vbmeta",
    "關閉 vbmeta 驗證": "Disable vbmeta verification",
    "即將用 --disable-verity --disable-verification 刷入 vbmeta：\n\n{f}\n\n這會關閉開機驗證，讓修改過的 boot 能開機，但系統完整性檢查（例如部分銀行、支付 App）可能受影響。\n刷完建議重新設定，確定嗎？": "About to flash vbmeta with --disable-verity --disable-verification:\n\n{f}\n\nThis turns off boot verification so a modified boot can start, but integrity checks (e.g. some banking / payment apps) may be affected.\nContinue?",
    "\n=== 刷入 vbmeta（關閉驗證）===": "\n=== Flashing vbmeta (verification off) ===",
    "✅ vbmeta 已刷入（驗證已關閉）。": "✅ vbmeta flashed (verification disabled).",
    "❌ 刷入 vbmeta 失敗: {e}": "❌ Failed to flash vbmeta: {e}",
    "⏹ 已取消刷入修補檔": "⏹ Cancelled flashing the patched image",
    "刷入修補檔前確認": "Confirm before flashing the patched image",
    "刷入前有幾點要注意：\n\n{w}\n\n仍要繼續刷入嗎？": "Before flashing, note:\n\n{w}\n\nFlash anyway?",
    "🧩 4b. Sideload 刷入 Magisk / KSU": "🧩 4b. Sideload Magisk / KSU",
    "🎉 5. 重啟進入系統 (Reboot System)": "🎉 5. Reboot system",
    "【步驟 4：進階 Root - 從 ROM 提取鏡像 → 手機 App 修補 → 刷入修補檔】": "[Step 4: Advanced root - extract image → patch in the phone app → flash patched image]",
    "📦 6a. 從 ROM 提取鏡像": "📦 6a. Extract image from ROM",
    "📲 6b. 推送鏡像至手機修補": "📲 6b. Push image to phone",
    "🔥 6c. 拉回/刷入修補檔": "🔥 6c. Pull & flash patched image",
    "💾 分割區備份 / 還原（備份需 Root 或在 Recovery；還原在 Fastboot）": "💾 Partition backup / restore (backup needs root or Recovery; restore uses Fastboot)",
    "💾 備份勾選的分割區": "💾 Back up checked partitions",
    "♻️ 從備份還原": "♻️ Restore from backup",
    "📂 開啟備份資料夾": "📂 Open backups folder",
    "🔀 槽位管理（需 Fastboot 模式）": "🔀 Slot management (Fastboot mode)",
    "切換到 A 槽": "Switch to slot A",
    "切換到 B 槽": "Switch to slot B",
    "切換到另一槽": "Switch to other slot",
    "🔁 重新啟動到…（自動依目前模式使用 adb 或 fastboot）": "🔁 Reboot to… (uses adb or fastboot depending on the current mode)",
    "系統": "System",
    "📸 螢幕擷取與系統日誌（需開機進系統並開啟 USB 偵錯）": "📸 Screen capture & system log (needs booted system with USB debugging)",
    "📸 截圖": "📸 Screenshot",
    "⏺ 開始錄影": "⏺ Start recording",
    "📂 開啟截圖資料夾": "📂 Open screenshots folder",
    "📜 Logcat 檢視器": "📜 Logcat viewer",
    "🔍 連線檢查": "🔍 Connection check",
    "🔍 檢查 Fastboot 連線": "🔍 Check Fastboot",
    "🔍 檢查 ADB 連線與版本": "🔍 Check ADB & version",
    "⚡ 常用指令": "⚡ Commands",
    "切換語言": "Change language",
    "語言設定已儲存，重新啟動後生效。\n要立即重新啟動嗎？": "Language saved. It takes effect after a restart.\nRestart now?",
    "已切換開機槽位": "Boot slot switched",
    "已送出重新啟動指令": "Reboot command sent",
    "\n> 執行指令: {c}": "\n> Running: {c}",
    "下載 Platform-Tools": "Downloading Platform-Tools",
    "\n🌐 首次使用提取功能，正在自動下載 payload-dumper-go...": "\n🌐 First extraction: downloading payload-dumper-go...",
    "✅ payload-dumper-go 部署完成！": "✅ payload-dumper-go is ready!",
    "已發送 Fastboot 重啟指令！進入 Recovery 後請依 ROM 說明決定是否 Format Data。": "Reboot sent! In Recovery, Format Data if the ROM instructions say so.",
    "已發送 Fastboot 重啟系統指令！": "Reboot to system sent!",
    "\n⏳ 準備進行主系統 ADB Sideload (檔案大小: {s:.2f} GB)，請耐心等候...": "\n⏳ Starting ROM ADB sideload ({s:.2f} GB), please wait...",
    "主系統 Sideload 結束！若不刷 Root 可直接點「5. 重啟進入系統」；若要刷請先重啟至 Recovery。": "ROM sideload finished! Without root, click \"5. Reboot system\"; for root, reboot to Recovery first.",
    "\n🧩 準備刷入附加元件: {n} ({s:.1f} MB)": "\n🧩 Flashing add-on: {n} ({s:.1f} MB)",
    "💡 請確認手機已在 Recovery 的「Apply Update → Apply from ADB」模式（出現簽名警告請在手機點 Yes）。": "💡 Make sure the phone is in Recovery \"Apply Update → Apply from ADB\" (tap Yes on any signature warning).",
    "附加元件刷入完成！現在可以點擊「5. 重啟進入系統 (Reboot System)」開機。": "Add-on flashed! You can now click \"5. Reboot system\".",
    "\n🔄 正在透過 ADB 將手機重啟至 Recovery (切換系統槽位)...": "\n🔄 Rebooting to Recovery via ADB (switching slot)...",
    "已發送重啟至 Recovery 指令！進入後請再選 Apply Update → Apply from ADB，即可點 4b 刷入 Root。": "Reboot to Recovery sent! Choose Apply Update → Apply from ADB again, then click 4b.",
    "\n🎉 正在透過 ADB 將手機重啟進入系統...": "\n🎉 Rebooting to system via ADB...",
    "已發送重啟系統指令！刷新 ROM 後首次開機約需 5~10 分鐘，請耐心等候。": "Reboot sent! The first boot after a new ROM takes about 5-10 minutes.",
    "Fastboot 連線檢查完畢": "Fastboot check done",
    "準備提取 {p}.img": "Preparing to extract {p}.img",
    "\n📲 正在將 {n} 推送至手機的 {r} ...": "\n📲 Pushing {n} to {r} on the phone...",
    "\n=== 開始備份分割區：{p} ===": "\n=== Backing up partitions: {p} ===",
    "🔑 Root 權限：{m}": "🔑 Root access: {m}",
    "✅ 備份完成": "✅ Backup done",
    "🎉 備份完成，共 {n} 個分割區，已存到：{f}": "🎉 Backed up {n} partitions to: {f}",
    "重啟進 Recovery": "Reboot to Recovery",
    "Sideload ROM：{n}": "Sideload ROM: {n}",
    "重新開機進入系統": "Reboot to system",
    "一鍵流程 ({i}/{t})": "One-click flow ({i}/{t})",
    "\n🚀 === 開始一鍵完整刷機流程 ===": "\n🚀 === Starting one-click full flash ===",
    "Sideload ROM": "Sideload ROM",
    "✅ ROM 刷入完成": "✅ ROM flashed",
    "重新開機": "Rebooting",
    "\n\n⚠️ 移除系統 App 可能造成系統異常，請確定你知道它的用途。": "\n\n⚠️ Removing system apps can break the system. Make sure you know what they do.",
    "⏺ 開始錄影（最長 3 分鐘），再按一次「停止錄影」結束": "⏺ Recording (max 3 minutes). Click \"Stop recording\" to finish",
    "■ 已中斷 {n} 個執行中的程序": "■ Stopped {n} running process(es)",
    "\n🆕 發現新版本 {t}（目前 v{v}）": "\n🆕 New version {t} available (current v{v})",
    "下載更新 {t}": "Downloading update {t}",
    "更新完成": "Update complete",
    "已更新至 {t}！\n按確定後會自動重新啟動。": "Updated to {t}!\nPress OK to restart.",
    "V 全部": "V Verbose",
    "D 除錯": "D Debug",
    "I 資訊": "I Info",
    "W 警告": "W Warning",
    "E 錯誤": "E Error",
    "目前狀態：待機中 (0%)": "Status: idle (0%)",
    "🔄 檢查更新": "🔄 Check updates",
    "⚪ 偵測裝置中...": "⚪ Detecting device...",
    "型號": "Model",
    "代號": "Codename",
    "槽位": "Slot",
    "版本": "Build",
    "🚀 一鍵完整刷機流程（刷前置鏡像 → Sideload ROM → 刷 Root → 開機）": "🚀 One-click full flash (images → sideload ROM → root → boot)",
    "{p}.img (選填):": "{p}.img (optional):",
    "🔎 搜尋套件名稱...": "🔎 Search package name...",
    "按「重新整理清單」載入手機上的 App": "Click \"Refresh list\" to load the phone's apps",
    "▶ 執行": "▶ Run",
    "■ 停止": "■ Stop",
    "安裝 APK": "Install APK",
    "要把以下 APK 安裝到手機嗎？\n\n{n}": "Install these APKs on the phone?\n\n{n}",
    "⚠️ 機型不符": "⚠️ Device mismatch",
    "這個 ROM 的適用機型是：{t}\n目前連線的裝置是：{c}\n\n刷入不符合機型的 ROM 可能導致無法開機！\n確定還要繼續嗎？": "This ROM is for: {t}\nConnected device: {c}\n\nFlashing a ROM for another device can brick it!\nContinue anyway?",
    "槽位管理": "Slot management",
    "另一槽": "Other slot",
    "切換槽位": "Switch slot",
    "確定要把開機槽位切換到 {l} 嗎？": "Switch the active boot slot to {l}?",
    "⚠️ 尚未偵測到 adb / fastboot。": "⚠️ adb / fastboot not found.",
    "未偵測到 ADB 工具": "ADB tools not found",
    "目前資料夾中找不到 adb 與 fastboot！\n\n是否要立即從 Google 官方自動下載並部署最新 Platform-Tools？": "adb and fastboot were not found in the folder!\n\nDownload the latest official Platform-Tools from Google now?",
    "壓縮檔中找不到 payload-dumper-go 執行檔": "payload-dumper-go was not found in the archive",
    "\n> 執行: {c}": "\n> Running: {c}",
    "✅ {p}.img 刷入完成": "✅ {p}.img flashed",
    "刷入鏡像": "Flashing images",
    "缺少檔案": "Missing file",
    "請至少選擇一個要刷入的鏡像 (boot / init_boot / vendor_boot / dtbo / recovery)！": "Choose at least one image to flash (boot / init_boot / vendor_boot / dtbo / recovery)!",
    "確認刷入": "Confirm flash",
    "即將以 fastboot 刷入以下分割區：\n\n{s}\n\n確定要繼續嗎？": "These partitions will be flashed with fastboot:\n\n{s}\n\nContinue?",
    "請先選擇 ROM 刷機包 (.zip)！": "Choose a ROM package (.zip) first!",
    "👉 若接下來要刷入 Magisk / KernelSU，請先點擊「4a. 重啟至 Recovery」後再刷！": "👉 To flash Magisk / KernelSU next, click \"4a. Reboot to Recovery\" first!",
    "請先在「Magisk / KSU」欄位選擇要刷入的 .zip 或 .apk 檔案！": "Choose a .zip or .apk in the \"Magisk / KSU\" field first!",
    "\n=== 檢查 ADB 版本與裝置連線 ===": "\n=== Checking ADB version and devices ===",
    "請先在「ROM 刷機包」欄位選擇要提取的 ROM (.zip) 或 payload.bin！": "Choose a ROM (.zip) or payload.bin in the \"ROM package\" field first!",
    "請先選擇 {p}.img，或點擊「6a. 從 ROM 提取鏡像」！": "Choose {p}.img first, or click \"6a. Extract image from ROM\"!",
    "備份分割區": "Back up partitions",
    "請至少勾選一個分割區。": "Check at least one partition.",
    "Fastboot 模式無法讀取分割區內容。\n\n請改用以下任一方式：\n• 開機進系統（手機需已 Root）\n• 進入 Recovery（多數第三方 Recovery 有 root 權限）\n\n沒有 Root 的話，也可以用「6a. 從 ROM 提取鏡像」取得原廠鏡像。": "Partitions cannot be read in Fastboot mode.\n\nUse one of these instead:\n• Boot into the system (phone must be rooted)\n• Boot into Recovery (most custom recoveries have root)\n\nWithout root, \"6a. Extract image from ROM\" gives you stock images.",
    "❌ 沒有 Root 權限，無法讀取分割區。請在手機的 Magisk / KSU 允許「Shell」的超級使用者請求，或改在 Recovery 中備份。": "❌ No root access, cannot read partitions. Allow the superuser request for \"Shell\" in Magisk / KSU, or back up from Recovery.",
    "備份 {p}": "Backing up {p}",
    "💾 {p}  ←  {d}": "💾 {p}  ←  {d}",
    "✅ {p}.img（{s:.1f} MB）": "✅ {p}.img ({s:.1f} MB)",
    "❌ 沒有成功備份任何分割區": "❌ No partition was backed up",
    "選擇要還原的備份資料夾": "Choose the backup folder to restore",
    "從備份還原": "Restore from backup",
    "這個資料夾裡沒有可還原的分割區鏡像 (*.img)。": "This folder has no partition images (*.img) to restore.",
    "即將把備份刷回目前的開機槽位：\n\n{s}\n\n確定要繼續嗎？": "The backup will be flashed to the current slot:\n\n{s}\n\nContinue?",
    "一鍵完整流程": "One-click full flash",
    "檔案不存在": "File not found",
    "Magisk / KSU 檔案不存在：\n{f}": "Magisk / KSU file not found:\n{f}",
    "進入 Fastboot，刷入：{p}": "Fastboot: flash {p}",
    "重啟 Recovery，Sideload：{n}": "Reboot to Recovery, sideload: {n}",
    "將依序執行：\n\n{s}\n\n需要你在手機上操作時（例如 Format Data、選擇 Apply from ADB）會跳出提示。\n確定開始嗎？": "These steps will run in order:\n\n{s}\n\nYou'll be prompted when something must be done on the phone (e.g. Format Data, Apply from ADB).\nStart now?",
    "⏹ 已取消一鍵流程": "⏹ One-click flow cancelled",
    "⏳ 等待手機進入 Sideload 模式 (最多 3 分鐘)...": "⏳ Waiting for sideload mode (up to 3 minutes)...",
    "刷入前置鏡像": "Flashing images",
    "❌ ROM Sideload 失敗 (返回碼 {rc})，流程中止。": "❌ ROM sideload failed (exit code {rc}). Flow stopped.",
    "刷入 Magisk / KSU": "Flash Magisk / KSU",
    "🔄 重啟 Recovery 以切換到新系統槽位...": "🔄 Rebooting Recovery to switch to the new slot...",
    "請在 Recovery 選單選擇「Reboot system now」開機。": "Choose \"Reboot system now\" in the Recovery menu.",
    "選擇要安裝的 APK": "Choose APKs to install",
    "✅ 安裝完成": "✅ Install done",
    "📦 安裝完成：成功 {o} / 共 {n}　{line}": "📦 Install finished: {o} succeeded / {n} total  {line}",
    "📦 安裝完成：成功 {o} / 共 {n}": "📦 Installed {o} of {n}",
    "載入中...": "Loading...",
    "備份 APK": "Back up APKs",
    "請先在清單中選取 App（可按住 Ctrl / Shift 多選）。": "Select apps in the list first (Ctrl / Shift for multiple).",
    "💾 APK 備份完成：成功 {o} / 共 {n}，資料夾：{f}": "💾 Backed up {o} of {n} APKs to: {f}",
    "移除 App": "Uninstall apps",
    "確定要移除以下 {n} 個 App 嗎？\n\n{p}{w}": "Uninstall these {n} app(s)?\n\n{p}{w}",
    "截圖": "Screenshot",
    "螢幕錄影": "Screen recording",
    "⏹ 停止錄影": "⏹ Stop recording",
    "匯出日誌": "Export log",
    "💾 日誌已匯出：{p}": "💾 Log exported: {p}",
    "Sideload 結束": "Sideload finished",
    "ℹ️ 目前沒有執行中的程序": "ℹ️ Nothing is running",
    "⏳ 檢查中...": "⏳ Checking...",
    "發現新版本 {t}": "New version {t}",
    "目前版本：v{v}\n最新版本：{t}\n\n{n}\n\n要立即下載並更新嗎？": "Current: v{v}\nLatest: {t}\n\n{n}\n\nDownload and update now?",
    "ℹ️ 已略過本次更新，可隨時按右上角「🔄 檢查更新」": "ℹ️ Update skipped. Click \"🔄 Check updates\" any time",
    "🌐 已開啟下載頁面：{u}": "🌐 Opened the download page: {u}",
    "⏳ 下載中...": "⏳ Downloading...",
    "Logcat 檢視器": "Logcat viewer",
    "⏸ 暫停": "⏸ Pause",
    "🔎 關鍵字篩選（例如套件名稱、錯誤訊息）": "🔎 Filter by keyword (package name, error text...)",
    "💾 Logcat 已儲存：{p}": "💾 Logcat saved: {p}",
    "重新啟動失敗": "Restart failed",
    "請手動重新開啟程式。\n{e}": "Please reopen the program manually.\n{e}",
    "⚠️ 略過（不是檔案）：{p}": "⚠️ Skipped (not a file): {p}",
    "🟢 系統 (ADB)": "🟢 System (ADB)",
    "🟠 Recovery": "🟠 Recovery",
    "🟣 Sideload 模式": "🟣 Sideload mode",
    "🔵 Fastboot": "🔵 Fastboot",
    "🟡 未授權：請在手機上允許 USB 偵錯": "🟡 Unauthorized: allow USB debugging on the phone",
    "🟡 離線：請重新插拔 USB": "🟡 Offline: reconnect the USB cable",
    "⚪ 未偵測到裝置": "⚪ No device detected",
    "ℹ️ 無法從 ROM 判斷適用機型": "ℹ️ Can't tell the ROM's target device",
    "重新啟動": "Reboot",
    "未偵測到裝置，請先連接手機。": "No device detected. Connect the phone first.",
    "ADB Sideload 準備載入檔案": "ADB sideload: preparing",
    "❌ 刷入 {p} 時發生錯誤，已中止後續步驟！": "❌ Flashing {p} failed. Remaining steps stopped!",
    "💡 提示：進度停在 47% 左右或顯示 Total xfer: 1.00x 為正常現象。": "💡 Tip: stopping around 47% or showing Total xfer: 1.00x is normal.",
    "\n🔄 偵測到 .apk 格式，已自動建立暫存副本: {n}": "\n🔄 .apk detected, created a temporary copy: {n}",
    "✅ ADB 連線與版本檢查完畢": "✅ ADB check done",
    "\n📦 正在從 {r} 提取 {p}.img...": "\n📦 Extracting {p}.img from {r}...",
    "正在從 payload.bin 抽取 {p}.img": "Extracting {p}.img from payload.bin",
    "⏭️ 此裝置沒有 {p} 分割區，略過": "⏭️ No {p} partition on this device, skipped",
    "❌ {p} 備份失敗（讀到 {s} bytes，預期 {e} bytes）": "❌ {p} backup failed (read {s} bytes, expected {e} bytes)",
    "⏳ 等待 Fastboot 裝置...": "⏳ Waiting for Fastboot device...",
    "❌ 等待逾時，未偵測到 Fastboot 裝置，流程中止。": "❌ Timed out waiting for Fastboot. Flow stopped.",
    "⚠️ Magisk / KSU 刷入可能失敗 (返回碼 {rc})，請查看手機畫面。": "⚠️ Magisk / KSU flash may have failed (exit code {rc}). Check the phone screen.",
    "✅ Magisk / KSU 刷入完成": "✅ Magisk / KSU flashed",
    "\n📥 安裝 {n} ...": "\n📥 Installing {n} ...",
    "需要開機進系統並開啟 USB 偵錯": "Needs a booted system with USB debugging",
    "共 {n} 個 App，顯示 {s} 個": "{n} apps, showing {s}",
    "📸 已儲存截圖：{p}": "📸 Screenshot saved: {p}",
    "⏳ 儲存中...": "⏳ Saving...",
    "❌ 無法開始錄影：{e}": "❌ Couldn't start recording: {e}",
    "🎬 已儲存錄影：{p}": "🎬 Recording saved: {p}",
    "❌ 取回錄影失敗：{e}": "❌ Couldn't pull the recording: {e}",
    "❌ 匯出失敗：{e}": "❌ Export failed: {e}",
    "(沒有歷史紀錄)": "(no history)",
    "工作目錄 : {d}": "Working dir : {d}",
    "❌ 找不到資料夾: {d}": "❌ Folder not found: {d}",
    "❌ 引號不成對: {e}": "❌ Unbalanced quotes: {e}",
    "用法: flash <分割區> <鏡像檔>   例如 flash init_boot magisk_patched.img": "Usage: flash <partition> <image>   e.g. flash init_boot magisk_patched.img",
    "❌ 找不到檔案: {f}": "❌ File not found: {f}",
    "用法: sideload <zip 檔>": "Usage: sideload <zip file>",
    "❌ 找不到這個指令。若是 adb / fastboot，請先按「⬇️ ADB」下載。": "❌ Command not found. For adb / fastboot, click \"⬇️ ADB\" to download them.",
    "❌ 無法執行: {e}": "❌ Couldn't run: {e}",
    "{m} 結束 (返回碼 {rc}，耗時 {t:.1f} 秒)": "{m} Finished (exit code {rc}, {t:.1f} s)",
    "↵ 送出": "↵ Send",
    "程序執行中：輸入內容會送給它；輸入 stop 或按「停止」中斷": "Process running: input goes to it; type stop or press Stop to end it",
    "⬇️ 正在下載 {n} ({s:.1f} MB)...": "⬇️ Downloading {n} ({s:.1f} MB)...",
    "✅ 已更新至 {t}": "✅ Updated to {t}",
    "🎉 已更新至 {t}，即將重新啟動...": "🎉 Updated to {t}, restarting...",
    "▶ 繼續": "▶ Resume",
    "執行日誌 (Console Output):": "Console output:",
    "💾 匯出日誌": "💾 Export log",
    "🧹 清空": "🧹 Clear",
    "從 GitHub 下載 Magisk / KernelSU / APatch 的管理 App，並直接安裝到已開機的手機": "Download the Magisk / KernelSU / APatch manager app from GitHub and install it straight onto the booted phone",
    "下載最新版 Google 官方 ADB / Fastboot（platform-tools）": "Download the latest official Google ADB / Fastboot (platform-tools)",
    "重新偵測手機連線狀態並讀取裝置資訊": "Re-detect the phone connection and read device info",
    "👁 檔案明細": "👁 File details",
    "🙈 收起明細": "🙈 Hide details",
    "　·　已選 {k} 個": "  ·  {k} selected",
    "🔌 USB 驅動（偵測不到手機時才需要）": "🔌 USB drivers (only needed if the phone isn't detected)",
    "🔍 只看錯誤": "🔍 Errors only",
    "🔍 顯示全部": "🔍 Show all",
    "Android 刷機與 Root 工具箱": "Android flashing & root toolbox",
    "通用 A/B 機型 · ADB 自動更新 · 一鍵刷機 · 分割區備份 · Magisk / KSU / APatch · 內建命令列": "A/B devices · one-click flash · partition backup · Magisk / KSU / APatch · console",
    "🔄 重新整理": "🔄 Refresh",
    "瀏覽...": "Browse...",
    "ADB/Fastboot 路徑:": "ADB/Fastboot path:",
    "Root 目標分割區:": "Root target partition:",
    "  ← 6a/6b/6c 使用。Android 13 以後出廠的機型 (如 Pixel 7 之後) 多為 init_boot": "  ← for 6a/6b/6c. Android 13+ launch devices usually use init_boot",
    "📥 安裝 APK": "📥 Install APK",
    "🔄 重新整理清單": "🔄 Refresh list",
    "顯示系統 App": "Show system apps",
    "💾 備份所選 APK": "💾 Back up selected",
    "🗑 移除所選": "🗑 Uninstall selected",
    "📥 {n} → 修補後鏡像": "📥 {n} → patched image",
    "📥 {n} → Magisk / KSU": "📥 {n} → Magisk / KSU",
    "　目前：{s} 槽": "  current: slot {s}",
    "⚠️ 讀取裝置資訊失敗：{e}": "⚠️ Couldn't read device info: {e}",
    "適用機型：{t}": "Target device: {t}",
    "🚀 ADB Sideload 傳輸進度": "🚀 ADB sideload progress",
    "⚠️ 指令結束，返回碼: {rc}": "⚠️ Command ended with exit code {rc}",
    "❌ 錯誤：找不到 adb 或 fastboot！請點擊「⬇️ ADB」按鈕下載。": "❌ adb or fastboot not found! Click \"⬇️ ADB\" to download.",
    "❌ 發生例外錯誤: {e}": "❌ Unexpected error: {e}",
    "\n=== 開始下載並更新 Google 官方 Platform-Tools ===": "\n=== Downloading official Google Platform-Tools ===",
    "🌐 正在從 Google 伺服器下載: {u}": "🌐 Downloading from Google: {u}",
    "📦 下載完成！正在解壓縮並覆蓋檔案...": "📦 Downloaded! Extracting...",
    "✅ Platform-Tools 更新完成": "✅ Platform-Tools updated",
    "❌ 更新 Platform-Tools 失敗: {e}": "❌ Platform-Tools update failed: {e}",
    "下載 payload-dumper-go": "Downloading payload-dumper-go",
    "{p}.img 的路徑找不到檔案：\n{f}": "File for {p}.img not found:\n{f}",
    "\n=== 開始刷入前置鏡像 ===": "\n=== Flashing images ===",
    "❌ 找不到 fastboot，請先點擊「⬇️ ADB」按鈕下載。": "❌ fastboot not found. Click \"⬇️ ADB\" to download.",
    "⚠️ 無法建立暫存 .zip，將直接嘗試刷入原檔: {e}": "⚠️ Couldn't create a temporary .zip, flashing the original file: {e}",
    "❌ 找不到 adb，請先點擊「⬇️ ADB」按鈕下載。": "❌ adb not found. Click \"⬇️ ADB\" to download.",
    "✅ {p}.img 提取完成": "✅ {p}.img extracted",
    "❌ 這個 ROM 沒有 payload.bin，也沒有 {p}.img。zip 裡的 .img：{l}": "❌ This ROM has no payload.bin and no {p}.img. .img files in the zip: {l}",
    "（沒有）": "(none)",
    "\n📦 這個 ROM 沒有 payload.bin（非 A/B 機型），直接從 zip 取出 {n}...": "\n📦 This ROM has no payload.bin (non-A/B device); taking {n} straight from the zip...",
    "❌ 提取結束但未找到 {p}.img。請確認 ROM 內含 payload.bin，且此機型確實有 {p} 分割區 (可切換「Root 目標分割區」)。": "❌ Extraction finished but {p}.img wasn't found. Check that the ROM has payload.bin and the device has a {p} partition (try another \"Root target partition\").",
    "❌ 提取鏡像發生錯誤: {e}": "❌ Extraction error: {e}",
    "\n=== 準備拉回並刷入修補檔 → {p} ===": "\n=== Pulling and flashing patched image → {p} ===",
    "刷入修補檔 → {p}": "Flash patched image → {p}",
    "❌ 找不到 adb / fastboot！請點擊「⬇️ ADB」按鈕下載。": "❌ adb / fastboot not found! Click \"⬇️ ADB\" to download.",
    "❌ 備份發生錯誤：{e}": "❌ Backup error: {e}",
    "Recovery / adb root": "Recovery / adb root",
    "\n=== 從備份還原：{f} ===": "\n=== Restoring from backup: {f} ===",
    "還原備份": "Restoring backup",
    "❌ 還原發生錯誤：{e}": "❌ Restore error: {e}",
    "🎉 一鍵流程全部完成！首次開機約需 5~10 分鐘，請耐心等候。": "🎉 One-click flow complete! The first boot takes about 5-10 minutes.",
    "❌ 一鍵流程發生錯誤：{e}": "❌ One-click flow error: {e}",
    "請在 Recovery 選單選擇「Advanced → Reboot to recovery」重新進入 Recovery，然後按「確定」。": "In Recovery choose \"Advanced → Reboot to recovery\", then press OK.",
    "❌ 讀取 App 清單失敗：{e}": "❌ Couldn't load the app list: {e}",
    "❌ 找不到 {p} 的 APK 路徑": "❌ APK path for {p} not found",
    "✅ {p} → {d}": "✅ {p} → {d}",
    "❌ 備份 {p} 失敗：{e}": "❌ Backup of {p} failed: {e}",
    "❌ 截圖失敗：{e}": "❌ Screenshot failed: {e}",
    "⚠️ 無法送出輸入: {e}": "⚠️ Couldn't send input: {e}",
    "⚠️ 讀取輸出中斷: {e}": "⚠️ Output reading interrupted: {e}",
    "🔒 SHA-256 校驗通過": "🔒 SHA-256 verified",
    "❌ 更新失敗: {e}": "❌ Update failed: {e}",
    "自動捲動": "Autoscroll",
    "💾 儲存": "💾 Save",
    "⌨️ 下方命令列可直接輸入 adb / fastboot / 系統指令，輸入 help 查看說明": "⌨️ Type adb / fastboot / system commands below; type help for help",
    "🖱️ 可以把 img / zip / apk 檔案直接拖進視窗": "🖱️ You can drag img / zip / apk files onto the window",
    "目前進度": "Progress",
    "📥 {n} → {k}.img": "📥 {n} → {k}.img",
    "⚠️ 無法從檔名判斷 {n} 是哪個分割區，請手動選擇欄位": "⚠️ Can't tell which partition {n} is from its name; choose the field manually",
    "🔓 已解鎖": "🔓 Unlocked",
    "🔒 已上鎖": "🔒 Locked",
    "✅ 適用機型：{t}（符合目前裝置）": "✅ Target device: {t} (matches this device)",
    "⚠️ 適用機型：{t}，目前裝置是 {c}！": "⚠️ Target device: {t}, but this device is {c}!",
    "✅ ADB Sideload 傳輸完成": "✅ ADB sideload transfer done",
    "✅ ADB Sideload 刷入完成": "✅ ADB sideload done",
    "✅ 前置鏡像刷入完成": "✅ Images flashed",
    "🎉 前置鏡像全部刷入成功！現在請點擊「2. Fastboot 重啟進 Recovery」。": "🎉 All images flashed! Now click \"2. Fastboot → reboot to Recovery\".",
    "📥 在手機 Download 找到修補檔: {f}，正在拉回電腦...": "📥 Found patched file in Download: {f}, pulling to PC...",
    "❌ 找不到修補後的 .img 檔案！請確認手機已開啟 USB 偵錯且完成修補，或在「修補後鏡像」欄位手動選擇檔案。": "❌ Patched .img not found! Make sure USB debugging is on and patching finished, or choose it in the \"Patched image\" field.",
    "🔄 手機尚未進入 Fastboot，正在發送 adb reboot bootloader...": "🔄 Phone isn't in Fastboot, sending adb reboot bootloader...",
    "✅ 修補檔刷入成功": "✅ Patched image flashed",
    "🎉 修補檔刷入完成！正在執行 fastboot reboot 重啟進入系統...": "🎉 Patched image flashed! Running fastboot reboot...",
    "✅ 還原完成": "✅ Restore done",
    "🎉 還原完成！可以按「重新啟動到… → 系統」開機。": "🎉 Restore done! Use \"Reboot to… → System\" to boot.",
    "請將手機開機到 Fastboot 模式（多數機型為 電源鍵 + 音量減），並用 USB 連接電腦，然後按「確定」。": "Boot the phone into Fastboot (usually Power + Volume Down), connect USB, then press OK.",
    "請將手機開機到 Recovery 模式並連接電腦，然後按「確定」。": "Boot the phone into Recovery, connect it, then press OK.",
    "❌ 安裝失敗：{e}": "❌ Install failed: {e}",
    "✅ 目前已是最新版 v{v}": "✅ Already up to date (v{v})",
    "檢查更新": "Check for updates",
    "目前已是最新版 v{v}": "You're on the latest version, v{v}",
    "⚠️ 檢查更新失敗: {e}": "⚠️ Update check failed: {e}",
    "無法連線到 GitHub 檢查更新：\n{e}": "Couldn't reach GitHub to check for updates:\n{e}",
    "SHA-256 校驗不符，檔案可能損毀，已取消更新": "SHA-256 mismatch, the file may be corrupt. Update cancelled",
    "📥 {n} → 附加元件（不是 ROM 包，已放到 Magisk / KSU 欄位）": "📥 {n} → add-on (not a ROM, put in the Magisk / KSU field)",
    "📥 {n} → ROM 刷機包": "📥 {n} → ROM package",
    "⚠️ 不支援的檔案類型：{n}": "⚠️ Unsupported file type: {n}",
    "✅ 更新成功！已部署最新版 Platform-Tools 至: {d}": "✅ Done! Latest Platform-Tools installed to: {d}",
    "🎉 成功提取 {p}.img！已自動填入欄位: {f}": "🎉 Extracted {p}.img and filled in: {f}",
    "✅ 已成功拉回至電腦: {f}": "✅ Pulled to PC: {f}",
    "⏳ 等待手機進入 Fastboot 模式 (最多 40 秒)...": "⏳ Waiting for Fastboot mode (up to 40 s)...",
    "(尚未下載，執行 6a 時自動下載)": "(not downloaded yet; 6a downloads it automatically)",
    "🔧 ADB 工具目錄: {d}": "🔧 ADB tools folder: {d}",
    "📂 目前工作目錄: {d}": "📂 Working folder: {d}",
    "   …仍在等待（目前偵測：{m}）": "   …still waiting (detected: {m})",
    "⚠️ 偵測到手機的 USB 裝置，但 Windows 沒有它的驅動：{n}\n   → 請到「🧰 裝置工具」按「🔌 檢查 / 安裝 USB 驅動」": "⚠️ A phone USB device was found but Windows has no driver for it: {n}\n   → Open \"🧰 Device tools\" and click \"🔌 Check / install USB driver\"",
    "  ·  ⚠️ 缺少 USB 驅動": "  ·  ⚠️ USB driver missing",
    "USB 驅動": "USB driver",
    "USB 驅動只有 Windows 需要處理。\nLinux / macOS 通常免驅動，Linux 若偵測不到請設定 udev 規則。": "USB drivers are only needed on Windows.\nLinux / macOS usually need none; on Linux set up udev rules if the phone isn't detected.",
    "目前有程序在執行，請稍後再試。": "Something is running, try again later.",
    "\n=== 檢查手機 USB 驅動 ===": "\n=== Checking phone USB driver ===",
    "✅ 沒有發現缺少驅動的手機 USB 裝置。": "✅ No phone USB device with a missing driver was found.",
    "   若手機仍偵測不到：換一條能傳資料的 USB 線、改接電腦後方 USB 2.0 孔、不要經過集線器。": "   If the phone is still not detected: use a data-capable USB cable, a rear USB 2.0 port, and no hub.",
    "   目前偵測結果：{m}": "   Current detection: {m}",
    "錯誤代碼": "error code",
    "偵測到 {n} 個缺少驅動的手機 USB 裝置：\n\n{l}\n\n要下載 Google USB 驅動並安裝嗎？\n（會跳出 Windows 的「是否允許變更」視窗，請按「是」）": "{n} phone USB device(s) without a driver:\n\n{l}\n\nDownload and install the Google USB driver?\n(Windows will ask for permission; click Yes)",
    "安裝 USB 驅動": "Install USB driver",
    "ℹ️ 已取消。": "ℹ️ Cancelled.",
    "🎉 驅動安裝成功，已偵測到手機！請重新按一次要執行的功能。": "🎉 Driver installed and the phone is detected! Run the feature again.",
    "⚠️ Google 驅動已安裝，但這支手機仍缺驅動（它不在 Google 驅動的支援名單內）。": "⚠️ The Google driver is installed but this phone still has no driver (it isn't on Google's supported list).",
    "手機品牌": "phone brand",
    "手機原廠": "the phone maker's",
    "需要原廠驅動": "OEM driver needed",
    "這支手機需要 {b} 的原廠 USB 驅動。\n\n要開啟下載頁面嗎？\n（安裝原廠驅動後，再重新插拔手機）": "This phone needs the {b} OEM USB driver.\n\nOpen the download page?\n(Replug the phone after installing it)",
    "🌐 已開啟 {b} 驅動頁面：{u}": "🌐 Opened the {b} driver page: {u}",
    "ℹ️ 其他品牌驅動清單：{u}": "ℹ️ Other brands' drivers: {u}",
    "🌐 正在從 Google 下載 USB 驅動: {u}": "🌐 Downloading the USB driver from Google: {u}",
    "下載 USB 驅動": "Downloading USB driver",
    "壓縮檔裡找不到 android_winusb.inf": "android_winusb.inf not found in the archive",
    "📦 驅動已解壓縮：{p}": "📦 Driver extracted: {p}",
    "❌ 下載驅動失敗: {e}": "❌ Driver download failed: {e}",
    "🔐 即將安裝驅動，請在 Windows 跳出的視窗按「是」...": "🔐 Installing the driver; click Yes in the Windows prompt...",
    "❌ 安裝驅動失敗: {e}": "❌ Driver install failed: {e}",
    "✅ 驅動安裝完成": "✅ Driver installed",
    "ℹ️ Windows 表示需要重新開機才能完成安裝。": "ℹ️ Windows says a restart is needed to finish the install.",
    "❌ 沒有完成安裝（可能在 Windows 視窗按了「否」）。返回碼 {rc}": "❌ Install not completed (maybe you clicked No in the Windows prompt). Exit code {rc}",
    "❌ 驅動安裝失敗，返回碼 {rc}": "❌ Driver install failed, exit code {rc}",
    "🔌 檢查 / 安裝 USB 驅動（偵測不到手機時）": "🔌 Check / install USB driver (when the phone isn't detected)",
    "⚠️ 驅動已安裝，但 Windows 還沒套用。請重新插拔手機（或重新開機）後再試。": "⚠️ The driver is installed but Windows hasn't applied it yet. Replug the phone (or restart) and try again.",
    "💡 歡迎使用 Android 刷機與 Root 工具箱！": "💡 Welcome to the Android flashing & root toolbox!",
    "🔎 搜尋 App 名稱或套件名稱...": "🔎 Search app name or package...",
    "App 名稱": "App name",
    "套件名稱": "Package",
    "APK 大小": "APK size",
    "安裝日期": "Installed",
    "類型": "Type",
    "使用者": "User",
    "・停用": " · disabled",
    "⚠️ 找不到 {f}，App 名稱改用套件名稱顯示": "⚠️ {f} not found, showing package names instead of app names",
    "⚠️ 無法推送小程式到手機：{e}": "⚠️ Couldn't push the helper to the phone: {e}",
    "⚠️ 手機端小程式執行失敗，App 名稱改用套件名稱顯示：{e}": "⚠️ Phone helper failed, showing package names instead: {e}",
    "📋 已複製 {n} 個套件名稱": "📋 Copied {n} package name(s)",
    "字體": "Font",
    "小": "S",
    "中": "M",
    "大": "L",
    "➕ 加大": "➕ Larger",
    "➖ 縮小": "➖ Smaller",
    "⛶ 最大化": "⛶ Maximize",
    "🗗 還原": "🗗 Restore",
    "🤖 自動分類未分類的 App": "🤖 Auto-categorize uncategorized apps",
    "🗂 依分類整理手機桌面（需 Root）": "🗂 Arrange home screen by category (root)",
    "↩️ 還原桌面備份...": "↩️ Restore home screen backup...",
    "🗂 整理桌面": "🗂 Arrange home",
    "自動分類": "Auto-categorize",
    "請先按「🔄 重新整理清單」載入手機上的 App。": "Press \"🔄 Refresh list\" first to load the phone's apps.",
    "沒有可以自動分類的 App（規則都沒對到，或都已經分類過了）。": "No apps to auto-categorize (no rule matched, or all are already categorized).",
    "將替 {n} 個未分類的 App 設定分類：\n\n{s}\n\n已經手動分類的 App 不會被改動。要繼續嗎？": "Set categories for {n} uncategorized apps:\n\n{s}\n\nApps you already categorized are left alone. Continue?",
    "🤖 已自動分類 {n} 個 App": "🤖 Auto-categorized {n} app(s)",
    "整理桌面": "Arrange home screen",
    "目前這支手機還沒有任何 App 分類。\n\n請先在清單選取 App →「🏷 分類」設定分類，或用「🏷 分類」→「🤖 自動分類未分類的 App」。": "This phone has no app categories yet.\n\nSelect apps → \"🏷 Category\" to set one, or use \"🏷 Category\" → \"🤖 Auto-categorize uncategorized apps\".",
    "將依目前的分類重新排列手機桌面：\n\n• 每個分類變成一個資料夾（只有 1 個 App 的分類直接放圖示）\n• 沒有分類的 App 放進「其他」資料夾\n• 下方固定列不動；App 本身不會被移除，抽屜裡都還在\n• 會先把目前的桌面備份到程式旁的 launcher_backups，可用「↩️ 還原桌面備份」還原\n\n需要 Root（Magisk / KSU 要允許「Shell」的超級使用者請求）。要繼續嗎？": "The phone's home screen will be rearranged by category:\n\n• Each category becomes a folder (a category with 1 app stays a single icon)\n• Uncategorized apps go into an \"Other\" folder\n• The dock is kept; no app is uninstalled, all stay in the app drawer\n• The current home screen is backed up to launcher_backups next to this program; use \"↩️ Restore home screen backup\" to undo\n\nRequires root (allow \"Shell\" in Magisk / KSU). Continue?",
    "❌ 整理桌面失敗：{e}": "❌ Arranging the home screen failed: {e}",
    "❌ 找不到手機的桌面程式": "❌ Couldn't find the phone's launcher",
    "❌ 桌面程式 {p} 不是 Launcher3 系列（找不到 launcher*.db），目前不支援": "❌ Launcher {p} isn't Launcher3-based (no launcher*.db), not supported",
    "❌ 無法讀取桌面資料庫的擁有者": "❌ Couldn't read the owner of the launcher database",
    "\n=== 依分類整理手機桌面 ===": "\n=== Arrange home screen by category ===",
    "❌ 沒有 Root 權限。請在 Magisk →「超級使用者」→ ＋ → 顯示系統應用程式 → 勾選「Shell」後再試一次。": "❌ No root. In Magisk → Superuser → ＋ → show system apps → tick \"Shell\", then try again.",
    "🏠 桌面程式：{p}（{n}，{c}×{r}）": "🏠 Launcher: {p} ({n}, {c}×{r})",
    "❌ 無法取得桌面資料庫：{e}": "❌ Couldn't fetch the launcher database: {e}",
    "💾 已備份目前的桌面：{p}": "💾 Current home screen backed up: {p}",
    "其他": "Other",
    "  📁 {t}（{n}）：{a}": "  📁 {t} ({n}): {a}",
    "  ▫️ {a}": "  ▫️ {a}",
    "❌ 資料庫檢查失敗（{e}），手機沒有被修改": "❌ Database check failed ({e}); the phone was not changed",
    "✅ 桌面整理完成，共 {n} 個 App。不滿意可用「🏷 分類」→「↩️ 還原桌面備份」還原。": "✅ Home screen arranged ({n} apps). To undo: \"🏷 Category\" → \"↩️ Restore home screen backup\".",
    "還原桌面備份": "Restore home screen backup",
    "選擇要還原的桌面備份": "Choose a home screen backup to restore",
    "桌面備份": "Home screen backup",
    "所有檔案": "All files",
    "✅ 已還原桌面：{p}": "✅ Home screen restored: {p}",
    "❌ 還原桌面失敗：{e}": "❌ Restoring the home screen failed: {e}",
    "💡 手機有 Root 的話，可以把這些 App 設成同一個分類，再按「🗂 整理桌面」自動建立資料夾。": "💡 With root, give these apps the same category and press \"🗂 Arrange home\" to build the folder automatically.",
    # v1.3.42 使用改進
    "👉 下一步：點擊「6b. 推送鏡像至手機修補」，在手機 Magisk / KSU / APatch App 修補後會自動拉回（或再點「6c」）！": "👉 Next: click \"6b. Push image to phone for patching\". After patching in the Magisk / KSU / APatch app it is pulled back automatically (or click \"6c\" again)!",
    "Android 13 以後出廠的機型（例如 Pixel 7 之後）多半要修補 init_boot，選錯會沒有 Root 或一直重開": "Devices launched with Android 13 or later (e.g. Pixel 7 and newer) usually need init_boot patched; the wrong choice means no root or a bootloop",
    "你自己選的": "chosen by you",
    "自動選擇，依據：{w}": "Chosen automatically: {w}",
    "偵測到插著小米手機，但 Windows 沒有它的驅動，所以程式看不到手機：\n\n{n}\n\n要現在安裝小米驅動嗎？（會跳出 Windows「是否允許變更」視窗，請按「是」）": "A Xiaomi phone is plugged in, but Windows has no driver for it, so the program cannot see the phone:\n\n{n}\n\nInstall the Xiaomi driver now? (Windows will ask \"Allow changes?\" - click \"Yes\")",
    "偵測到插著手機，但 Windows 沒有它的驅動，所以程式看不到手機：\n\n{n}\n\n要現在檢查並安裝 USB 驅動嗎？（會跳出 Windows「是否允許變更」視窗，請按「是」）": "A phone is plugged in, but Windows has no driver for it, so the program cannot see the phone:\n\n{n}\n\nCheck and install the USB driver now? (Windows will ask \"Allow changes?\" - click \"Yes\")",
    "缺少 USB 驅動": "USB driver missing",
    "👉 接著會自動推到手機，並打開手機上的 Magisk / KernelSU / APatch。": "👉 It will now be pushed to the phone and Magisk / KernelSU / APatch will be opened on the phone.",
    "💡 手機上沒找到 Magisk／KernelSU／APatch（或被隱藏成別的名字）：沒裝的話按上方「⬇️ Root」安裝，再在手機上用它修補 Download 裡的 {p}.img。": "💡 Magisk / KernelSU / APatch was not found on the phone (or it is hidden under another name). If not installed, use \"⬇️ Root\" above to install it, then use it on the phone to patch {p}.img in Download.",
    "⏳ 等待手機修補…": "⏳ Waiting for the phone to patch…",
    "請在手機的 {a}：安裝 → 選擇並修補一個檔案 → 選 Download 裡的 {p}.img → 開始。\n\n修補好會自動拉回電腦，再問你要不要刷入（最多等 10 分鐘）。": "In {a} on the phone: Install → Select and Patch a File → choose {p}.img in Download → Let's go.\n\nWhen patched it is pulled back to the PC automatically and you will be asked whether to flash it (waits up to 10 minutes).",
    "不等了": "Stop waiting",
    "📥 偵測到修補好的 {f}，正在拉回電腦...": "📥 Found patched {f}, pulling it back to the PC...",
    "✅ 已拉回：{f}": "✅ Pulled back: {f}",
    "1. 手機關機後，長按「電源 + 音量減」進入 Fastboot（有的機型是兔子或 FASTBOOT 字樣），接上電腦。\n2. 按新手頁的「🛟 一直重開？救援」（刷機頁的「🛟 7. 救援」是同一個功能），或在該分割區那一列選沒修補過的鏡像，按「⚡ 刷入」。\n3. 重啟進系統，確認能開機（這時沒有 Root）。\n4. 重做 Root：用「跟手機現在同一版 ROM」的 boot，照新手頁 ①②③ 重做一次（刷機頁的 6a → 6b → 手機 App 修補 → 6c 也一樣）。\n5. 還是重開：試「🔓 刷入 vbmeta（關閉驗證）」，並確認「Root 目標分割區」選對（Android 13 後出廠多為 init_boot）。\n\n鏡像不要混用：修補檔一定要來自目前手機上的 ROM 版本。": "1. Power off the phone, hold \"Power + Volume Down\" to enter Fastboot (some models show a bunny or FASTBOOT), and connect it to the PC.\n2. Click \"🛟 Bootloop? Rescue\" on the Beginner tab (\"🛟 7. Rescue\" on the Flash tab is the same feature), or choose an unpatched image in that partition row and click \"⚡ Flash\".\n3. Reboot to system and confirm it boots (no root at this point).\n4. Redo root: use boot from the SAME ROM version as the phone now and redo steps ①②③ on the Beginner tab (6a → 6b → patch in phone app → 6c on the Flash tab works too).\n5. Still bootlooping: try \"🔓 Flash vbmeta (disable verification)\" and make sure \"Root target partition\" is right (init_boot for most devices launched with Android 13+).\n\nDon't mix images: the patched image must come from the ROM version currently on the phone.",
    "已推送到手機。請在手機的 Magisk / KernelSU / APatch 修補 Download 裡的 {p}.img，修補好會自動拉回。": "Pushed to the phone. Patch {p}.img in Download with Magisk / KernelSU / APatch on the phone; it will be pulled back automatically when done.",
    "ROM 裡有 init_boot": "ROM contains init_boot",
    "ROM 裡只有 boot、沒有 init_boot": "ROM only has boot, no init_boot",
    "推測：手機出廠時是 API {a}（Android 13 = API 33）": "Guessed: phone launched with API {a} (Android 13 = API 33)",
    "🔎 Root 分割區自動改成 {p}（{w}）。不對的話可以在新手頁或刷機頁自己改。": "🔎 Root partition automatically changed to {p} ({w}). If this is wrong you can change it on the Beginner or Flash tab.",
    "ℹ️ 之後可以到「🧰 裝置工具」按「🔌 檢查 / 安裝 USB 驅動」。": "ℹ️ Later you can go to \"🧰 Device Tools\" and click \"🔌 Check / Install USB Driver\".",
    "推送鏡像至手機修補": "Push image to phone for patching",
    "❌ 拉回的檔案大小不對，請按「③ 刷入修補檔」再試一次。": "❌ The pulled file has the wrong size. Click \"③ Flash patched image\" to try again.",
    "找不到原廠 {p} 鏡像。請先在新手頁選手機目前那版 ROM 按「②」（或刷機頁的「6a. 從 ROM 提取鏡像」）取出原廠鏡像，再按一次救援。": "Stock {p} image not found. First pick the ROM version currently on the phone on the Beginner tab and click \"②\" (or \"6a. Extract image from ROM\" on the Flash tab) to extract the stock image, then click Rescue again.",
    "上次用同樣的檔案跑一鍵流程，已經做完：{d}\n\n要從「{n}」繼續嗎？\n\n是＝從這一步繼續（不重刷做過的）\n否＝從頭開始\n取消＝不執行": "Last time the one-click flow ran with the same files, these steps finished: {d}\n\nContinue from \"{n}\"?\n\nYes = continue from this step (don't redo finished steps)\nNo = start over\nCancel = don't run",
    "請在手機的 Recovery 中：\n\n1. 如 ROM 說明需要，先執行 Format Data / Factory reset\n2. 選擇「Apply update → Apply from ADB」\n\n偵測到 Sideload 模式會自動開始傳送，不用再按任何按鈕。": "In Recovery on the phone:\n\n1. If the ROM instructions require it, run Format Data / Factory reset first\n2. Choose \"Apply update → Apply from ADB\"\n\nTransfer starts automatically once Sideload mode is detected - no need to press any button.",
    "停止流程": "Stop flow",
    "⏭ 接續上次：跳過已完成的步驟": "⏭ Resuming: skipping finished steps",
    "這個功能需要手機在 Fastboot 模式，目前是「{now}」。\n\n要幫你重啟到 Fastboot，連上後自動繼續嗎？": "This feature needs the phone in Fastboot mode; it is currently \"{now}\".\n\nReboot to Fastboot and continue automatically once connected?",
    "✅ 已進入 Fastboot，繼續「{a}」": "✅ In Fastboot, continuing \"{a}\"",
    "⚠️ 沒有取出 {p}.img，所以沒有推送（原因見上面的訊息）。": "⚠️ {p}.img was not extracted, so nothing was pushed (see the messages above for why).",
    "💡 已取出 {p}.img，但手機現在不是開機進系統（{m}），所以還沒推送。手機開機並允許 USB 偵錯後，再按一次「②」。": "💡 {p}.img was extracted, but the phone is not booted into system right now ({m}), so it has not been pushed yet. Boot the phone, allow USB debugging, then click \"②\" again.",
    "ℹ️ 內建提取不支援這個 ROM（{e}），改用 payload-dumper，這段只能顯示經過時間。": "ℹ️ The built-in extractor does not support this ROM ({e}); using payload-dumper instead, which can only show elapsed time.",
    "ℹ️ 內建提取失敗，改用 payload-dumper，這段只能顯示經過時間。": "ℹ️ The built-in extractor failed; using payload-dumper instead, which can only show elapsed time.",
    "正在從 payload.bin 抽取 {p}.img（已經 {m} 分 {s} 秒）": "Extracting {p}.img from payload.bin ({m} min {s} s so far)",
    "✅ 已推送到手機的「Download/{p}.img」": "✅ Pushed to the phone as \"Download/{p}.img\"",
    "📱 已在手機打開 {a}：請按「安裝 → 選擇並修補一個檔案」，選 Download 裡的 {p}.img。": "📱 Opened {a} on the phone: tap \"Install → Select and Patch a File\" and choose {p}.img in Download.",
    "⏹ 不等修補了。修補好之後按「③ 刷入修補檔」（刷機頁的 6c）也會自動拉回並刷入。": "⏹ Stopped waiting for the patch. Once patched, \"③ Flash patched image\" (6c on the Flash tab) also pulls it back and flashes it.",
    "⌛ 10 分鐘內沒有等到修補好的檔案。修補好之後按「③ 刷入修補檔」（刷機頁的 6c）也會自動拉回並刷入。": "⌛ No patched file appeared within 10 minutes. Once patched, \"③ Flash patched image\" (6c on the Flash tab) also pulls it back and flashes it.",
    "⏹ 已停止一鍵流程，下次按「一鍵完整刷機流程」可以從這一步繼續。": "⏹ One-click flow stopped. Next time you click \"One-click full flash flow\" you can continue from this step.",
    "3 分鐘內沒有偵測到 Sideload 模式。\n\n請確認手機畫面停在「Apply from ADB」。要再等 3 分鐘嗎？\n（選「否」會停在這一步，下次按一鍵流程可以從這一步繼續）": "Sideload mode was not detected within 3 minutes.\n\nMake sure the phone shows \"Apply from ADB\". Wait another 3 minutes?\n(Choosing \"No\" stops at this step; next time the one-click flow can continue from here)",
    "❌ 沒有偵測到 Sideload 模式，流程停在這一步，下次可以從這一步繼續。": "❌ Sideload mode not detected. The flow stopped at this step; next time you can continue from here.",
    "🔄 為了「{a}」，正在讓手機重啟到 Fastboot...": "🔄 Rebooting the phone to Fastboot for \"{a}\"...",
    "❌ 重啟到 Fastboot 失敗：{e}": "❌ Failed to reboot to Fastboot: {e}",
    "Root 分割區：": "Root partition:",
    "這是小米手機，Google USB 驅動通常綁不上。\n\n要直接安裝小米驅動嗎？\n（選「否」改走 Google 驅動）": "This is a Xiaomi phone; the Google USB driver usually doesn't bind to it.\n\nInstall the Xiaomi driver directly?\n(Choose \"No\" to use the Google driver instead)",
    "❌ 推送失敗（返回碼 {rc}），請確認手機已解鎖螢幕並允許 USB 偵錯。": "❌ Push failed (exit code {rc}). Make sure the phone screen is unlocked and USB debugging is allowed.",
    "⏳ 等待手機進入 Fastboot 模式 (最多 60 秒)...": "⏳ Waiting for the phone to enter Fastboot mode (up to 60 seconds)...",
    "❌ 等待逾時，沒有偵測到 Fastboot。請手動進入 Fastboot（多數機型是 電源鍵 + 音量減）後再按一次。": "❌ Timed out: Fastboot not detected. Enter Fastboot manually (Power + Volume Down on most models) and try again.",
    "正在取出 {p}.img": "Extracting {p}.img",
    "❌ 等待逾時，未偵測到 Fastboot 裝置。請手動進入 Fastboot 後，再按一次「③ 刷入修補檔」（刷機頁的 6c）。": "❌ Timed out: no Fastboot device detected. Enter Fastboot manually, then click \"③ Flash patched image\" (6c on the Flash tab) again.",
}


if __name__ == "__main__":
    main()

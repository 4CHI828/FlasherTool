"""測試手機版自動升級：用 0.0.1 編譯的 App 開啟後按「檢查更新」，應該跳出 GitHub 上的新版並能下載。"""
import os
import subprocess
import sys
import time

sys.argv = [sys.argv[0], sys.argv[1] if len(sys.argv) > 1 else "docs/mobile", sys.argv[2] if len(sys.argv) > 2 else "app.apk"]
here = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(here, "shots.py"), encoding="utf-8").read()
src = src[: src.index("adb(\"root\")")]  # 只取工具函式
exec(src)

adb("wait-for-device", timeout=120)
adb("shell", "settings", "put", "system", "screen_off_timeout", "1800000")
adb("shell", "pm", "disable-user", "--user", "0", "com.google.android.apps.nexuslauncher")
adb("install", "-r", sys.argv[2], timeout=180)
adb("shell", "appops", "set", PKG, "REQUEST_INSTALL_PACKAGES", "allow")
adb("shell", "am", "start", "-n", f"{PKG}/.MainActivity", "--ez", "check_update", "true")
time.sleep(15)
print("LOG0:", [n.get("text") for n in nodes() if "[" in (n.get("text") or "")][:3])
adb("shell", "ping", "-c", "1", "api.github.com")
shot("update-1-dialog")
print("UI1:", [n.get("text") for n in nodes() if n.get("text")][:30])
tap_text("下載並安裝")
time.sleep(25)
shot("update-2-install")
print("UI2:", [n.get("text") for n in nodes() if n.get("text")][:30])
print("LOG:", [n.get("text") for n in nodes() if "[" in (n.get("text") or "")][:3])
print(adb("shell", "ls", "-la", f"/data/data/{PKG}/cache/update/"))
lc = subprocess.run(["adb", "logcat", "-d", "-v", "brief"], capture_output=True).stdout.decode("utf-8", "replace")
print("=== LOGCAT ===")
print("\n".join(l for l in lc.splitlines() if "AndroidRuntime" in l or "System.err" in l or "flasher" in l.lower())[-8000:])
print("done")

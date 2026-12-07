"""在 GitHub Actions 的 Android 模擬器上執行手機版，自動操作並截圖（docs/mobile/*.png）。
模擬器同時當「對方手機」：App 透過 127.0.0.1:5555 用 Wi-Fi ADB 連回模擬器自己。"""
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

OUT = sys.argv[1] if len(sys.argv) > 1 else "docs/mobile"
os.makedirs(OUT, exist_ok=True)
PKG = "com.chi828.flasher"


def adb(*a, check=False, timeout=60):
    r = subprocess.run(["adb", *a], capture_output=True, timeout=timeout)
    out = (r.stdout or b"").decode("utf-8", "replace")
    print("$ adb", " ".join(a), "→", out.strip()[:200] if a[0] != "logcat" else out[-6000:])
    return out


def dismiss_anr():
    """模擬器偶爾跳出「Pixel Launcher isn't responding」，按 Wait 關掉"""
    for n in nodes():
        if "responding" in (n.get("text") or ""):
            tap_text("Wait", "等待")
            time.sleep(1)
            return


def shot(name):
    dismiss_anr()
    time.sleep(1.5)
    with open(os.path.join(OUT, name + ".png"), "wb") as f:
        f.write(subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True).stdout)
    print("📸", name)


def nodes():
    adb("shell", "uiautomator", "dump", "/sdcard/ui.xml")
    xml = adb("shell", "cat", "/sdcard/ui.xml")
    try:
        return list(ET.fromstring(xml[xml.find("<?xml"):] if "<?xml" in xml else xml).iter("node"))
    except Exception as e:
        print("UI dump failed", e)
        return []


def center(n):
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", n.get("bounds")))
    return (x1 + x2) // 2, (y1 + y2) // 2


def tap_text(*texts, attr="text"):
    for n in nodes():
        t = (n.get(attr) or "") + " " + (n.get("text") or "") + " " + (n.get("content-desc") or "")
        if any(s in t for s in texts):
            x, y = center(n)
            adb("shell", "input", "tap", str(x), str(y))
            time.sleep(1)
            return True
    print("找不到：", texts)
    return False


def tap_tab(text):
    """分頁標籤：文字要完全相同（避免點到標題「⚡ 刷機小幫手」）"""
    for _ in range(3):
        for n in nodes():
            if (n.get("text") or "").strip() == text:
                x, y = center(n)
                adb("shell", "input", "tap", str(x), str(y))
                time.sleep(1.5)
                return True
        dismiss_anr()
    print("找不到分頁：", text)
    return False


def type_into(hint_part, text):
    for n in nodes():
        if n.get("class", "").endswith("EditText") and hint_part in ((n.get("text") or "") + (n.get("hint") or "")):
            x, y = center(n)
            adb("shell", "input", "tap", str(x), str(y))
            time.sleep(0.5)
            adb("shell", "input", "text", text.replace(" ", "%s"))
            adb("shell", "input", "keyevent", "111")  # 收起鍵盤（ESC）
            return True
    print("找不到輸入框：", hint_part)
    return False


def allow_debugging():
    """對方（模擬器自己）跳出「允許 USB 偵錯嗎？」時勾選一律允許並按允許"""
    for _ in range(6):
        time.sleep(2)
        ns = nodes()
        if any("allow" in (n.get("text") or "").lower() or "允許" in (n.get("text") or "") for n in ns):
            for n in ns:
                if n.get("class", "").endswith("CheckBox") and n.get("checked") == "false":
                    x, y = center(n)
                    adb("shell", "input", "tap", str(x), str(y))
            for n in ns:
                t = (n.get("text") or "")
                if t.lower() in ("allow", "允許") or n.get("resource-id", "").endswith("button1"):
                    x, y = center(n)
                    adb("shell", "input", "tap", str(x), str(y))
                    print("已按允許")
                    return True
    return False


adb("root")  # 先切成 root（之後 dump 執行緒要讀 /data/anr），放在 App 連線之前，免得重啟 adbd 把連線斷掉
time.sleep(4)
# 模擬器內的 adbd 預設就在 5555 埠監聽（主機的 emulator-5554 也是靠它），App 直接連 127.0.0.1:5555 即可
adb("wait-for-device", timeout=120)
adb("shell", "netstat -tln 2>/dev/null | grep 5555 || ss -tln | grep 5555")
adb("shell", "settings", "put", "system", "screen_off_timeout", "1800000")
# CI 的模擬器很慢，Pixel Launcher 常跳「沒有回應」擋住畫面：截圖時用不到桌面，先停用
adb("shell", "pm", "disable-user", "--user", "0", "com.google.android.apps.nexuslauncher")
adb("shell", "input", "keyevent", "82")

adb("install", "-r", sys.argv[2] if len(sys.argv) > 2 else "app.apk", timeout=180)
adb("shell", "am", "start", "-n", f"{PKG}/.MainActivity")
time.sleep(5)
dismiss_anr()
shot("01-start")

dismiss_anr()
# 直接用 intent 帶入位址連線（模擬器上用鍵盤輸入不穩定）
adb("shell", "am", "force-stop", PKG)
time.sleep(1)
for attempt in range(3):
    adb("shell", "am", "start", "-n", f"{PKG}/.MainActivity", "--es", "connect", "127.0.0.1:5555")
    allow_debugging()
    time.sleep(6)
    dismiss_anr()
    if any("已連線" in (n.get("text") or "") for n in nodes()):
        break
    adb("shell", "am", "force-stop", PKG)
    time.sleep(2)
shot("02-connected")

tap_tab("⚡ 刷機")
time.sleep(2)
shot("06-flash")

tap_tab("🧰 工具")
time.sleep(1)
tap_text("擷取畫面")
time.sleep(6)
shot("03-tools")

tap_tab("📦 App")
time.sleep(4)
tap_text("全部")
time.sleep(8)
shot("04-apps")

tap_tab("⌨️ 指令")
time.sleep(1)
tap_text("機型　getprop")
time.sleep(4)
shot("05-command")

# ---- 暫時測試 ----
def find_scroll(text, tries=6):
    for _ in range(tries):
        for n in nodes():
            if text in (n.get("text") or ""):
                return True
        adb("shell", "input", "swipe", "500", "1200", "500", "500", "300")
        time.sleep(1)
    return False

def alive():
    out = adb("shell", "dumpsys", "activity", "activities")
    print("resumed:", [l.strip() for l in str(out).splitlines() if "mResumedActivity" in l or "ResumedActivity" in l][:2])

tap_tab("🧰 工具")
time.sleep(1)
find_scroll("Logcat 檢視")
shot("91-tools-bottom")
tap_text("Logcat 檢視")
time.sleep(6)
shot("92-logcat")
tap_text("關閉")
time.sleep(1)
find_scroll("查看刷機紀錄")
tap_text("查看刷機紀錄")
time.sleep(2)
shot("93-history")
tap_text("關閉")
time.sleep(1)
alive()
tap_tab("📦 App")
time.sleep(2)
for n in nodes():
    if "com.chi828.flasher" in (n.get("text") or ""):
        x, y = center(n)
        adb("shell", "input", "swipe", str(x), str(y), str(x), str(y), "900")
        break
time.sleep(2)
shot("94-select")
tap_tab("📶 連線")
time.sleep(1)
tap_text("🌓")
time.sleep(2)
tap_text("☀️")
time.sleep(3)
shot("95-theme")
tap_tab("⚡ 刷機")
time.sleep(1)
find_scroll("Root 修補")
shot("97-flash-dark")
tap_tab("📶 連線")
time.sleep(1)
alive()
find_scroll("QR Code 配對")
tap_text("QR Code 配對")
time.sleep(2)
shot("96-qr")
tap_text("取消")
alive()
print(adb("logcat", "-d", "-b", "crash"))

print("done")

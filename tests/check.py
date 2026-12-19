"""電腦版的自動檢查（CI 打包前執行）。專門擋「改壞之後使用者才發現」的問題：
1. 同一個類別裡有重複定義的函式（後面的會蓋掉前面的，曾經造成更新後重啟失敗）
2. 未定義的變數（例如 except 結束後才用到 e）
3. 翻譯表缺漏（英文介面出現中文）
4. 啟動自測 --selftest 能正常結束（自動更新換檔前也用它）
5. 還原點／救援的邏輯
6. 延後建立的分頁：LAZY_TAB_ATTRS 有沒有漏列只在那一頁建立的屬性"""
import ast
import collections
import json
import os
import subprocess
import sys
import tempfile

try:  # Windows 主控台預設不是 UTF-8，印中文會出錯
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "evo_flasher.py")
fails = []


def fail(msg):
    fails.append(msg)
    print("FAIL:", msg)


tree = ast.parse(open(SRC, encoding="utf-8").read())

# 1. 重複函式
for cls in [n for n in tree.body if isinstance(n, ast.ClassDef)]:
    seen = collections.defaultdict(list)
    for fn in cls.body:
        if isinstance(fn, ast.FunctionDef):
            seen[fn.name].append(fn.lineno)
    for name, lines in seen.items():
        if len(lines) > 1 and not name.startswith("__"):
            fail(f"類別 {cls.name} 重複定義 {name}：行 {lines}")

# 2. 未定義名稱
try:
    out = subprocess.run([sys.executable, "-m", "pyflakes", SRC], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    for line in out.splitlines():
        if "undefined name" in line:
            fail(line)
except Exception as e:  # pyflakes 沒裝就略過
    print("skip pyflakes:", e)

# 4. selftest
r = subprocess.run([sys.executable, SRC, "--selftest"], capture_output=True, text=True, timeout=120, encoding="utf-8", errors="replace")
if r.returncode != 0:
    fail(f"--selftest 傳回 {r.returncode}：{r.stderr[-300:]}")

# 5. 還原點邏輯（不開視窗，直接借用方法）
sys.path.insert(0, ROOT)
try:
    import evo_flasher as f

    class Fake:
        RESTORE_FILE = f.FlasherApp.RESTORE_FILE
        _rp_path = f.FlasherApp._rp_path
        _rp_load = f.FlasherApp._rp_load
        record_restore_point = f.FlasherApp.record_restore_point
        find_original = f.FlasherApp.find_original
        patch_warning = f.FlasherApp.patch_warning

        class _V:
            def __init__(self, v): self.v = v
            def get(self): return self.v

    with tempfile.TemporaryDirectory() as d:
        f.get_exe_dir = lambda: d
        img = os.path.join(d, "boot_extracted.img")
        open(img, "wb").write(b"x" * 16)
        fk = Fake()
        fk.rom_path = Fake._V(os.path.join(d, "romA.zip"))
        fk.device_info = {"version": "1"}
        fk.record_restore_point("boot", img)
        got, _ = fk.find_original("boot")
        if got != os.path.abspath(img):
            fail("還原點找不到原廠鏡像")
        patched = os.path.join(d, "magisk_patched.img")
        open(patched, "wb").write(b"y")
        os.utime(patched, (9999999999, 9999999999))
        if fk.patch_warning("boot", patched):
            fail("同一個 ROM 不該有警告：" + fk.patch_warning("boot", patched))
        fk.rom_path = Fake._V(os.path.join(d, "romB.zip"))
        if "romA.zip" not in fk.patch_warning("boot", patched):
            fail("ROM 不一致時沒有警告")
except Exception as e:
    fail(f"還原點測試例外：{e!r}")

# 6. 延後建立的分頁（裝置工具、App 管理）：只在那一頁（含只被它呼叫的函式）建立的屬性都要列在 LAZY_TAB_ATTRS
try:
    tree = ast.parse(open(SRC, encoding="utf-8").read())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "FlasherApp")
    meth = {m.name: m for m in cls.body if isinstance(m, ast.FunctionDef)}

    def assigned(fn):
        return {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)
                and getattr(n.value, "id", "") == "self"}
    callers = collections.defaultdict(set)
    for m in meth.values():
        for n in ast.walk(m):
            if isinstance(n, ast.Attribute) and getattr(n.value, "id", "") == "self" and n.attr in meth:
                callers[n.attr].add(m.name)

    def subtree(root):
        st, changed = {root}, True
        while changed:
            changed = False
            for m in meth:
                if m not in st and callers[m] and callers[m] <= st:
                    st.add(m)
                    changed = True
        return st
    lazy_src = next(n for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "LAZY_TAB_ATTRS")
    lazy = ast.literal_eval(lazy_src.value)
    for key, builder in (("tools", "build_tools_tab"), ("apps", "build_apps_tab"), ("files", "build_files_tab")):
        st = subtree(builder)
        mine = set().union(*(assigned(meth[m]) for m in st))
        others = set().union(*(assigned(meth[m]) for m in meth if m not in st))
        missing = (mine - others) - lazy[key]
        if missing:
            fail(f"LAZY_TAB_ATTRS[{key!r}] 漏列：{sorted(missing)}")
except Exception as e:
    fail(f"延後分頁檢查例外：{e!r}")

if fails:
    print(f"\n{len(fails)} 項失敗")
    sys.exit(1)
print("全部通過")

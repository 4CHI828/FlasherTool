"""電腦版核心邏輯的單元測試（不用接手機、不開視窗）。

執行：python -m unittest discover -s tests -v
測的是最容易改壞、出錯時又很難從介面看出來的部分：
- 鏡像判斷（檔名、檔頭）與檔案檢查
- ROM zip 判斷、讀取 metadata、找出 ROM 裡直接放的 boot.img
- payload.bin 解析與提取（完整包、增量包、SHA-256 驗證）
- bsdiff 修補
- fastboot / adb 輸出解析
- 設定檔讀取（找不到檔案、主檔壞掉改讀 .bak）
- 下載並核對 SHA-256（小米驅動用）
- 錯誤日誌（被略過的錯誤要記下來、同一處重複時不洗版）
- 自動選 boot／init_boot、偵測手機上修補好的檔案（v1.3.42）
- 線刷包 flash_all 腳本解析（v1.3.45）
"""
import bz2
import hashlib
import json
import lzma
import os
import pathlib
import sys
import tempfile
import types
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _stub_gui_modules():
    """沒有 tkinter 的環境（例如 Linux 伺服器）用假的模組代替，只為了能 import 純函式；有 tkinter 就用真的"""
    try:
        import tkinter  # noqa: F401
        import customtkinter  # noqa: F401
        return
    except Exception:
        pass

    class _Dummy:
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, name):
            return _Dummy

        def __call__(self, *a, **k):
            return _Dummy()

    def module(name):
        m = types.ModuleType(name)
        m.__getattr__ = lambda attr: _Dummy
        sys.modules[name] = m
        return m

    tk = module("tkinter")
    for sub in ("filedialog", "messagebox", "ttk", "font"):
        setattr(tk, sub, module("tkinter." + sub))
    module("customtkinter")


_stub_gui_modules()
import evo_flasher as ef  # noqa: E402


# ---------------------------------------------------------------- 測試用的小工具
def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb_int(field, value):
    return _varint(field << 3) + _varint(value)


def _pb_bytes(field, data):
    return _varint((field << 3) | 2) + _varint(len(data)) + data


def _extent(start, num):
    return _pb_int(1, start) + _pb_int(2, num)


def make_payload(parts, block=4096):
    """做一個最小的 payload.bin（版本 2）。parts = [(名稱, [ (type, blob, dst_extents, src_extents) ], 新鏡像, 舊鏡像或 None)]"""
    blobs = bytearray()
    manifest = _pb_int(3, block)
    for name, ops, new_img, old_img in parts:
        p = _pb_bytes(1, name.encode())
        if old_img is not None:
            p += _pb_bytes(6, _pb_int(1, len(old_img)) + _pb_bytes(2, hashlib.sha256(old_img).digest()))
        p += _pb_bytes(7, _pb_int(1, len(new_img)) + _pb_bytes(2, hashlib.sha256(new_img).digest()))
        for typ, blob, dst, src in ops:
            op = _pb_int(1, typ)
            if blob:
                op += _pb_int(2, len(blobs)) + _pb_int(3, len(blob))
                blobs += blob
            for s, n in src:
                op += _pb_bytes(4, _extent(s, n))
            for s, n in dst:
                op += _pb_bytes(6, _extent(s, n))
            p += _pb_bytes(8, op)
        manifest += _pb_bytes(13, p)
    head = b"CrAU" + (2).to_bytes(8, "big") + len(manifest).to_bytes(8, "big") + (0).to_bytes(4, "big")
    return head + manifest + bytes(blobs)


def make_bsdiff40(old, new):
    """做一個 BSDIFF40 修補檔：整段 old 與 new 前段逐位元組相減當 diff，多出來的放 extra"""
    x = min(len(old), len(new))
    diff = bytes((new[i] - old[i]) & 0xFF for i in range(x))
    extra = new[x:]

    def off(v):
        return (v if v >= 0 else (-v) | (1 << 63)).to_bytes(8, "little")

    ctrl = bz2.compress(off(x) + off(len(extra)) + off(0))
    d, e = bz2.compress(diff), bz2.compress(extra)
    return b"BSDIFF40" + off(len(ctrl)) + off(len(d)) + off(len(new)) + ctrl + d + e


def boot_header(kernel_size):
    return b"ANDROID!" + kernel_size.to_bytes(4, "little") + b"\0" * 52


class TmpDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name, data):
        path = os.path.join(self.d, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def make_zip(self, name, members, compress=zipfile.ZIP_DEFLATED):
        path = os.path.join(self.d, name)
        with zipfile.ZipFile(path, "w", compress) as zf:
            for n, data in members.items():
                zf.writestr(n, data)
        return path


# ---------------------------------------------------------------- 鏡像判斷
class ImageDetectionTest(TmpDirTest):
    def test_parse_version(self):
        self.assertEqual(ef.parse_version("v1.3.40"), (1, 3, 40))
        self.assertEqual(ef.parse_version("2.0"), (2, 0, 0))
        self.assertEqual(ef.parse_version(""), (0, 0, 0))
        self.assertGreater(ef.parse_version("v1.3.40"), ef.parse_version("v1.3.39"))

    def test_classify_image_prefers_longer_names(self):
        self.assertEqual(ef.classify_image("init_boot.img"), "init_boot")
        self.assertEqual(ef.classify_image("vendor_boot.img"), "vendor_boot")
        self.assertEqual(ef.classify_image("boot.img"), "boot")
        self.assertEqual(ef.classify_image(os.path.join("roms", "boot_a.img")), "boot")
        self.assertEqual(ef.classify_image("init_boot-v2.img"), "init_boot")
        self.assertEqual(ef.classify_image("DTBO.IMG"), "dtbo")
        self.assertEqual(ef.classify_image("magisk_patched-28100_abc.img"), "patched")
        self.assertIsNone(ef.classify_image("bootloader.img"))
        self.assertIsNone(ef.classify_image("system.img"))

    def test_sniff_image(self):
        self.assertEqual(ef.sniff_image(self.write("a.img", boot_header(1234))), ("boot", "boot"))
        self.assertEqual(ef.sniff_image(self.write("b.img", boot_header(0))), ("init_boot", "boot"))
        self.assertEqual(ef.sniff_image(self.write("c.img", b"VNDRBOOT" + b"\0" * 56)), ("vendor_boot", "vendor_boot"))
        self.assertEqual(ef.sniff_image(self.write("d.img", b"\xd7\xb7\xab\x1e" + b"\0" * 60))[0], "dtbo")
        self.assertEqual(ef.sniff_image(self.write("e.img", b"\x1e\xab\xb7\xd7" + b"\0" * 60))[0], "dtbo")
        self.assertEqual(ef.sniff_image(self.write("f.img", b"AVB0" + b"\0" * 60))[0], "vbmeta")
        self.assertEqual(ef.sniff_image(self.write("g.img", b"hello")), (None, "unknown"))
        self.assertEqual(ef.sniff_image(os.path.join(self.d, "missing.img")), (None, "unreadable"))

    def test_zip_image_members(self):
        z = self.make_zip("imgs.zip", {"boot.img": b"x", "init_boot.img": b"y", "sub/dtbo.img": b"z",
                                        "magisk_patched.img": b"p", "readme.txt": b"t"})
        self.assertEqual(ef.zip_image_members(z), {"boot": "boot.img", "init_boot": "init_boot.img"})
        self.assertEqual(ef.zip_image_members(self.write("bad.zip", b"not a zip")), {})


# ---------------------------------------------------------------- ROM zip
class RomTest(TmpDirTest):
    META = ("post-build=Xiaomi/raphael/raphael:14/UKQ1/1:user/release-keys\n"
            "post-security-patch-level=2026-11-01\nota-type=AB\npre-device=raphael,raphaelin\n")

    def test_rom_kind_and_looks_like_rom(self):
        ab = self.make_zip("ab.zip", {"payload.bin": b"CrAU"})
        script = self.make_zip("script.zip", {"META-INF/com/google/android/update-binary": b"#!"})
        other = self.make_zip("other.zip", {"boot.img": b"x"})
        self.assertEqual(ef.rom_kind(ab), "payload")
        self.assertEqual(ef.rom_kind(script), "script")
        self.assertIsNone(ef.rom_kind(other))
        self.assertEqual(ef.rom_kind(os.path.join(self.d, "payload.bin")), "bin")
        self.assertTrue(ef.looks_like_rom_zip(ab))
        self.assertTrue(ef.looks_like_rom_zip(script))
        self.assertFalse(ef.looks_like_rom_zip(other))
        self.assertFalse(ef.looks_like_rom_zip(self.write("bad.zip", b"nope")))

    def test_rom_info_reads_metadata(self):
        z = self.make_zip("rom.zip", {"payload.bin": b"CrAU" + b"\0" * 20, "META-INF/com/android/metadata": self.META},
                          zipfile.ZIP_STORED)
        info = ef.rom_info(z)
        self.assertTrue(info["ok"])
        self.assertEqual(info["kind"], "payload.bin")
        self.assertEqual(info["android"], "14")
        self.assertEqual(info["patch"], "2026-11-01")
        self.assertEqual(info["ota"], "AB")

    def test_rom_info_bad_and_truncated(self):
        self.assertEqual(ef.rom_info(self.write("bad.zip", b"garbage" * 10))["error"], "badzip")
        self.assertEqual(ef.rom_info(os.path.join(self.d, "none.zip"))["error"], "not found")
        z = self.make_zip("cut.zip", {"payload.bin": b"\0" * 5000, "a.txt": b"a"}, zipfile.ZIP_STORED)
        data = pathlib.Path(z).read_bytes()
        # 模擬下載不完整：保留中央目錄，但把 payload.bin 的資料截掉一段（中央目錄的位置也要跟著移）
        info = zipfile.ZipFile(z).getinfo("payload.bin")
        cut = info.header_offset + 2000
        tail_start = data.rfind(b"PK\x01\x02", 0, data.rfind(b"PK\x01\x02"))  # 第一個中央目錄項
        tail = bytearray(data[tail_start:])
        removed = tail_start - cut
        eocd = tail.rfind(b"PK\x05\x06")
        cd_off = int.from_bytes(tail[eocd + 16:eocd + 20], "little") - removed
        tail[eocd + 16:eocd + 20] = cd_off.to_bytes(4, "little")
        trunc = self.write("trunc.zip", data[:cut] + bytes(tail))
        self.assertEqual(ef.rom_info(trunc).get("error"), "truncated")

    def test_rom_target_devices(self):
        z = self.make_zip("rom.zip", {"payload.bin": b"x", "META-INF/com/android/metadata": self.META})
        self.assertEqual(ef.rom_target_devices(z), ["raphael", "raphaelin"])
        s = self.make_zip("s.zip", {"META-INF/com/google/android/updater-script":
                                    'assert(getprop("ro.product.device") == "cepheus" || getprop("ro.build.product") == "x" || '
                                    'getprop("ro.device") == "cepheus");'})
        self.assertEqual(ef.rom_target_devices(s), ["cepheus"])
        self.assertEqual(ef.rom_target_devices(self.write("bad.zip", b"x")), [])

    def test_find_rom_image_member(self):
        names = ["META-INF/x", "images/BOOT.img", "init_boot.img", "vendor_boot.img"]
        self.assertEqual(ef.find_rom_image_member(names, "boot"), "images/BOOT.img")
        self.assertEqual(ef.find_rom_image_member(names, "init_boot"), "init_boot.img")
        self.assertIsNone(ef.find_rom_image_member(names, "dtbo"))
        self.assertIsNone(ef.find_rom_image_member(["firmware/boot.img"], "boot"))


# ---------------------------------------------------------------- 刷機前檢查
class CheckFilesTest(TmpDirTest):
    def test_missing_rom(self):
        _items, _msg, level = ef.check_files({}, "", "", "")
        self.assertEqual(level, "missing")

    def test_all_good(self):
        boot = self.write("boot.img", boot_header(10))
        rom = self.make_zip("rom.zip", {"payload.bin": b"x"})
        items, _msg, level = ef.check_files({"boot": boot}, rom, "", "")
        self.assertEqual(level, "ok")
        self.assertIn(("boot", "ok"), [(n, s) for n, s, _ in items])

    def test_warns_when_content_does_not_match_slot(self):
        rom = self.make_zip("rom.zip", {"payload.bin": b"x"})
        init_boot_content = self.write("boot.img", boot_header(0))
        items, _msg, level = ef.check_files({"boot": init_boot_content}, rom, "", "")
        self.assertEqual(level, "warn")
        vendor = self.write("dtbo.img", b"VNDRBOOT" + b"\0" * 56)
        _items, _msg, level = ef.check_files({"dtbo": vendor}, rom, "", "")
        self.assertEqual(level, "warn")

    def test_payload_bin_alone_is_warned(self):
        pb = self.write("payload.bin", b"CrAU")
        _items, _msg, level = ef.check_files({}, pb, "", "")
        self.assertEqual(level, "warn")

    def test_rom_for_other_device(self):
        rom = self.make_zip("rom.zip", {"payload.bin": b"x", "META-INF/com/android/metadata": "pre-device=cepheus\n"})
        _items, _msg, level = ef.check_files({}, rom, "", "", codename="raphael")
        self.assertEqual(level, "warn")
        _items, _msg, level = ef.check_files({}, rom, "", "", codename="cepheus")
        self.assertEqual(level, "ok")

    def test_missing_root_file(self):
        rom = self.make_zip("rom.zip", {"payload.bin": b"x"})
        _items, _msg, level = ef.check_files({}, rom, os.path.join(self.d, "Magisk.apk"), "")
        self.assertEqual(level, "missing")


# ---------------------------------------------------------------- payload.bin
class PayloadTest(TmpDirTest):
    BS = 4096

    def test_full_payload_extract(self):
        bs = self.BS
        blk0 = os.urandom(bs)
        blk1 = bytes(range(256)) * 16
        blk2 = b"\x55" * bs
        new = blk0 + blk1 + b"\0" * bs + blk2
        ops = [
            (0, blk0, [(0, 1)], []),                       # REPLACE
            (8, lzma.compress(blk1), [(1, 1)], []),        # REPLACE_XZ
            (6, b"", [(2, 1)], []),                        # ZERO
            (1, bz2.compress(blk2), [(3, 1)], []),         # REPLACE_BZ
        ]
        other = b"\x11" * bs
        pb = self.write("payload.bin", make_payload([("boot", ops, new, None),
                                                     ("dtbo", [(0, other, [(0, 1)], [])], other, None)]))
        f, base, length = ef.open_payload(pb)
        with f:
            pl = ef.parse_payload(f, base, length)
        self.assertEqual(pl["block"], bs)
        self.assertEqual([p["name"] for p in pl["parts"]], ["boot", "dtbo"])
        self.assertFalse(pl["parts"][0]["incremental"])
        self.assertEqual(pl["parts"][0]["unsupported"], [])

        out = os.path.join(self.d, "boot.img")
        seen = []
        ef.payload_extract(pb, "boot", out, progress=lambda done, total: seen.append((done, total)))
        self.assertEqual(pathlib.Path(out).read_bytes(), new)
        self.assertEqual(seen[-1], (4 * bs, 4 * bs))

    def test_payload_inside_stored_zip(self):
        bs = self.BS
        img = b"\x42" * bs
        payload = make_payload([("init_boot", [(0, img, [(0, 1)], [])], img, None)])
        rom = self.make_zip("rom.zip", {"META-INF/com/android/metadata": "x=y\n", "payload.bin": payload},
                            zipfile.ZIP_STORED)
        out = os.path.join(self.d, "init_boot.img")
        ef.payload_extract(rom, "init_boot", out)
        self.assertEqual(pathlib.Path(out).read_bytes(), img)

    def test_truncates_to_partition_size(self):
        bs = self.BS
        img = b"\x07" * (bs + 100)
        padded = img + b"\0" * (bs - 100)
        payload = make_payload([("boot", [(0, padded, [(0, 2)], [])], img, None)])
        out = os.path.join(self.d, "boot.img")
        ef.payload_extract(self.write("payload.bin", payload), "boot", out)
        self.assertEqual(pathlib.Path(out).read_bytes(), img)

    def test_errors(self):
        bs = self.BS
        img = b"\x01" * bs
        good = make_payload([("boot", [(0, img, [(0, 1)], [])], img, None)])
        pb = self.write("payload.bin", good)
        with self.assertRaises(ef.PayloadError):
            ef.payload_extract(pb, "vendor_boot", os.path.join(self.d, "x.img"))
        # 內容被改過 → SHA-256 驗證失敗
        bad = bytearray(good)
        bad[-1] ^= 0xFF
        with self.assertRaises(ef.PayloadError):
            ef.payload_extract(self.write("bad.bin", bytes(bad)), "boot", os.path.join(self.d, "y.img"))
        # 檔案被截斷
        with self.assertRaises(ef.PayloadError):
            ef.payload_extract(self.write("cut.bin", good[:-10]), "boot", os.path.join(self.d, "z.img"))
        # 不是 payload
        with self.assertRaises(ef.PayloadError):
            ef.open_payload(self.write("nope.zip", b"PK nothing"))
        # 壓縮過的 payload.bin 不能直接讀
        rom = self.make_zip("deflated.zip", {"payload.bin": good}, zipfile.ZIP_DEFLATED)
        with self.assertRaises(ef.PayloadError):
            ef.open_payload(rom)
        # 不支援的格式（PUFFDIFF）
        puff = make_payload([("boot", [(9, b"zz", [(0, 1)], [(0, 1)])], img, img)])
        with self.assertRaises(ef.PayloadError):
            ef.payload_extract(self.write("puff.bin", puff), "boot", os.path.join(self.d, "p.img"), self.write("old.img", img))

    def test_incremental_payload(self):
        bs = self.BS
        old = os.urandom(bs) + os.urandom(bs)
        new_blk1 = bytes((b + 3) & 0xFF for b in old[bs:]) + b"extra!"  # 第二塊改過，多出的部分會被截掉
        new = old[:bs] + new_blk1[:bs]
        ops = [
            (4, b"", [(0, 1)], [(0, 1)]),                                  # SOURCE_COPY
            (5, make_bsdiff40(old[bs:], new[bs:]), [(1, 1)], [(1, 1)]),    # SOURCE_BSDIFF
        ]
        pb = self.write("inc.bin", make_payload([("boot", ops, new, old)]))
        f, base, length = ef.open_payload(pb)
        with f:
            part = ef.parse_payload(f, base, length)["parts"][0]
        self.assertTrue(part["incremental"])
        out = os.path.join(self.d, "new_boot.img")
        with self.assertRaises(ef.PayloadError):  # 增量包一定要有舊版鏡像
            ef.payload_extract(pb, "boot", out)
        with self.assertRaises(ef.PayloadError):  # 舊版鏡像不對
            ef.payload_extract(pb, "boot", out, self.write("wrong.img", b"\0" * (2 * bs)))
        ef.payload_extract(pb, "boot", out, self.write("old.img", old))
        self.assertEqual(pathlib.Path(out).read_bytes(), new)


# ---------------------------------------------------------------- bsdiff
class RootPartitionTest(TmpDirTest):
    """新手頁自動選 Root 分割區：看 ROM 裡有沒有 init_boot，沒有 ROM 時看手機出廠 API"""
    BS = 4096

    def _payload(self, names):
        img = b"\x22" * self.BS
        return make_payload([(n, [(0, img, [(0, 1)], [])], img, None) for n in names])

    def test_payload_with_init_boot(self):
        pb = self.write("payload.bin", self._payload(["boot", "init_boot", "vendor_boot"]))
        self.assertEqual(ef.rom_root_partition(pb), "init_boot")

    def test_payload_boot_only(self):
        pb = self.write("payload.bin", self._payload(["boot", "dtbo"]))
        self.assertEqual(ef.rom_root_partition(pb), "boot")

    def test_ab_zip_with_payload(self):
        z = self.make_zip("rom.zip", {"payload.bin": self._payload(["init_boot", "boot"])}, compress=zipfile.ZIP_STORED)
        self.assertEqual(ef.rom_root_partition(z), "init_boot")

    def test_non_ab_zip(self):
        z = self.make_zip("raphael.zip", {"boot.img": boot_header(4), "system.new.dat.br": b"x"})
        self.assertEqual(ef.rom_root_partition(z), "boot")

    def test_not_a_rom(self):
        self.assertIsNone(ef.rom_root_partition(self.make_zip("x.zip", {"readme.txt": b"hi"})))
        self.assertIsNone(ef.rom_root_partition(self.write("junk.bin", b"nope")))
        self.assertIsNone(ef.rom_root_partition(os.path.join(self.d, "missing.zip")))

    def test_device_first_api(self):
        self.assertEqual(ef.device_root_partition("33"), "init_boot")
        self.assertEqual(ef.device_root_partition(34), "init_boot")
        self.assertEqual(ef.device_root_partition("28"), "boot")
        self.assertIsNone(ef.device_root_partition(""))
        self.assertIsNone(ef.device_root_partition(None))


class PatchedStatTest(unittest.TestCase):
    """推送修補後，電腦版用 stat 輸出判斷手機 Download 裡有沒有這次修補好的檔案"""

    def test_new_file(self):
        out = "12345678 1700000100 /sdcard/Download/magisk_patched-28100_AbCdE.img\n"
        self.assertEqual(ef.parse_patched_stat(out, since=1700000000),
                         ("/sdcard/Download/magisk_patched-28100_AbCdE.img", 12345678))

    def test_old_file_ignored(self):
        out = "12345678 1690000000 /sdcard/Download/magisk_patched-old.img"
        self.assertIsNone(ef.parse_patched_stat(out, since=1700000000))

    def test_unknown_phone_time_accepts(self):
        out = "100 5 /sdcard/Download/kernelsu_patched_x.img"
        self.assertEqual(ef.parse_patched_stat(out, since=None), ("/sdcard/Download/kernelsu_patched_x.img", 100))

    def test_no_file_or_garbage(self):
        for out in ("", "stat: cannot stat '/sdcard/Download/*patched*.img': No such file or directory", None):
            self.assertIsNone(ef.parse_patched_stat(out, since=1))


class BspatchTest(unittest.TestCase):
    def test_add_bytes_wraps(self):
        self.assertEqual(ef.add_bytes(b"\xff\x01\x80", b"\x02\x02\x80"), b"\x01\x03\x00")
        self.assertEqual(ef.add_bytes(b"", b""), b"")

    def test_bspatch_roundtrip(self):
        old = b"The quick brown fox jumps over the lazy dog" * 50
        new = old.replace(b"fox", b"cat") + b" and then some new tail"
        self.assertEqual(ef.bspatch(old, make_bsdiff40(old, new)), new)

    def test_bspatch_rejects_garbage(self):
        with self.assertRaises(ef.PayloadError):
            ef.bspatch(b"abc", b"NOTADIFF" + b"\0" * 32)


# ---------------------------------------------------------------- 指令輸出解析
class ParseTest(unittest.TestCase):
    def test_getvar_all(self):
        text = ("(bootloader) unlocked: yes\n(bootloader) current-slot: a\n"
                "(bootloader) product: raphael\n(bootloader) unlocked: no\nall: Done!!\n")
        v = ef.parse_getvar_all(text)
        self.assertEqual(v["unlocked"], "yes")  # 重複的取第一個
        self.assertEqual(v["current-slot"], "a")
        self.assertEqual(v["product"], "raphael")

    def test_getprop(self):
        p = ef.parse_getprop("[ro.product.device]: [raphael]\n[ro.build.version.release]: [17]\n")
        self.assertEqual(p, {"ro.product.device": "raphael", "ro.build.version.release": "17"})

    def test_adb_devices(self):
        text = ("* daemon not running; starting now at tcp:5037\nList of devices attached\n"
                "8176cf50\tdevice\n192.168.1.5:5555\tunauthorized\n\n")
        # 第一行（標題）會被略過；有 daemon 訊息時標題變成第二行
        self.assertEqual(ef.parse_adb_devices("List of devices attached\n8176cf50\tdevice\nemulator-5554\toffline\n"),
                         [("8176cf50", "device"), ("emulator-5554", "offline")])
        self.assertIn(("192.168.1.5:5555", "unauthorized"), ef.parse_adb_devices(text))

    def test_fastboot_devices(self):
        self.assertEqual(ef.parse_fastboot_devices("8176cf50\tfastboot\nabc\tfastbootd\n\nwaiting\n"),
                         [("8176cf50", "fastboot"), ("abc", "fastboot")])

    def test_read_battery(self):
        self.assertEqual(ef.read_battery("  level: 85\n"), 85)
        self.assertEqual(ef.read_battery("100\n"), 100)
        self.assertIsNone(ef.read_battery("level: 150"))
        self.assertIsNone(ef.read_battery(""))


# ---------------------------------------------------------------- 設定檔
class SettingsTest(TmpDirTest):
    def setUp(self):
        super().setUp()
        self._orig = ef.get_exe_dir
        ef.get_exe_dir = lambda: self.d

    def tearDown(self):
        ef.get_exe_dir = self._orig
        super().tearDown()

    def test_no_settings_file_gives_defaults(self):
        self.assertEqual(ef.load_settings(), {})

    def test_falls_back_to_backup(self):
        self.write("flasher_settings.json", b"{ broken")
        self.write("flasher_settings.json.bak", json.dumps({"lang": "en"}).encode())
        self.assertEqual(ef.load_settings(), {"lang": "en"})

    def test_example_file_has_no_personal_paths(self):
        path = os.path.join(ROOT, "flasher_settings.example.json")
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)
        text = json.dumps(data)
        self.assertNotIn("Users", text)
        self.assertNotIn(":\\\\", text)

    def test_personal_files_not_tracked(self):
        ignore = pathlib.Path(ROOT, ".gitignore").read_text(encoding="utf-8").split()
        for name in ("flasher_settings.json", "xiaomi_usb_driver.rar"):
            self.assertIn(name, ignore)


# ---------------------------------------------------------------- 下載並核對（小米驅動）
class DownloadVerifiedTest(TmpDirTest):
    def test_ok_and_mismatch(self):
        src = self.write("src/driver.rar", b"driver bytes")
        url = pathlib.Path(src).as_uri()
        good = hashlib.sha256(b"driver bytes").hexdigest()
        dest = os.path.join(self.d, "drivers", "xiaomi_usb_driver.rar")
        self.assertEqual(ef.download_verified(url, dest, good.upper()), dest)
        self.assertEqual(pathlib.Path(dest).read_bytes(), b"driver bytes")
        os.remove(dest)
        with self.assertRaises(ValueError):
            ef.download_verified(url, dest, "0" * 64)
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(os.path.exists(dest + ".part"))

    def test_missing_url_leaves_nothing(self):
        dest = os.path.join(self.d, "drivers", "x.rar")
        with self.assertRaises(Exception):
            ef.download_verified(pathlib.Path(self.d, "nope.rar").as_uri(), dest, "0" * 64)
        self.assertFalse(os.path.exists(dest + ".part"))

    def test_driver_url_points_to_drivers_release(self):
        self.assertEqual(ef.XIAOMI_DRIVER_URL,
                         "https://github.com/4CHI828/FlasherTool/releases/download/drivers/xiaomi_usb_driver.rar")
        self.assertRegex(ef.XIAOMI_DRIVER_SHA256, r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------- 錯誤日誌
class ErrorLogTest(unittest.TestCase):
    def setUp(self):
        import io
        import logging
        self.logging = logging
        self.buf = io.StringIO()
        self.handler = logging.StreamHandler(self.buf)
        self.handler.setFormatter(logging.Formatter("%(levelname)s [%(funcName)s] %(message)s"))
        ef._errlog.addHandler(self.handler)
        ef._err_seen.clear()

    def tearDown(self):
        ef._errlog.removeHandler(self.handler)
        ef._err_seen.clear()

    def test_broad_error_logged_with_traceback(self):
        def flash_step():
            try:
                raise RuntimeError("boom 123")
            except Exception:
                ef.log_exc()
            return "繼續"
        self.assertEqual(flash_step(), "繼續")  # 原本的流程不受影響
        out = self.buf.getvalue()
        self.assertIn("WARNING [flash_step] RuntimeError: boom 123", out)
        self.assertIn("Traceback", out)

    def test_debug_and_missing_file_are_one_line(self):
        try:
            int("x")
        except ValueError:
            ef.log_exc(self.logging.DEBUG)
        try:
            open(os.path.join(tempfile.gettempdir(), "no_such_flasher_file.json"))
        except Exception:
            ef.log_exc()
        out = self.buf.getvalue()
        self.assertIn("DEBUG", out)
        self.assertIn("INFO", out)
        self.assertNotIn("Traceback", out)

    def test_repeats_in_a_loop_are_counted_not_flooded(self):
        for _ in range(50):
            try:
                raise OSError("same place")
            except Exception:
                ef.log_exc()
        self.assertEqual(self.buf.getvalue().count("WARNING"), 1)
        (seen,) = ef._err_seen.values()
        self.assertEqual(seen[1], 49)

    def test_outside_except_does_nothing(self):
        ef.log_exc()
        self.assertEqual(self.buf.getvalue(), "")

    def test_setup_writes_file_in_logs_folder(self):
        import sys as _sys
        import threading
        old = (ef._ERROR_LOG_FILE, ef.get_exe_dir, _sys.excepthook, threading.excepthook, list(ef._errlog.handlers))
        with tempfile.TemporaryDirectory() as d:
            try:
                ef._ERROR_LOG_FILE = None
                ef.get_exe_dir = lambda: d
                path = ef.setup_error_log()
                self.assertEqual(path, os.path.join(d, "logs", ef.ERROR_LOG_NAME))
                self.assertEqual(ef.error_log_file(), path)
                try:
                    raise KeyError("partition")
                except Exception:
                    ef.log_exc()
                for h in ef._errlog.handlers:
                    h.flush()
                text = pathlib.Path(path).read_text(encoding="utf-8")
                self.assertIn("啟動", text)
                self.assertIn("KeyError", text)
            finally:
                for h in ef._errlog.handlers:
                    if h not in old[4]:
                        ef._errlog.removeHandler(h)
                        h.close()
                ef._ERROR_LOG_FILE, ef.get_exe_dir, _sys.excepthook, threading.excepthook = old[:4]


class LsParseTest(unittest.TestCase):
    """檔案管理：解析手機 ls -lA 的輸出"""

    def test_parse(self):
        out = "\n".join([
            "total 48",
            "drwxrwx--x 2 root sdcard_rw 3452 2026-12-01 10:20 Download",
            "-rw-rw---- 1 u0_a1 media_rw 1048576 2026-12-18 09:05 my photo.jpg",
            "lrw-r--r-- 1 root root 21 2009-01-01 08:00 sdcard -> /storage/self/primary",
            "ls: /sdcard/secret: Permission denied",
        ])
        items, errs = ef.parse_ls_la(out)
        self.assertEqual([i["name"] for i in items], ["Download", "my photo.jpg", "sdcard"])
        self.assertEqual([i["kind"] for i in items], ["dir", "file", "link"])
        self.assertEqual(items[1]["size"], 1048576)
        self.assertEqual(errs, ["ls: /sdcard/secret: Permission denied"])


class FastbootRomScriptTest(unittest.TestCase):
    """線刷包 flash_all 腳本解析：機型、刷入指令、略過上鎖、Pixel 的 -w update"""

    def write(self, d, name, text):
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_xiaomi_bat(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, "flash_all.bat", "\n".join([
                'fastboot %* getvar product 2>&1 | findstr /r /c:"^product: *raphael" || exit /B 1',
                'fastboot %* erase boot_ab || @echo "Erase boot error" && exit /B 1',
                r'fastboot %* flash boot_ab %~dp0images\boot.img || @echo "Flash boot error" && exit /B 1',
                r'fastboot %* flash userdata %~dp0images\userdata.img',
                "fastboot %* oem lock",
                "fastboot %* flashing lock",
                "fastboot %* set_active a",
                "fastboot %* reboot",
            ]))
            cmds, product = ef.parse_flash_script(p, d)
            self.assertEqual(product, "raphael")
            self.assertIn(["flash", "boot_ab", os.path.join(d, "images", "boot.img")], cmds)
            self.assertFalse(any("lock" in " ".join(c) for c in cmds))  # 絕不上鎖
            self.assertEqual(cmds[-1], ["reboot"])
            self.assertEqual(ef.fb_sub(cmds[0]), ("erase", "boot_ab"))

    def test_anti_rollback_version(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, "flash_all.bat", "set CURRENT_ANTI_VER=3\nfastboot %* flash boot %~dp0images\\boot.img\n")
            self.assertEqual(ef.parse_anti_ver(p), 3)
            q = self.write(d, "flash-all.sh", "fastboot flash boot boot.img\n")
            self.assertIsNone(ef.parse_anti_ver(q))

    def test_pixel_sh(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, "flash-all.sh", "\n".join([
                "#!/bin/sh", "fastboot flash bootloader bootloader-x.img", "fastboot reboot-bootloader",
                "sleep 5", "fastboot -w update image-x.zip"]))
            cmds, product = ef.parse_flash_script(p, d)
            self.assertIsNone(product)
            self.assertIn(["__wait__"], cmds)
            self.assertEqual(cmds[-1], ["-w", "update", os.path.join(d, "image-x.zip")])
            self.assertEqual(ef.fb_sub(cmds[-1])[0], "update")
            self.assertEqual(ef.find_fastboot_rom_root(d), d)


if __name__ == "__main__":
    unittest.main()

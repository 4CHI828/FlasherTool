# FlasherTool - CHICHI828

**[繁體中文](README.md)** · English

A universal Android flashing and root tool: a **Windows app** (Python + customtkinter) plus an **Android app** that lets one phone flash another. Works with A/B and non-A/B devices.

Latest: **Windows v1.3.42** · **Android v0.8.1**

**[⬇️ Download FlasherTool.exe (v1.3.42)](https://github.com/4CHI828/FlasherTool/releases/latest)** · **[📖 Guide website](https://4chi828.github.io/FlasherTool/en.html)**

![Easy tab](docs/screenshot-easy.png)

At the top of the Easy tab, first choose what you want:

- **🔓 I want Root (keep system)**: ① Connect → ② Extract boot and push to phone → ③ Flash patched boot. Only boot is patched; system and data stay.
- **📦 I want to flash a ROM (new system)**: ① Connect → ② Pick the ROM, reboot to Recovery → ③ Sideload it. Existing root is lost.

Also: **🧰 Flash fastboot ROM** (Xiaomi .tgz, Pixel factory images; model and anti-rollback checks, never locks the bootloader), **📦 Fastboot payload.bin flashing**, **📁 File manager** (sort, search, drag out, progress), **🖥️ Screen mirroring (scrcpy, with audio)**, **🧹 Xiaomi / HyperOS debloat** (no root, restorable), **🧾 One-click problem report**, **🛡️ Back up modem / IMEI**, **🔁 Re-root after a system update**.

In Root mode, the root partition (boot or init_boot) is picked for you; after ② the phone opens Magisk / KernelSU / APatch and the patched file is pulled back automatically. Blue = safe, red = writes to the phone, orange = rescue; advanced features live in the other tabs.

## 🆕 New in v1.3.42 / Android v0.8.0

- **🧾 Error log**: Windows writes `logs/flasher_error.log` next to the program (Device tools → 🔍 Connection check → 📂 Open error log) and adds it to the diagnostic report; Android: Tools → Flash history → 🧾 View error log (view, share, clear)
- **🩹 Fewer clicks to root**: after pushing boot, the root app opens on the phone and the patched file is pulled back as soon as it appears, then you are asked whether to flash it (waits up to 10 minutes)
- **🎯 boot or init_boot picked automatically**: from the ROM, or from the Android version the phone shipped with (Android 13 or later → init_boot); your own choice is kept
- **🔌 Phone not found**: re-checks every 30 seconds and offers to install a missing driver; Xiaomi phones get the Xiaomi driver from the [drivers release](https://github.com/4CHI828/FlasherTool/releases/tag/drivers), checked with SHA-256
- **⚡ Fastboot when needed**: switching slots or restoring a backup offers to reboot to Fastboot and continue
- **🔁 One-click flow resumes**: sideload starts when detected; within 48 hours you can continue from the step that failed
- **📊 Progress when extracting boot**: percentage and time left
- **📲 Android app**: keeps the stock boot / init_boot before Magisk patching and restores it in one tap (OTG); the flash confirmation shows the model and bootloader lock state

<details><summary>More screenshots: Flash / Device tools / App manager</summary>

![Flash](docs/screenshot.png)
![Device tools](docs/screenshot-tools.png)
![App manager](docs/screenshot-apps.png)

</details>

## 📱 Android app

**[⬇️ Download the Android APK (v0.8.0)](https://github.com/4CHI828/FlasherTool/releases/download/android-v0.8.0/FlasherTool-Mobile-v0.8.0.apk)** · [all Android versions](https://github.com/4CHI828/FlasherTool/releases?q=android&expanded=true)

Use one phone to operate another: over **Wi-Fi** you can view device info, take screenshots and manage apps; over an **OTG cable** you can also flash images in Bootloader / Recovery mode, switch slots, sideload ROMs and restore the stock boot after a bootloop, so you can rescue a phone without a PC. App errors and crashes are recorded in an error log you can share.

| Connect | Flash | Tools | Apps | Command |
|:---:|:---:|:---:|:---:|:---:|
| <img src="docs/mobile/02-connected.png" width="170"> | <img src="docs/mobile/06-flash.png" width="170"> | <img src="docs/mobile/03-tools.png" width="170"> | <img src="docs/mobile/04-apps.png" width="170"> | <img src="docs/mobile/05-command.png" width="170"> |

## Features (Windows)

- **🚀 Easy tab**: step bar, ROM picker with model/integrity check, one-click "extract boot and push to phone", confirmation summary before flashing
- **⚡ Flash**: one-click full flow (pre-images → Recovery → Sideload ROM → Root) that can resume from the failed step, flash any partition, flash several images at once, Sideload ROM / Magisk / KSU, A/B slot switching (reboots to Fastboot for you), bootloader unlock
- **🧰 Device tools**: reboot to any mode, screenshot and screen recording, Logcat, wireless ADB, partition backup and restore with SHA-256
- **📦 App manager**: icons, names, versions; batch install APK / XAPK with OBB; backup, disable, remove
- **🔌 USB drivers (Windows)**: re-checks every 30 seconds when no phone is found and offers to install the missing driver (Xiaomi driver from the drivers release, or the Google USB driver)
- **🛡️ Safety**: restore point for the original boot, "🛟 Bootloop? Rescue" button, vbmeta option, battery and model checks, auto-update with self-test and rollback
- **Built-in command line**: type adb / fastboot / system commands directly
- **Error log**: internal errors are recorded in `logs/flasher_error.log` next to the program (📂 Open error log); the diagnostic report includes it

## Run

```
pip install customtkinter tkinterdnd2 pillow qrcode
python evo_flasher.py
```

`tkinterdnd2` (drag & drop), `pillow` (window icon on macOS / Linux) and `qrcode` (wireless pairing QR code) are optional.

Or download `FlasherTool.exe` from Releases; no installation needed. On first run it offers to download ADB / Fastboot and USB drivers.

## Warning

Flashing is risky. Back up your data first and make sure the bootloader is unlocked and the images match your model.

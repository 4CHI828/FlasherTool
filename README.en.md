# FlasherTool - CHICHI828

**[繁體中文](README.md)** · English

A universal Android flashing and root tool: a **Windows app** (Python + customtkinter) plus an **Android app** that lets one phone flash another. Works with A/B and non-A/B devices.

**[⬇️ Download FlasherTool.exe](https://github.com/4CHI828/FlasherTool/releases/latest)** · **[📖 Guide website](https://4chi828.github.io/FlasherTool/en.html)**

![Easy tab](docs/screenshot-easy.png)

Just follow the three steps on the Easy tab: **① Connect → ② Get & patch boot → ③ Flash**. Blue = safe, red = writes to the phone, orange = rescue; advanced features live in the other tabs.

<details><summary>More screenshots: Flash / Device tools / App manager</summary>

![Flash](docs/screenshot.png)
![Device tools](docs/screenshot-tools.png)
![App manager](docs/screenshot-apps.png)

</details>

## 📱 Android app

**[⬇️ Download the Android APK](https://github.com/4CHI828/FlasherTool/releases?q=android&expanded=true)**

Use one phone to operate another: over **Wi-Fi** you can view device info, take screenshots and manage apps; over an **OTG cable** you can also flash images in Bootloader / Recovery mode, switch slots and sideload ROMs, so you can rescue a phone without a PC.

| Connect | Flash | Tools | Apps | Command |
|:---:|:---:|:---:|:---:|:---:|
| <img src="docs/mobile/02-connected.png" width="170"> | <img src="docs/mobile/06-flash.png" width="170"> | <img src="docs/mobile/03-tools.png" width="170"> | <img src="docs/mobile/04-apps.png" width="170"> | <img src="docs/mobile/05-command.png" width="170"> |

## Features (Windows)

- **🚀 Easy tab**: step bar, ROM picker with model/integrity check, one-click "extract boot and push to phone", confirmation summary before flashing
- **⚡ Flash**: one-click full flow (pre-images → Recovery → Sideload ROM → Root), flash any partition, flash several images at once, Sideload ROM / Magisk / KSU, A/B slot switching, bootloader unlock
- **🧰 Device tools**: reboot to any mode, screenshot and screen recording, Logcat, wireless ADB, partition backup and restore with SHA-256
- **📦 App manager**: icons, names, versions; batch install APK / XAPK with OBB; backup, disable, remove
- **🛡️ Safety**: restore point for the original boot, "🛟 Bootloop? Rescue" button, vbmeta option, battery and model checks, auto-update with self-test and rollback
- **Built-in command line**: type adb / fastboot / system commands directly
- **Error log**: internal errors are recorded in `logs/flasher_error.log` next to the program (📂 Open error log); the diagnostic report includes it

## Run

```
pip install customtkinter pillow qrcode
python evo_flasher.py
```

Or download `FlasherTool.exe` from Releases; no installation needed. On first run it offers to download ADB / Fastboot and USB drivers.

## Warning

Flashing is risky. Back up your data first and make sure the bootloader is unlocked and the images match your model.

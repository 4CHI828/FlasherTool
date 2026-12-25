# 刷機小幫手-奇奇828（FlasherTool）

**繁體中文** · [English](README.en.md)

通用 Android 刷機與 Root 圖形化工具（Python + customtkinter），A/B 與非 A/B 機型都能用。

最新版本：**電腦版 v1.3.42**　·　**手機版 v0.8.1**

**[⬇️ 下載最新版 FlasherTool.exe（v1.3.42）](https://github.com/4CHI828/FlasherTool/releases/latest)**　·　**[📖 使用說明網頁（圖解流程、功能詳解、常見問題）](https://4chi828.github.io/FlasherTool/)**

![刷機小幫手新手首頁](docs/screenshot-easy.png)

新手首頁最上面先選要做什麼：

- **🔓 我要 Root（系統不變）**：① 連接手機 → ② 取出 boot 並推到手機 → ③ 刷入修補檔。只修補 boot，手機系統和資料都不變。
- **📦 我要刷 ROM（換系統）**：① 連接手機 → ② 選 ROM、重啟到 Recovery → ③ Sideload 刷入 ROM。整包換系統，原本的 Root 會消失。

還有：**🧰 刷入線刷包**（小米 .tgz、Pixel 原廠映像，自動比對機型與防回滾版本、絕不上鎖 Bootloader）、**📦 Fastboot 刷 payload.bin**、**📁 檔案管理**（排序、搜尋、拖出、進度）、**🖥️ 螢幕投影（scrcpy，可轉聲音）**、**🧹 小米／HyperOS 精簡**（不用 Root、可恢復）、**🧾 一鍵問題回報**、**🛡️ 備份基頻／IMEI**、**🔁 系統更新後重新 Root**。

Root 模式中，Root 分割區會自動選 boot 或 init_boot；按 ② 後手機會自動打開 Magisk／KernelSU／APatch，修補好就自動拉回並問你要不要刷入。藍色＝安全、紅色＝會寫入手機、橘色＝救援；進階功能都在其他分頁。

## 🆕 v1.3.42／手機版 v0.8.0 新功能

- **🧾 錯誤日誌**：電腦版記在程式資料夾的 `logs/flasher_error.log`（「🧰 裝置工具 → 🔍 連線檢查 → 📂 開啟錯誤日誌」），匯出診斷報告會一起附上；手機版在「🧰 工具 → 🕘 刷機紀錄 → 🧾 查看錯誤日誌」，可查看、分享、清除
- **🩹 Root 少按好幾次**：推送鏡像後自動打開手機上的 Root App，修補檔一出現就拉回電腦並詢問是否刷入（最多等 10 分鐘，可取消）
- **🎯 自動選 boot／init_boot**：先看 ROM 裡有沒有 init_boot，沒選 ROM 時看手機出廠的 Android 版本（Android 13 以後出廠用 init_boot）；自己選過就不會再改
- **🔌 找不到手機會主動提醒**：沒偵測到手機時每 30 秒重查，缺驅動直接問要不要安裝；小米手機裝小米驅動（從 [drivers 下載頁](https://github.com/4CHI828/FlasherTool/releases/tag/drivers) 下載並核對 SHA-256）
- **⚡ 自動重開到 Fastboot**：切換槽位、從備份還原時，手機在系統或 Recovery 會問要不要幫你重開到 Fastboot 再接著做
- **🔁 一鍵刷機可續刷**：偵測到 Sideload 就自動開始，3 分鐘沒偵測到會問要不要再等；中途停掉的話，48 小時內用同樣的檔案再按，可從斷掉的那一步繼續
- **📊 取出 boot 顯示進度**：百分比和剩餘時間；內建方式不支援的 ROM 改用 payload-dumper，顯示已經過的時間
- **📲 手機版**：修補前自動留一份原廠 boot／init_boot，一直重開時「🛟 刷回原廠」一鍵救回（需要 OTG 線）；刷入確認顯示對方機型與 Bootloader 解鎖狀態；「連線」頁拿掉重複的 USB 按鈕

完整版本說明：[電腦版 v1.3.42](release-notes/v1.3.42.md)、[v1.3.41](release-notes/v1.3.41.md)、[手機版 v0.8.0](android/release-notes/v0.8.0.md)、[v0.7.7](android/release-notes/v0.7.7.md)

<details><summary>更多截圖：刷機 / 裝置工具 / App 管理</summary>

![刷機](docs/screenshot.png)
![裝置工具](docs/screenshot-tools.png)
![App 管理](docs/screenshot-apps.png)

</details>

## 📱 手機版（APK）

**[⬇️ 下載手機版 APK（v0.8.0）](https://github.com/4CHI828/FlasherTool/releases/download/android-v0.8.0/FlasherTool-Mobile-v0.8.0.apk)**　·　[所有手機版版本](https://github.com/4CHI828/FlasherTool/releases?q=android&expanded=true)

用一支手機操作另一支手機：**Wi-Fi** 連線可以查看裝置、截圖、管理 App；接上 **OTG 線**還能在 Bootloader／Recovery 模式刷鏡像、切槽位、Sideload ROM，手邊沒有電腦也能救機。

| 連線 | 刷機 | 工具 | App 管理 | 指令 |
|:---:|:---:|:---:|:---:|:---:|
| <img src="docs/mobile/02-connected.png" width="170"> | <img src="docs/mobile/06-flash.png" width="170"> | <img src="docs/mobile/03-tools.png" width="170"> | <img src="docs/mobile/04-apps.png" width="170"> | <img src="docs/mobile/05-command.png" width="170"> |

- **📶 連線**：最上方三步驟（連接 → 選檔 → 刷入）加一顆大按鈕（未連線是「🔌 ① 用 USB 線連接」，連上後變「⚡ ② 前往刷機」），無線 IP／配對／搜尋收進「進階連線」；🔌 OTG 線直接連接（對方在系統、Recovery、Bootloader 任何模式都可以，插線時會自動開啟）；Wi-Fi 輸入 IP 連線、Android 11+ 配對碼配對、自動搜尋區網內的手機；顯示型號、Android 版本、槽位、Bootloader 狀態、電量
- **⚡ 刷機（OTG）**：🚀 一鍵完整流程（前置鏡像 → Recovery → Sideload ROM → Root）；刷入任一分割區（含 system／vendor／super 等大檔，自動分段、動態分割區自動調整大小）、一次刷多個鏡像（依檔名對應）；Sideload ROM／Magisk／KSU zip、下載最新 Root App（Magisk／KernelSU／KernelSU Next／APatch）並用 ADB 安裝或傳到對方手機；♻️ 從備份還原（依檔名刷回原分割區，刷壞時可救回）；🛟 刷回原廠（Magisk 修補前自動留的原廠 boot／init_boot，一鍵讓對方重開到 Bootloader 刷回）；刷入確認時顯示對方機型與 Bootloader 解鎖狀態，已鎖定先警告；🔎 ROM 檢查（機型不符警告、損壞或下載不完整直接擋下）；切換 A／B 槽、重開到各模式、解鎖 Bootloader
- **🧰 工具**：重新啟動到系統／Bootloader／Recovery／Fastbootd／Sideload、擷取對方畫面（存相簿或分享）、備份對方分割區（需 Root，存到「下載/FlasherTool」）、開啟 5555 埠讓之後免配對重連
- **📦 App 管理**：顯示 App 名稱、版本、大小；分類（自動判斷＋手動設定，與電腦版共用）、依名稱／大小／安裝或更新日期排序、搜尋；📥 安裝 APK（可多選，支援 .apks／.xapk）、💾 備份 APK、長按多選批次停用／移除；點一下即可停用、啟用、移除（僅目前使用者，可用指令恢復）
- **⌨️ 指令**：在對方手機執行 shell 指令，內建常用指令；下方彩色執行日誌可複製
- **💡 錯誤中文說明**：常見錯誤（Bootloader 鎖定、沒有分割區、配對、USB 傳輸、APK 安裝失敗等）自動補上中文說明與解法
- **📊 進度與速度**：刷入、Sideload、備份、安裝 APK、下載時顯示百分比、即時速度、已用與剩餘時間
- **🩹 Root 不用電腦**：從 ROM 的 payload.bin 提取 boot／init_boot，推到對方用 Magisk 修補，自動拉回並刷入
- **🛡️ 刷機安全**：刷機時螢幕常亮、通知列顯示進度、檢查兩支手機電量、一鍵流程刷前自動備份、Sideload 中斷可重傳
- **📜 Logcat／🎬 錄影／🕘 刷機紀錄／📄 匯出日誌**
- **🧾 錯誤日誌**：App 內部錯誤和閃退原因會記下來，在「🕘 刷機紀錄」區按「🧾 查看錯誤日誌」可以查看、分享給開發者或清除
- **📷 QR Code 配對**：對方掃描這支顯示的 QR Code 即可配對連線
- **🔠 字體大小／🌓 主題**：右上角切換字體 小／中／大／特大，主題 跟隨系統／淺色／深色
- **🔄 自動升級**：開啟時自動檢查 GitHub 上的新版，按「下載並安裝」即可升級（驗證 SHA-256）；也可按右上角「🔄 更新」手動檢查

**使用方式**
- **OTG 線**：用 OTG 轉接頭或雙頭 Type-C 線把兩支手機接起來（這支當主控），在「連線」頁按「🔌 ① 用 USB 線連接」。對方在系統模式時要開「USB 偵錯」並按允許；Bootloader／Recovery 模式不用。
- **Wi-Fi**：兩支手機連同一個 Wi-Fi，對方開啟「開發人員選項 → 無線偵錯」，第一次用「🔐 配對」輸入對方畫面上的 IP:埠號與 6 位數配對碼，之後直接輸入 IP 即可。

> 需要 Android 10 以上；Wi-Fi 配對碼需要對方 Android 11 以上。從 ROM 的 payload.bin 提取 boot、修補 boot（Magisk patch）請用電腦版。電腦版的「📶 無線 ADB → 📱 安裝手機版 App」可以直接把手機版裝到手機上。

## 功能

- **一鍵完整刷機**：刷前置鏡像 → 重啟 Recovery → Sideload ROM → 刷 Magisk / KSU → 開機，需要手動操作時才跳提示；偵測到 Sideload 就自動開始，中途停掉可在 48 小時內從斷掉的那一步續刷
- **裝置資訊面板**：自動偵測連線狀態（系統 / Recovery / Sideload / Fastboot），顯示型號、代號、Android 版本、目前槽位、Bootloader 鎖定狀態
- **USB 驅動偵測與安裝（Windows）**：沒偵測到手機時每 30 秒重查並判斷是否缺驅動，缺的話直接問要不要安裝；小米 / Redmi / POCO 自動從 drivers Release 下載小米驅動（核對 SHA-256），其他品牌一鍵下載 Google USB 驅動，不在 Google 支援名單的品牌會帶你到原廠驅動頁面
- **機型防呆**：從 ROM 讀取適用機型，跟手機代號不符時警告
- **Bootloader 解鎖**：一般機型一鍵 `fastboot flashing unlock`；小米 / Redmi / POCO 提供解鎖助手，帶你走完官方 Mi Unlock 流程
- **分割區備份 / 還原**：刷機前備份 boot、init_boot、vendor_boot、dtbo、vbmeta、recovery（需 Root 或 Recovery），附 SHA-256；可一鍵刷回
- **槽位管理**：切換 A / B 槽，重新啟動到系統 / Bootloader / Recovery / Fastbootd；手機不在 Fastboot 時會問要不要幫你重開過去
- **App 管理**：表格顯示 App 名稱、套件名稱、版本、APK 大小、安裝日期、類型，可排序與搜尋；批次安裝 APK（清單可多選檔案、整個資料夾或拖進視窗，顯示每個 APK 與整體的用時和速度）、備份 APK、App 自訂分類（右鍵或「🏷 分類」，依分類篩選，並備份到手機）、把選取 App 的桌面圖示合併成資料夾、移除（App 名稱由 `helper/flasher_helper.jar` 在手機上讀取，不需要 Root）
- **截圖 / 錄影 / Logcat**：手機截圖、螢幕錄影，Logcat 檢視器可依等級與關鍵字篩選
- **鏡像拖放區**：把 img / zip / apk 或整個資料夾拖進視窗，依檔名與檔案內容自動歸類（boot / init_boot / vendor_boot / dtbo / recovery / ROM / Magisk），清單即時顯示已放入與缺少的檔案；含鏡像的壓縮檔可一鍵解出
- **記住設定**：檔案路徑、Root 分割區、備份勾選、視窗大小下次自動帶入
- **字體大小 小 / 中 / 大**、**淺色 / 深色主題**、**繁體中文 / English 介面**
- **日誌區**：加大 / 縮小 / 最大化，或拖曳上方分割線調整大小；可匯出日誌
- **錯誤日誌**：程式內部的錯誤會記在程式資料夾的 `logs/flasher_error.log`，可從「🔍 連線檢查 → 📂 開啟錯誤日誌」打開；回報問題時用「🧾 匯出診斷報告」會一起附上
- **ADB / Fastboot 自動部署**：一鍵下載 Google 官方最新 Platform-Tools（支援 Windows / macOS / Linux）
- **前置鏡像刷入**：boot / init_boot / vendor_boot / dtbo / recovery，選了哪些就刷哪些，刷入前會確認
- **ADB Sideload**：刷入 ROM 主系統與 Magisk / KernelSU；內建「Sideload 說明」，並依手機目前模式提示下一步
- **進度資訊**：進度條下方顯示已用時間、剩餘時間與傳輸速度（fastboot 刷入另顯示傳送 / 寫入速度）
- **payload.bin 提取**：從 ROM 包直接抽出 boot 或 init_boot，顯示百分比與剩餘時間（內建方式不支援時自動下載 payload-dumper-go）
- **Root 修補流程**：自動選 boot / init_boot → 推送鏡像到手機 → 自動打開 Magisk / KernelSU / APatch App 修補 → 自動拉回並詢問是否刷入
- **自動更新**：開啟時檢查 GitHub 新版，驗證 SHA-256 後自動替換 EXE 並重新啟動
- **內建命令列**：可直接輸入 `adb`、`fastboot` 或系統指令，支援歷史紀錄、互動式 `adb shell`、常用指令選單

## 執行

```bash
pip install customtkinter tkinterdnd2 pillow qrcode
python evo_flasher.py
```

`tkinterdnd2`（拖放檔案）、`pillow`（macOS／Linux 的視窗圖示）、`qrcode`（無線配對 QR Code）是選用的，沒裝也能執行，只是少了該功能。

## 打包成 EXE（Windows）

**自動打包**：推送 `v*` 版本標籤後，GitHub Actions 會在 Windows 上自動打包並建立 Release（版本說明放在 `release-notes/<標籤>.md`）。

**手動打包**：

把 `build_exe.bat` 和 `evo_flasher.py` 放在同一個資料夾，雙擊執行，完成後會產生 `FlasherTool.exe`。

- 資料夾裡有 `icon.ico`：自動套用為 EXE 圖示
- 資料夾裡有 `bin\adb.exe`：一併打包進 EXE

## 命令列內建指令

| 指令 | 說明 |
|---|---|
| `help` | 顯示說明 |
| `clear` / `cls` | 清空日誌（Ctrl+L） |
| `cd <資料夾>` | 切換工作目錄 |
| `tools` | 顯示 adb / fastboot 路徑 |
| `info` | 顯示目前連線裝置的資訊 |
| `history` | 最近 50 筆指令 |
| `flash <分割區> <鏡像>` | 等同 `fastboot flash` |
| `sideload <zip>` | 等同 `adb sideload`（帶進度條） |
| `savelog` | 匯出日誌成 txt |
| `stop` | 中斷執行中的程序（Ctrl+C） |
| `version` / `update` | 顯示目前版本 / 檢查更新 |

↑ / ↓ 翻歷史指令，Esc 清空輸入框。

## 注意

刷機有風險，請先備份資料，並確認 Bootloader 已解鎖、鏡像檔符合你的機型。

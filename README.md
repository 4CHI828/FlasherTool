# 刷機小幫手-奇奇828（FlasherTool）

通用 Android 刷機與 Root 圖形化工具（Python + customtkinter），適用 A/B 分區機型。

**[⬇️ 下載最新版 FlasherTool.exe](https://github.com/4CHI828/FlasherTool/releases/latest)**

![刷機小幫手介面截圖](docs/screenshot.png)

<details><summary>更多截圖：裝置工具 / App 管理</summary>

![裝置工具](docs/screenshot-tools.png)
![App 管理](docs/screenshot-apps.png)

</details>

## 📱 手機版（APK）

**[⬇️ 下載手機版 APK（v0.1.0）](https://github.com/4CHI828/FlasherTool/releases/download/android-v0.1.0/FlasherTool-Mobile-v0.1.0.apk)**　·　[所有手機版版本](https://github.com/4CHI828/FlasherTool/releases?q=android&expanded=true)

用一支手機透過 **Wi-Fi** 操作另一支手機，手邊沒有電腦也能查看裝置狀態、重開到各模式、截圖與管理 App。

| 連線 | 工具 | App 管理 | 指令 |
|:---:|:---:|:---:|:---:|
| <img src="docs/mobile/02-connected.png" width="200"> | <img src="docs/mobile/03-tools.png" width="200"> | <img src="docs/mobile/04-apps.png" width="200"> | <img src="docs/mobile/05-command.png" width="200"> |

- **📶 連線**：輸入 IP 連線（記住最近 8 個）、Android 11+ 配對碼配對（配對後自動找連線埠號）、自動搜尋區網內開著無線偵錯或 5555 埠的手機；顯示型號、Android 版本、槽位、Bootloader 狀態、電量
- **🧰 工具**：重新啟動到系統／Bootloader／Recovery／Fastbootd／Sideload（會先確認）、擷取對方畫面（存到相簿 `圖片/FlasherTool` 或分享）、開啟 5555 埠讓之後免配對重連
- **📦 App 管理**：第三方／全部／已停用清單與搜尋，點一下即可停用、啟用、移除（僅目前使用者，可用指令恢復）
- **⌨️ 指令**：在對方手機執行 shell 指令，內建常用指令；下方彩色執行日誌可複製

**使用方式**
1. 兩支手機連同一個 Wi-Fi。
2. 對方手機開啟「設定 → 開發人員選項 → 無線偵錯」。
3. 第一次連線：在對方手機選「使用配對碼配對裝置」，把畫面上的 IP:埠號與 6 位數配對碼輸入到「🔐 配對」，配對成功會自動連線。之後直接輸入 IP 或點歷史紀錄即可。

> 需要 Android 10 以上；對方手機需要 Android 11 以上才能用配對碼（Android 10 以下請先用電腦執行 `adb tcpip 5555`）。
> Bootloader／Recovery 模式沒有 Wi-Fi，刷機請用電腦版；OTG 線直接連接刷機規劃在之後的版本。

## 功能

- **一鍵完整刷機**：刷前置鏡像 → 重啟 Recovery → Sideload ROM → 刷 Magisk / KSU → 開機，需要手動操作時才跳提示
- **裝置資訊面板**：自動偵測連線狀態（系統 / Recovery / Sideload / Fastboot），顯示型號、代號、Android 版本、目前槽位、Bootloader 鎖定狀態
- **USB 驅動偵測與安裝（Windows）**：偵測不到手機時自動判斷是否缺驅動，一鍵下載 Google USB 驅動並安裝；不在 Google 支援名單的品牌會帶你到原廠驅動頁面
- **機型防呆**：從 ROM 讀取適用機型，跟手機代號不符時警告
- **Bootloader 解鎖**：一般機型一鍵 `fastboot flashing unlock`；小米 / Redmi / POCO 提供解鎖助手，帶你走完官方 Mi Unlock 流程
- **分割區備份 / 還原**：刷機前備份 boot、init_boot、vendor_boot、dtbo、vbmeta、recovery（需 Root 或 Recovery），附 SHA-256；可一鍵刷回
- **槽位管理**：切換 A / B 槽，重新啟動到系統 / Bootloader / Recovery / Fastbootd
- **App 管理**：表格顯示 App 名稱、套件名稱、版本、APK 大小、安裝日期、類型，可排序與搜尋；批次安裝 APK（清單可多選檔案、整個資料夾或拖進視窗，顯示每個 APK 與整體的用時和速度）、備份 APK、App 自訂分類（右鍵或「🏷 分類」，依分類篩選，並備份到手機）、把選取 App 的桌面圖示合併成資料夾、移除（App 名稱由 `helper/flasher_helper.jar` 在手機上讀取，不需要 Root）
- **截圖 / 錄影 / Logcat**：手機截圖、螢幕錄影，Logcat 檢視器可依等級與關鍵字篩選
- **鏡像拖放區**：把 img / zip / apk 或整個資料夾拖進視窗，依檔名與檔案內容自動歸類（boot / init_boot / vendor_boot / dtbo / recovery / ROM / Magisk），清單即時顯示已放入與缺少的檔案；含鏡像的壓縮檔可一鍵解出
- **記住設定**：檔案路徑、Root 分割區、備份勾選、視窗大小下次自動帶入
- **字體大小 小 / 中 / 大**、**淺色 / 深色主題**、**繁體中文 / English 介面**
- **日誌區**：加大 / 縮小 / 最大化，或拖曳上方分割線調整大小；可匯出日誌
- **ADB / Fastboot 自動部署**：一鍵下載 Google 官方最新 Platform-Tools（支援 Windows / macOS / Linux）
- **前置鏡像刷入**：boot / init_boot / vendor_boot / dtbo / recovery，選了哪些就刷哪些，刷入前會確認
- **ADB Sideload**：刷入 ROM 主系統與 Magisk / KernelSU；內建「Sideload 說明」，並依手機目前模式提示下一步
- **進度資訊**：進度條下方顯示已用時間、剩餘時間與傳輸速度（fastboot 刷入另顯示傳送 / 寫入速度）
- **payload.bin 提取**：從 ROM 包直接抽出 boot 或 init_boot（自動下載 payload-dumper-go）
- **Root 修補流程**：推送鏡像到手機 → 用 Magisk / KernelSU / APatch App 修補 → 自動拉回並刷入
- **自動更新**：開啟時檢查 GitHub 新版，驗證 SHA-256 後自動替換 EXE 並重新啟動
- **內建命令列**：可直接輸入 `adb`、`fastboot` 或系統指令，支援歷史紀錄、互動式 `adb shell`、常用指令選單

## 執行

```bash
pip install customtkinter tkinterdnd2
python evo_flasher.py
```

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

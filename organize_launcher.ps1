<#
  organize_launcher.ps1  —  依 launcher_categories.json 把手機桌面的 App 自動分類成資料夾

  需求：手機已 root（Magisk 已授權 Shell）、USB 偵錯已連線。
  使用的 adb.exe / sqlite3.exe 都在本腳本同一個資料夾。

  用法：
    預覽（不改手機）：  powershell -ExecutionPolicy Bypass -File .\organize_launcher.ps1 -DryRun
    套用：              powershell -ExecutionPolicy Bypass -File .\organize_launcher.ps1
    還原備份：          powershell -ExecutionPolicy Bypass -File .\organize_launcher.ps1 -Restore .\launcher_backups\xxx.db
    指定規則檔：        ... -Rules .\my_rules.json

  行為：
    - 只保留下方固定列（hotseat），桌面其餘項目全部依規則重排（App 本身不會被刪除，抽屜裡都還在）。
    - 只有 1 個 App 的分類不建資料夾，直接放圖示（Pixel 啟動器不允許單一 App 的資料夾）。
    - 沒對到任何規則的 App 會放進 otherFolder（預設「其他」）。
    - 每次套用前都會把原本的桌面資料庫備份到 launcher_backups\。
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [string]$Restore,
    [string]$Rules
)

$ErrorActionPreference = 'Continue'   # adb 會把進度寫到 stderr，不能用 Stop
$Here    = $PSScriptRoot
$Adb     = Join-Path $Here 'adb.exe'
$Sqlite  = Join-Path $Here 'sqlite3.exe'
if (-not $Rules) { $Rules = Join-Path $Here 'launcher_categories.json' }
$BackupDir = Join-Path $Here 'launcher_backups'
$Work      = Join-Path $env:TEMP ('organize_launcher_' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$RemoteTmp = '/sdcard/Download/_organize_launcher.db'
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Stop-WithError($msg) { Write-Host "錯誤：$msg" -ForegroundColor Red; exit 1 }

function Invoke-AdbShell([string]$cmd) { & $Adb shell $cmd }
function Invoke-Su([string]$cmd) { & $Adb shell "su -c '$cmd'" }

function Invoke-Sql([string]$db, [string]$sql) {
    $f = Join-Path $Work ('q_' + [guid]::NewGuid().ToString('N').Substring(0, 6) + '.sql')
    [IO.File]::WriteAllText($f, $sql, $Utf8NoBom)
    $out = & $Sqlite -bail $db ".read '$($f.Replace('\','/'))'"
    if ($LASTEXITCODE -ne 0) { Stop-WithError "SQLite 執行失敗：$out" }
    return $out
}

function Get-Component([string]$intent) {
    if ($intent -match 'component=([^;]+)') { return $Matches[1] }
    return $null
}

function Push-LauncherDb([string]$localDb, [string]$launcherPkg, [string]$remoteDb, [string]$owner) {
    & $Adb push $localDb $RemoteTmp 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop-WithError '推送資料庫到手機失敗' }
    Invoke-Su "am force-stop $launcherPkg; cat $RemoteTmp > $remoteDb; rm -f $remoteDb-journal $remoteDb-wal $remoteDb-shm; chown $owner $remoteDb; chmod 660 $remoteDb; restorecon $remoteDb 2>/dev/null; rm -f $RemoteTmp" | Out-Null
    Invoke-AdbShell 'input keyevent KEYCODE_HOME' | Out-Null
}

# ---------- 1. 檢查連線與 root ----------
foreach ($exe in @($Adb, $Sqlite)) { if (-not (Test-Path $exe)) { Stop-WithError "找不到 $exe" } }
New-Item -ItemType Directory -Force $Work | Out-Null
New-Item -ItemType Directory -Force $BackupDir | Out-Null

Write-Step '檢查手機連線'
$state = (& $Adb get-state 2>$null)
if ($state -ne 'device') { Stop-WithError '沒有偵測到手機，請確認 USB 偵錯已開啟並授權這台電腦' }

Write-Step '檢查 root 權限'
$id = (Invoke-Su 'id') -join ''
if ($id -notmatch 'uid=0') { Stop-WithError '拿不到 root。請到 Magisk →「超級使用者」→ ＋ → 顯示系統應用程式 → 勾選 Shell' }

# ---------- 2. 找出啟動器與資料庫 ----------
$homeActivity = (Invoke-AdbShell 'cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.HOME' | Select-Object -Last 1).Trim()
$LauncherPkg = $homeActivity.Split('/')[0]
$dbName = (Invoke-Su "ls -t /data/data/$LauncherPkg/databases/ | grep -E '^launcher.*\.db$' | head -1" | Select-Object -First 1)
if (-not $dbName) { Stop-WithError "在 $LauncherPkg 找不到 launcher*.db（這個啟動器可能不是 Launcher3 系列）" }
$dbName = $dbName.Trim()
$RemoteDb = "/data/data/$LauncherPkg/databases/$dbName"
$Owner = ((Invoke-Su "stat -c %u:%g $RemoteDb") -join '').Trim()
$Cols = 4; $Rows = 5
if ($dbName -match 'launcher_(\d+)_by_(\d+)\.db') { $Cols = [int]$Matches[1]; $Rows = [int]$Matches[2] }
Write-Host "    啟動器：$LauncherPkg"
Write-Host "    資料庫：$dbName（$Cols x $Rows）"

# ---------- 還原模式 ----------
if ($Restore) {
    if (-not (Test-Path $Restore)) { Stop-WithError "找不到備份檔 $Restore" }
    Write-Step "還原 $Restore"
    Push-LauncherDb (Resolve-Path $Restore).Path $LauncherPkg $RemoteDb $Owner
    Write-Host '完成，桌面已還原。' -ForegroundColor Green
    exit 0
}

# ---------- 3. 備份並取得資料庫 ----------
Write-Step '讀取目前的桌面'
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$Backup = Join-Path $BackupDir "${dbName}_$stamp.bak"
$WorkDb = Join-Path $Work 'work.db'
if ($DryRun) { Invoke-Su "cp $RemoteDb $RemoteTmp" | Out-Null }
else { Invoke-Su "am force-stop $LauncherPkg; cp $RemoteDb $RemoteTmp" | Out-Null }
& $Adb pull $RemoteTmp $WorkDb 2>$null | Out-Null
Invoke-AdbShell "rm -f $RemoteTmp" | Out-Null
if (-not (Test-Path $WorkDb)) { Stop-WithError '無法取得桌面資料庫' }
if (-not $DryRun) { Copy-Item $WorkDb $Backup; Write-Host "    備份：$Backup" }

# ---------- 4. 讀取規則、App 清單、名稱 ----------
$cfg = Get-Content $Rules -Raw -Encoding UTF8 | ConvertFrom-Json
$startRow = 1; if ($null -ne $cfg.startRow) { $startRow = [int]$cfg.startRow }
$otherName = '其他'; if ($cfg.otherFolder) { $otherName = [string]$cfg.otherFolder }
$standalonePkgs = @(); if ($cfg.standalone) { $standalonePkgs = @($cfg.standalone) }

$names = @{}
$cache = Join-Path $Here 'app_names_cache.json'
if (Test-Path $cache) {
    $j = Get-Content $cache -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($p in $j.PSObject.Properties) { $names[$p.Name] = [string]$p.Value }
}
if ($cfg.labels) { foreach ($p in $cfg.labels.PSObject.Properties) { $names[$p.Name] = [string]$p.Value } }

$hotseatPkgs = @()
$hot = & $Sqlite $WorkDb 'SELECT intent FROM favorites WHERE container=-101 AND intent IS NOT NULL;'
foreach ($i in $hot) { $c = Get-Component $i; if ($c) { $hotseatPkgs += $c.Split('/')[0] } }

$apps = [ordered]@{}
$lines = Invoke-AdbShell 'cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER'
foreach ($l in $lines) {
    $l = $l.Trim()
    if ($l -notmatch '^[\w\.]+/[\w\.\$]+$') { continue }
    $pkg = $l.Split('/')[0]
    if ($pkg -eq $LauncherPkg -or $hotseatPkgs -contains $pkg -or $apps.Contains($pkg)) { continue }
    $label = $names[$pkg]; if (-not $label) { $label = $pkg.Split('.')[-1] }
    $apps[$pkg] = [pscustomobject]@{ Pkg = $pkg; Component = $l; Label = $label }
}
Write-Host "    找到 $($apps.Count) 個 App（已排除下方固定列）"

# ---------- 5. 分類 ----------
$groups = [ordered]@{}
foreach ($f in $cfg.folders) { $groups[[string]$f.name] = New-Object System.Collections.ArrayList }
$groups[$otherName] = New-Object System.Collections.ArrayList
$standalone = New-Object System.Collections.ArrayList

foreach ($a in $apps.Values) {
    if ($standalonePkgs -contains $a.Pkg) { [void]$standalone.Add($a); continue }
    $hit = $null
    foreach ($f in $cfg.folders) { if (@($f.packages) -contains $a.Pkg) { $hit = [string]$f.name; break } }
    if (-not $hit) {
        foreach ($f in $cfg.folders) {
            foreach ($k in @($f.keywords)) {
                if ($k -and ($a.Pkg -match $k -or $a.Label -match $k)) { $hit = [string]$f.name; break }
            }
            if ($hit) { break }
        }
    }
    if (-not $hit) { $hit = $otherName }
    [void]$groups[$hit].Add($a)
}

# ---------- 6. 排版 ----------
$items = New-Object System.Collections.ArrayList   # 每個桌面格子：資料夾或單一 App
foreach ($g in $groups.Keys) {
    $list = @($groups[$g] | Sort-Object Label)
    if ($list.Count -ge 2) { [void]$items.Add([pscustomobject]@{ Type = 'folder'; Name = $g; Apps = $list }) }
    elseif ($list.Count -eq 1) { [void]$items.Add([pscustomobject]@{ Type = 'app'; Name = $g; Apps = $list }) }
}
foreach ($a in $standalone) { [void]$items.Add([pscustomobject]@{ Type = 'app'; Name = ''; Apps = @($a) }) }

$perScreen = $Cols * ($Rows - $startRow)
if ($perScreen -le 0) { Stop-WithError 'startRow 設定過大' }

Write-Host ''
Write-Host '預定的桌面配置：' -ForegroundColor Yellow
$slot = 0
foreach ($it in $items) {
    $screen = [math]::Floor($slot / $perScreen); $pos = $slot % $perScreen
    $it | Add-Member Screen ([int]$screen); $it | Add-Member CellX ([int]($pos % $Cols)); $it | Add-Member CellY ([int]($startRow + [math]::Floor($pos / $Cols)))
    $where = "第$($it.Screen + 1)頁 ($($it.CellX),$($it.CellY))"
    if ($it.Type -eq 'folder') { Write-Host ("  {0}  [{1}] {2} 個：{3}" -f $where, $it.Name, $it.Apps.Count, (($it.Apps | ForEach-Object Label) -join '、')) }
    else { $tag = ''; if ($it.Name) { $tag = "（$($it.Name) 只有 1 個，不建資料夾）" }; Write-Host ("  {0}  {1}{2}" -f $where, $it.Apps[0].Label, $tag) }
    $slot++
}
Write-Host ''

if ($DryRun) { Write-Host '這是預覽（-DryRun），手機沒有被修改。' -ForegroundColor Green; exit 0 }

# ---------- 7. 寫入資料庫 ----------
Write-Step '寫入新的桌面配置'
function ConvertTo-SqlText([string]$s) { "'" + $s.Replace("'", "''") + "'" }
$now = [DateTimeOffset]::Now.ToUnixTimeMilliseconds()
$cols = '_id,title,intent,container,screen,cellX,cellY,spanX,spanY,itemType,modified,rank'
$sb = New-Object System.Text.StringBuilder
[void]$sb.AppendLine('BEGIN;')
[void]$sb.AppendLine('DELETE FROM favorites WHERE container <> -101;')
$id = 1000
foreach ($it in $items) {
    if ($it.Type -eq 'folder') {
        $fid = $id; $id++
        [void]$sb.AppendLine("INSERT INTO favorites($cols) VALUES ($fid,$(ConvertTo-SqlText $it.Name),NULL,-100,$($it.Screen),$($it.CellX),$($it.CellY),1,1,2,$now,0);")
        $r = 0
        foreach ($a in $it.Apps) {
            $intent = "#Intent;action=android.intent.action.MAIN;category=android.intent.category.LAUNCHER;launchFlags=0x10200000;component=$($a.Component);end"
            [void]$sb.AppendLine("INSERT INTO favorites($cols) VALUES ($id,$(ConvertTo-SqlText $a.Label),$(ConvertTo-SqlText $intent),$fid,0,$($r % 4),$([math]::Floor($r / 4)),1,1,0,$now,$r);")
            $id++; $r++
        }
    } else {
        $a = $it.Apps[0]
        $intent = "#Intent;action=android.intent.action.MAIN;category=android.intent.category.LAUNCHER;launchFlags=0x10200000;component=$($a.Component);end"
        [void]$sb.AppendLine("INSERT INTO favorites($cols) VALUES ($id,$(ConvertTo-SqlText $a.Label),$(ConvertTo-SqlText $intent),-100,$($it.Screen),$($it.CellX),$($it.CellY),1,1,0,$now,0);")
        $id++
    }
}
[void]$sb.AppendLine('COMMIT;')
Invoke-Sql $WorkDb $sb.ToString() | Out-Null
$check = (& $Sqlite $WorkDb 'PRAGMA integrity_check;') -join ''
if ($check -ne 'ok') { Stop-WithError "資料庫檢查失敗：$check（手機未修改）" }

# ---------- 8. 推回手機 ----------
Write-Step '推回手機並重啟啟動器'
Push-LauncherDb $WorkDb $LauncherPkg $RemoteDb $Owner
Remove-Item $Work -Recurse -Force -ErrorAction SilentlyContinue
Write-Host ''
Write-Host '完成！如果想還原，執行：' -ForegroundColor Green
Write-Host "  powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Restore `"$Backup`""

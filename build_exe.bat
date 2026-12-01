@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "APP_NAME=FlasherTool"
set "SCRIPT=evo_flasher.py"

echo ============================================
echo   刷機小幫手 - 打包成 EXE
echo ============================================

where python >nul 2>nul
if errorlevel 1 (
    echo [錯誤] 找不到 Python，請先安裝 Python 3.10 以上並勾選 Add to PATH
    pause
    exit /b 1
)

if not exist "%SCRIPT%" (
    echo [錯誤] 找不到 %SCRIPT%，請把本檔案放在同一個資料夾
    pause
    exit /b 1
)

echo.
echo [1/3] 安裝 / 更新打包所需套件...
python -m pip install --upgrade pyinstaller customtkinter tkinterdnd2
if errorlevel 1 (
    echo [錯誤] 套件安裝失敗
    pause
    exit /b 1
)

set "EXTRA="
if exist "icon.ico" set "EXTRA=%EXTRA% --icon icon.ico --add-data icon.ico;."
if exist "helper\flasher_helper.jar" set "EXTRA=%EXTRA% --add-data helper\flasher_helper.jar;."
if exist "bin\adb.exe" (
    echo [資訊] 偵測到 bin\adb.exe，將一併打包 ADB 工具
    set "EXTRA=%EXTRA% --add-data bin;bin"
)

echo.
echo [2/3] 開始打包 (約 1~3 分鐘)...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name "%APP_NAME%" ^
    --collect-data customtkinter ^
    --collect-all tkinterdnd2 ^
    %EXTRA% ^
    "%SCRIPT%"
if errorlevel 1 (
    echo [錯誤] 打包失敗，請查看上方訊息
    pause
    exit /b 1
)

echo.
echo [3/3] 整理檔案...
copy /y "dist\%APP_NAME%.exe" "%APP_NAME%.exe" >nul
rmdir /s /q build 2>nul
del /q "%APP_NAME%.spec" 2>nul

echo.
echo ============================================
echo   完成！輸出檔案: %CD%\%APP_NAME%.exe
echo ============================================
pause

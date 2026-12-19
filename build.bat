@echo off
chcp 65001 >nul
cd /d %~dp0
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name GPT-QQ中继 --icon app.ico ^
  --add-data "src/web;web" --collect-all playwright --collect-all webview --collect-all pythonnet ^
  --collect-all clr_loader --hidden-import desktop --paths src src/app.py
echo.
echo 打包完成：dist\GPT-QQ中继.exe
pause

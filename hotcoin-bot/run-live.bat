@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 如果你的代理端口不是 7890，改成你自己的（Clash 默认 7890，v2rayN 默认 10809）
set HTTPS_PROXY=http://127.0.0.1:7890
set HTTP_PROXY=http://127.0.0.1:7890
start "" http://127.0.0.1:8766
python hcbot.py --live
pause

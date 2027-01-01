@echo off
chcp 65001 >nul
cd /d "%~dp0pc-app"
python main.py
if errorlevel 1 (
    echo.
    echo [오류] 실행 중 문제가 발생했습니다. 필요한 패키지를 설치하려면 다음 명령을 실행하세요:
    echo   pip install -r pc-app\requirements.txt
    pause
)

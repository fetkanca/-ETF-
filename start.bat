@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================
echo   ETF 动向雷达 - 更新数据并预览
echo ============================================
echo.

python --version >nul 2>&1
if errorlevel 1 (
  echo [错误] 没有找到 python，请先安装 Python 3.8+ 并加入 PATH。
  pause
  exit /b 1
)

echo [1/2] 抓取最新数据 ...
python fetch.py
if errorlevel 1 (
  echo.
  echo [提示] 抓取失败，仍会用已有 data/data.json 打开预览。
)

echo.
echo [2/2] 启动本地预览 ...
python serve.py
pause

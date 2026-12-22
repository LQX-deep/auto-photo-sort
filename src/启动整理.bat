@echo off
setlocal
set "APP=%~dp0"
set "PY=C:\Users\lenovo\PycharmProjects\WelcomeScreen\.venv\Scripts\pythonw.exe"
if not exist "%PY%" set "PY=%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe"
if not exist "%PY%" set "PY=pythonw"
"%PY%" -c "import aip, PIL" 2>nul || (echo [setup] installing deps... & "%PY:pythonw=python%" -m pip install -q baidu-aip pillow)
start "" "%PY%" "%APP%AI.py"

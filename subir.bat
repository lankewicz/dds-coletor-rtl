@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "PYTHON=python"
if exist "venv\Scripts\python.exe" set "PYTHON=venv\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"
"%PYTHON%" "app\ferramentas\publicacao\publicar_git.py" %*
set "RESULTADO=%ERRORLEVEL%"
popd
if "%~1"=="" pause
exit /b %RESULTADO%

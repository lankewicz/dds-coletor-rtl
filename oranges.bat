@echo off
setlocal EnableExtensions
title DDS - Acesso SSH Orange Pis

set "HOST_PTO=orangepi@ddspto1"
set "HOST_02=orangepi@dds-02"
set "TUI_CMD=cd ~/dds-coletor-rtl && .venv-3.14/bin/python -B tui.py --view"

if /i "%~1"=="1" goto ssh_pto
if /i "%~1"=="pto" goto ssh_pto
if /i "%~1"=="dds-pto" goto ssh_pto
if /i "%~1"=="2" goto ssh_02
if /i "%~1"=="02" goto ssh_02
if /i "%~1"=="dds-02" goto ssh_02
if /i "%~1"=="3" goto tui_pto
if /i "%~1"=="tui1" goto tui_pto
if /i "%~1"=="4" goto tui_02
if /i "%~1"=="tui2" goto tui_02

:menu
cls
echo ==================================================
echo        DDS - ACESSO SSH AOS ORANGE PIS
echo ==================================================
echo.
echo   [1] SSH - dds-pto (Primario - Tailscale)
echo   [2] SSH - dds-02  (Standby  - Tailscale)
echo   [3] TUI - dds-pto (Abrir visualizador direto)
echo   [4] TUI - dds-02  (Abrir visualizador direto)
echo   [0] Sair
echo.
set "OPCAO="
set /p "OPCAO=Escolha uma opcao: "

if "%OPCAO%"=="1" goto ssh_pto
if "%OPCAO%"=="2" goto ssh_02
if "%OPCAO%"=="3" goto tui_pto
if "%OPCAO%"=="4" goto tui_02
if "%OPCAO%"=="0" goto fim
goto menu

:ssh_pto
title SSH - dds-pto (Primario)
echo Conectando em %HOST_PTO%...
ssh %HOST_PTO%
if "%~1"=="" (
  echo.
  pause
  goto menu
)
goto fim

:ssh_02
title SSH - dds-02 (Standby)
echo Conectando em %HOST_02%...
ssh %HOST_02%
if "%~1"=="" (
  echo.
  pause
  goto menu
)
goto fim

:tui_pto
title TUI - dds-pto (Primario)
echo Abrindo TUI em %HOST_PTO%...
ssh -t %HOST_PTO% "%TUI_CMD%"
if "%~1"=="" (
  echo.
  pause
  goto menu
)
goto fim

:tui_02
title TUI - dds-02 (Standby)
echo Abrindo TUI em %HOST_02%...
ssh -t %HOST_02% "%TUI_CMD%"
if "%~1"=="" (
  echo.
  pause
  goto menu
)
goto fim

:fim
endlocal
exit /b 0

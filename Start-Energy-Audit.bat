@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Energy Audit Assistant
set "PORT=8080"
set "URL=http://127.0.0.1:%PORT%"
set "VPY=.venv\Scripts\python.exe"

echo.
echo  Energy Audit Assistant - starting up...
echo.

rem ---- 1. find Python ------------------------------------------------
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY where python >nul 2>&1 && set "PY=python"
if not defined PY goto :nopython

rem ---- 2. first-run setup (only done once) ---------------------------
if exist "%VPY%" goto :havevenv
echo  First run: creating a private Python environment...
%PY% -m venv .venv
if errorlevel 1 goto :fail
:havevenv

if exist ".venv\deps.ok" goto :havedeps
echo  First run: installing required packages (needs internet, about a minute)...
"%VPY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto :fail
echo ok> ".venv\deps.ok"
:havedeps

if exist "instance\audit.db" goto :havedata
echo  First run: creating sample data and demo accounts...
"%VPY%" -m energyaudit demo --users > "%TEMP%\ea_demo.txt" 2>&1
if errorlevel 1 type "%TEMP%\ea_demo.txt" & goto :fail
findstr /c:"demo user" "%TEMP%\ea_demo.txt" > "instance\demo_logins.txt"
:havedata

rem ---- 3. start the server (unless it is already running) ------------
netstat -ano | findstr /r /c:":%PORT% .*LISTENING" >nul 2>&1
if not errorlevel 1 goto :openbrowser
start "" /b "%VPY%" -m energyaudit serve --host 127.0.0.1 --port %PORT% > "instance\server.log" 2>&1

set /a tries=0
:wait
set /a tries+=1
if %tries% gtr 30 goto :fail
curl.exe -s -o nul "%URL%/login" >nul 2>&1
if not errorlevel 1 goto :openbrowser
ping -n 2 127.0.0.1 >nul
goto :wait

rem ---- 4. open the default browser -----------------------------------
:openbrowser
start "" "%URL%"

rem ---- 5. keep showing the login details until this window is closed -
:show
cls
echo.
echo  ======================================================================
echo   ENERGY AUDIT ASSISTANT is running
echo  ======================================================================
echo.
echo   Your browser has opened at:  %URL%
echo   (if it did not, copy that address into your browser)
echo.
echo   LOGIN DETAILS  (sample accounts - username and password)
echo   ----------------------------------------------------------------------
if exist "instance\demo_logins.txt" (type "instance\demo_logins.txt") else (echo    Not available - ask the administrator for your login.)
echo   ----------------------------------------------------------------------
echo.
echo   Keep THIS window open while you use the app.
echo   Close this window when you are finished - that also stops the app.
echo.
ping -n 11 127.0.0.1 >nul
goto :show

:nopython
echo.
echo  Python 3 was not found on this computer.
echo  Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"),
echo  or run in a terminal:  winget install Python.Python.3.12
echo  Then double-click this file again.
echo.
pause
exit /b 1

:fail
echo.
echo  Something went wrong. Check your internet connection and try again.
echo  Details may be in instance\server.log
echo.
pause
exit /b 1

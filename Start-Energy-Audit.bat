rem WHAT THIS FILE DOES: double-click it on Windows and the Energy Audit Assistant starts, your browser opens, and the sample login
rem details stay on screen until you close this window. Nothing is installed outside this folder.
rem TIP: lines starting with 'rem' are notes for people, ignored by Windows; ':name' lines are jump targets for 'goto'.
@echo off
rem Keep variables local and enable extended commands; then work from the folder this file is in (%~dp0).
setlocal EnableExtensions
cd /d "%~dp0"
title Energy Audit Assistant
rem Settings: the web port, the address to open, and the private Python inside .venv.
set "PORT=8080"
set "URL=http://127.0.0.1:%PORT%"
set "VPY=.venv\Scripts\python.exe"

echo.
echo  Energy Audit Assistant - starting up...
echo.

rem ---- 1. find Python ------------------------------------------------
set "PY="
rem Look for Python: first the Windows launcher 'py', then plain 'python'. If neither exists, jump to the help message at :nopython.
where py >nul 2>&1 && set "PY=py -3"
if not defined PY where python >nul 2>&1 && set "PY=python"
if not defined PY goto :nopython

rem ---- 2. first-run setup (only done once) ---------------------------
rem Create the private Python environment (.venv) once, so we never touch the computer's own Python packages.
if exist "%VPY%" goto :havevenv
echo  First run: creating a private Python environment...
%PY% -m venv .venv
if errorlevel 1 goto :fail
:havevenv

rem Install the required packages once (needs internet). The tiny deps.ok file is a 'done' marker so later starts are instant.
if exist ".venv\deps.ok" goto :havedeps
echo  First run: installing required packages (needs internet, about a minute)...
"%VPY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto :fail
echo ok> ".venv\deps.ok"
:havedeps

rem First run only: create sample meter data and demo accounts; keep just the login lines in demo_logins.txt to show later.
if exist "instance\audit.db" goto :havedata
echo  First run: creating sample data and demo accounts...
"%VPY%" -m energyaudit demo --users > "%TEMP%\ea_demo.txt" 2>&1
if errorlevel 1 type "%TEMP%\ea_demo.txt" & goto :fail
findstr /c:"demo user" "%TEMP%\ea_demo.txt" > "instance\demo_logins.txt"
:havedata

rem ---- 3. start the server (unless it is already running) ------------
rem If something already listens on our port, assume the app is running and skip to opening the browser.
netstat -ano | findstr /r /c:":%PORT% .*LISTENING" >nul 2>&1
if not errorlevel 1 goto :openbrowser
rem Start the server in the background, writing its messages to instance\server.log.
start "" /b "%VPY%" -m energyaudit serve --host 127.0.0.1 --port %PORT% > "instance\server.log" 2>&1

rem Wait up to about 30 seconds for the server to answer (curl asks for the login page once per second).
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
rem Open the default browser at the app's address.
start "" "%URL%"

rem ---- 5. keep showing the login details until this window is closed -
:show
rem Redraw the notice every 10 seconds, forever. 'ping -n 11' is the classic way to pause 10 seconds; goto :show loops until the window is closed, which also stops the app.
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

rem Help screens for the two failure cases: Python missing, or a setup step failed.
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

REM double-click launcher (Windows)
REM label-refresh 20261201124118 

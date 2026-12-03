@echo off
rem =====================================================================
rem  run_offline_tests.bat  -  the GREEN SCRIPT, Windows edition.
rem
rem  Native cmd.exe port of run_offline_tests.sh. NO Git-Bash, NO MSYS,
rem  NO PowerShell required. Verification uses certutil (ships with
rem  every Windows) for SHA-256 checksums.
rem
rem  Does the same job as the Unix green script (Fernet-only since
rem  T-002 B-012 - SOPS+Age retired, J-039; there are no pinned
rem  binaries to verify anymore):
rem    Step 1: platform check (informational)
rem    Step 2: run the full offline test suite (pytest tests\) using a
rem            Python that has PyYAML (the conda 'dpl' env, if active)
rem
rem  Usage:    run_offline_tests.bat        (from a cmd.exe prompt in
rem                                          the project root)
rem  Success:  "GREEN" banner, exit code 0.
rem  Failure:  "RED" message naming what to fix, exit code 1.
rem =====================================================================

setlocal EnableExtensions EnableDelayedExpansion

set "SCRIPT_DIR=%~dp0"
if "%SCRIPT_DIR:~-1%"=="\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"
set "BIN_DIR=%SCRIPT_DIR%\bin"

echo === pass_mgr green script - machine certification (Windows) ===
echo.

echo [1/3] Platform: Windows (cmd.exe)
echo.

rem -------------------------------------------------------------------
rem  Step 1: platform check (informational only)
rem -------------------------------------------------------------------
rem  No pinned binaries exist since the SOPS+Age retirement (T-002
rem  B-012). Fernet is baked into the Python environment - the suite
rem  itself is the only gate that matters.

echo [1/2] Platform: Windows (cmd.exe; Fernet-only tree, B-012)
echo.

rem -------------------------------------------------------------------
rem  Step 2: find a Python with PyYAML, then run the offline suite
rem -------------------------------------------------------------------

set "PY="
set "PYARGS="

rem  Prefer the active conda environment (matches vault.sh behavior).
if defined CONDA_PREFIX (
    if exist "%CONDA_PREFIX%\python.exe" (
        "%CONDA_PREFIX%\python.exe" -c "import yaml" >nul 2>&1
        if not errorlevel 1 set "PY=%CONDA_PREFIX%\python.exe"
    )
)

rem  Otherwise: any python.exe on PATH that has PyYAML.
if not defined PY (
    for /f "delims=" %%p in ('where python 2^>nul') do (
        if not defined PY (
            "%%p" -c "import yaml" >nul 2>&1
            if not errorlevel 1 set "PY=%%p"
        )
    )
)

rem  Last resort: the Windows py launcher.
if not defined PY (
    py -3 -c "import yaml" >nul 2>&1
    if not errorlevel 1 (
        set "PY=py"
        set "PYARGS=-3"
    )
)

if not defined PY goto no_python

cd /d "%SCRIPT_DIR%"
echo [2/2] Running offline test suite:
"%PY%" %PYARGS% -m pytest tests\ -v
if errorlevel 1 goto tests_red

rem -------------------------------------------------------------------
rem  Certified
rem -------------------------------------------------------------------


echo.
echo ==================================================
echo  GREEN - this machine's tree is certified:
echo    full offline suite passing, zero network used.
echo  Fernet-only vault (SOPS+Age retired, T-002 B-012).
echo  Trust this copy for extraction work.
echo ==================================================
exit /b 0



:no_python
echo.
echo RED - certification FAILED: no Python found with PyYAML installed.
echo Fix:  conda activate dpl        (recommended)
echo    or: pip install pyyaml
echo Then re-run run_offline_tests.bat
exit /b 1

:tests_red
echo.
echo RED - certification FAILED: test suite is RED (see failures above).
exit /b 1

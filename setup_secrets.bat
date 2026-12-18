@echo off
rem =====================================================================
rem  setup_secrets.bat  -  create the Fernet keys (Windows native
rem                         edition, selector-only; Fernet-only since
rem                         T-002 B-012 - SOPS+Age retired, J-039)
rem
rem  PT-046 addendum: NO environment argument. The environment is
rem  discovered from config\environment.yaml (the ONE declaration),
rem  validated against development|test|production, and the env folder
rem  must already exist (minted from config\_templates\).
rem
rem  Creates keys under %USERPROFILE%\.dpl\keys\<env>\, never overwrites
rem  existing keys, tightens NTFS permissions with icacls (the real
rem  successor of chmod on Windows), and prints the config values for
rem  <env-folder>\pass_mgr.yaml.
rem
rem  First-day sequence (fresh machine):
rem    1. unzip/untar the shipment (or git clone/pull the bundle)
rem    2. mint the env folder:   xcopy /E /I config\_templates config\<env>
rem    3. fill values in the new folder (settings, pass_mgr, ...)
rem    4. declare the environment in config\environment.yaml
rem    5. run this script          <- keys are minted for THAT environment
rem    6. vault.bat scan           <- capture and seal secrets
rem    7. run the gate, then the first real run
rem
rem  IMPORTANT - the config contract: key-file paths in the YAML config
rem  MUST be written in tilde form (~/.dpl/keys/...), never as absolute
rem  Windows paths. resolve_relative_path() accepts ONLY tilde-prefixed
rem  paths for key files. The report below prints the exact values to
rem  paste, in the correct form already.
rem =====================================================================

setlocal EnableExtensions EnableDelayedExpansion

rem --- Step 1: the selector - the ONE declaration ------------------------
if not "%~1"=="" (
    echo.
    echo SETUP FAILED: This script takes NO arguments. The environment is
    echo discovered from config\environment.yaml ^(one place only^). Got: %~1
    echo.
    exit /b 1
)

set "SCRIPT_DIR=%~dp0"
if "%SCRIPT_DIR:~-1%"=="\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"
set "BIN_DIR=%SCRIPT_DIR%\bin"
set "CONFIG_DIR=%SCRIPT_DIR%\config"
set "SELECTOR=%CONFIG_DIR%\environment.yaml"

if not exist "%SELECTOR%" (
    echo.
    echo SETUP FAILED: %SELECTOR% not found. The environment MUST be declared
    echo there before keys can be minted ^(one place only:
    echo environment: development^|test^|production^)
    echo.
    exit /b 1
)

set "ENV="
for /f "usebackq tokens=1,* delims=: " %%a in ("%SELECTOR%") do (
    if /i "%%a"=="environment" set "ENV=%%b"
)
if not defined ENV (
    echo.
    echo SETUP FAILED: %SELECTOR%: missing or empty 'environment' key
    echo ^(one place only: environment: development^|test^|production^)
    echo.
    exit /b 1
)

if /i not "%ENV%"=="development" if /i not "%ENV%"=="test" if /i not "%ENV%"=="production" (
    echo.
    echo SETUP FAILED: %SELECTOR% names environment '%ENV%' - must be one of:
    echo development^|test^|production ^(the folder is not selectable by any
    echo other name^)
    echo.
    exit /b 1
)

set "ENV_DIR=%CONFIG_DIR%\%ENV%"
if not exist "%ENV_DIR%" (
    echo.
    echo SETUP FAILED: %SELECTOR% names environment '%ENV%' but folder
    echo %ENV_DIR% is missing. First-day sequence:
    echo   xcopy /E /I config\_templates %ENV_DIR%
    echo then fill the values, then re-run this script.
    echo.
    exit /b 1
)

if not exist "%ENV_DIR%\secrets\pass_mgr.yaml" (
    echo.
    echo SETUP FAILED: %ENV_DIR%\secrets\pass_mgr.yaml is missing - the env folder
    echo was minted but not filled. Copy the pass_mgr skeleton from
    echo _templates, fill the values, then re-run.
    echo.
    exit /b 1
)

rem --- Step 2: key paths (defaults, or custom with confirmation) ---------
set "HOME_KEYROOT=%USERPROFILE%\.dpl\keys"
set "DEFAULT_FERNET=%HOME_KEYROOT%\%ENV%\fernet\key"
set "STG_KEYS_DIR=%HOME_KEYROOT%\%ENV%\stg_keys"
set "STG_MASTER=%STG_KEYS_DIR%\key"

echo.
echo === pass_mgr key setup - environment: %ENV% (folder: %ENV_DIR%) ===
echo.
echo Default key location:
echo   Fernet key: %DEFAULT_FERNET%
echo.
set "ACCEPT_DEFAULTS="
set /p ACCEPT_DEFAULTS="Accept defaults? (y/n) "

if /i "%ACCEPT_DEFAULTS%"=="y" goto defaults_set

echo.
set "FERNET_PATH="
set /p FERNET_PATH="Fernet key path [Enter = default]: "
if not defined FERNET_PATH set "FERNET_PATH=%DEFAULT_FERNET%"
echo.
echo Using custom location:
echo   Fernet key: %FERNET_PATH%
set "CONT="
set /p CONT="Continue? (y/n) "
if /i not "%CONT%"=="y" (
    echo.
    echo Setup aborted.
    exit /b 0
)
goto step3

:defaults_set
set "FERNET_PATH=%DEFAULT_FERNET%"

:step3
rem --- Step 3: create key directory and lock permissions ----------------
rem  (age-keygen + identity-mint machinery removed with SOPS, T-002 B-012)
for %%d in ("%FERNET_PATH%") do set "FERNET_PARENT=%%~dpd"
mkdir "%HOME_KEYROOT%" 2>nul
mkdir "!FERNET_PARENT!" 2>nul

rem --- Step 4: generate Fernet key (refuse overwrite) -----------------------
if exist "%FERNET_PATH%" (
    echo.
    echo Fernet key already exists at %FERNET_PATH% - skipping ^(protected^).
) else (
    echo Generating Fernet key...
    call :find_python
    if not defined PY goto no_python
    rem  Pass the path via an environment variable - avoids quoting traps
    rem  in the -c snippet. Uses the SAME cryptography package the tests use.
    set "FPL=%FERNET_PATH%"
    "!PY!" !PYARGS! -c "import os; from cryptography.fernet import Fernet; open(os.environ['FPL'],'wb').write(Fernet.generate_key())"
    if errorlevel 1 goto fernet_failed
)

rem --- Step 5: generate stg_keys master key (PT-048) ---------------------------
rem The staging-key bin has its OWN master key - independent blast radius
rem from the password vault (design 2.1). Same ceremony, separate lock.
rem Refuses overwrite like every other key in this script.

if exist "%STG_MASTER%" (
    echo.
    echo stg_keys master already exists at %STG_MASTER% - skipping ^(protected^).
) else (
    if not exist "%STG_KEYS_DIR%" mkdir "%STG_KEYS_DIR%"
    
    call :find_python
    if not defined PY goto no_python
    rem  Pass the path via an environment variable - avoids quoting traps
    rem  in the -c snippet. Uses the SAME cryptography package the tests use.
    set "SPL=%STG_MASTER%"
    echo Generating stg_keys master key...
    "!PY!" !PYARGS! -c "import os; from cryptography.fernet import Fernet; open(os.environ['SPL'],'wb').write(Fernet.generate_key())"
    if errorlevel 1 (
        echo stg_keys master generation failed ^(activate the 'dpl' environment first: conda activate dpl^)
        exit /b 1
    )
)

rem --- Step 6: lock permissions + report --------------------------------
rem  T-010 B-008 (J-074): DIRECTORIES go through :lock_dir (the
rem  inheritance:r + (OI)(CI)F propagation flags), key FILES through
rem  :lock_file - mirroring the .sh reference exactly: dirs 700-equivalent
rem  on ~/.dpl, the keys root, the fernet parent and the stg_keys dir;
rem  600-equivalent on BOTH key files (fernet + stg master).
call :lock_dir "%USERPROFILE%\.dpl"
call :lock_dir "%HOME_KEYROOT%"
call :lock_dir "!FERNET_PARENT!"
call :lock_dir "%STG_KEYS_DIR%"
call :lock_file "%FERNET_PATH%"
call :lock_file "%STG_MASTER%"

echo.
echo ==============================================
echo   Setup complete for '%ENV%'.
echo.
echo   Put THIS value in %ENV_DIR%\secrets\pass_mgr.yaml
echo   ^(copy exactly - tilde form, forward slashes^):
echo.
echo     key_file: ~/.dpl/keys/%ENV%/fernet/key
echo.
echo   ^(custom location: use the path you chose, in tilde form^)
echo.
echo.
echo   stg_keys bin master (PT-048) was also ensured at:
echo     ~/.dpl/keys/%ENV%/stg_keys/key
echo   (no config entry needed - the bin locates it automatically)
echo.
echo   Then run: run_offline_tests.bat
echo ==============================================
echo.
exit /b 0

rem ---------------------------------------------------------------------
rem  Subroutines
rem ---------------------------------------------------------------------

:lock_dir
rem  NTFS equivalent of 'chmod 700' for a directory: disable inherited
rem  permissions, then grant full control to the current user only.
set "LK_TARGET=%~1"
if "!LK_TARGET:~-1!"=="\" set "LK_TARGET=!LK_TARGET:~0,-1!"
icacls "!LK_TARGET!" /inheritance:r /grant:r "%USERNAME%:(OI)(CI)F" >nul 2>&1
if errorlevel 1 echo   ^(warning: could not tighten permissions on !LK_TARGET!^)
goto :eof

:lock_file
rem  NTFS equivalent of 'chmod 600' for a file.
set "LK_TARGET=%~1"
if "!LK_TARGET:~-1!"=="\" set "LK_TARGET=!LK_TARGET:~0,-1!"
icacls "!LK_TARGET!" /inheritance:r /grant:r "%USERNAME%:F" >nul 2>&1
if errorlevel 1 echo   ^(warning: could not tighten permissions on !LK_TARGET!^)
goto :eof

:find_python
rem  Prefer the active conda environment (matches vault.sh / the green
rem  script), then any Python on PATH with 'cryptography', then py -3.
set "PY="
set "PYARGS="
if defined CONDA_PREFIX (
    if exist "%CONDA_PREFIX%\python.exe" (
        "%CONDA_PREFIX%\python.exe" -c "import cryptography" >nul 2>&1
        if not errorlevel 1 set "PY=%CONDA_PREFIX%\python.exe"
    )
)
if not defined PY (
    for /f "delims=" %%p in ('where python 2^>nul') do (
        if not defined PY (
            "%%p" -c "import cryptography" >nul 2>&1
            if not errorlevel 1 set "PY=%%p"
        )
    )
)
if not defined PY (
    py -3 -c "import cryptography" >nul 2>&1
    if not errorlevel 1 (
        set "PY=py"
        set "PYARGS=-3"
    )
)
goto :eof

rem ---------------------------------------------------------------------
rem  Failure exits
rem ---------------------------------------------------------------------

:no_python
echo.
echo SETUP FAILED: no Python found with the 'cryptography' package.
echo Fix:   conda activate dpl        ^(recommended^)
echo     or: pip install cryptography
echo Then re-run setup_secrets.bat
echo.
exit /b 1

:fernet_failed
echo.
echo SETUP FAILED: Fernet key generation failed.
echo Activate the 'dpl' environment first:  conda activate dpl
echo.
exit /b 1

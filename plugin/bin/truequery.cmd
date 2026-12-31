@echo off
rem `truequery` for the agent when Claude Code runs commands in PowerShell
rem or cmd on Windows (Git Bash runs the sh script beside this file). It runs
rem this plugin's own engine, editable, so it is always the plugin's code.
setlocal EnableExtensions DisableDelayedExpansion
set "NoDefaultCurrentDirectoryInExePath=1"
rem (cmd.exe then looks for commands on PATH only, not in the current
rem folder; uv is called by the full path of the uv.exe found on PATH.)
rem PYTHONPATH and PYTHONHOME are the user's settings for their own Python
rem work; the engine needs neither, and an empty or relative PYTHONPATH
rem entry means the current folder, the project.
set "PYTHONPATH="
set "PYTHONHOME="
rem Bytecode goes to the user's own cache; without one, none is written.
if defined LOCALAPPDATA (set "PYTHONPYCACHEPREFIX=%LOCALAPPDATA%\truequery\pycache") else (set "PYTHONPYCACHEPREFIX=" & set "PYTHONDONTWRITEBYTECODE=1")
set "TQUV="
for %%I in (uv.exe) do set "TQUV=%%~$PATH:I"
if not defined TQUV (
  echo truequery: the TrueQuery plugin runs its checker with uv, which isn't installed. Install it from https://docs.astral.sh/uv/ and try again. 1>&2
  exit /b 127
)
for %%I in ("%~dp0..") do set "TQROOT=%%~fI"
rem uv's settings and the Python come from outside the project (see
rem scripts/tq-hook.sh): the settings from the plugin folder (--project),
rem and the Python is found from the plugin folder, without the project's
rem own folders or an activated environment's, and passed by its full path.
rem With none yet, uv gets one as `uv run --python ">=3.11"` always did
rem (a download, when the user's uv settings allow it).
call :findpy
if not defined TQPY (
  call :getpy
  call :findpy
)
if not defined TQPY (
  echo truequery: uv found no Python 3.11 or newer. Install one ^(for example: uv python install 3.12^) and try again. 1>&2
  exit /b 127
)
rem `truequery setup data` says which installer to use by this variable.
set "TRUEQUERY_LAUNCHER=plugin"
rem After `truequery setup data --yes`, the data reader (DuckDB) joins the
rem environment. Hooks don't run this launcher, so they never load it.
set "TQCONF=%XDG_CONFIG_HOME%"
if "%TQCONF%"=="" if defined USERPROFILE set "TQCONF=%USERPROFILE%\.config"
rem Offline first: uv's cache has everything after the first run, and an
rem online start asks the package index again each time its pages expire.
rem (goto, not a parenthesized block: inside one, %ERRORLEVEL% would be
rem read before uv runs)
if defined TQCONF if exist "%TQCONF%\truequery\data-reader" goto withdata
set "TQOFF=--offline"
"%TQUV%" run --quiet --offline --project "%TQROOT%" --no-project --python "%TQPY%" --with-editable "%TQROOT%\engine" -- python -I -B -c "import truequery" >nul 2>nul
if errorlevel 1 set "TQOFF="
"%TQUV%" run --quiet %TQOFF% --project "%TQROOT%" --no-project --python "%TQPY%" --with-editable "%TQROOT%\engine" -- truequery %*
exit /b %ERRORLEVEL%
:withdata
set "TQOFF=--offline"
"%TQUV%" run --quiet --offline --project "%TQROOT%" --no-project --python "%TQPY%" --with-editable "%TQROOT%\engine" --with "duckdb>=1.2.0" -- python -I -B -c "import truequery" >nul 2>nul
if errorlevel 1 set "TQOFF="
"%TQUV%" run --quiet %TQOFF% --project "%TQROOT%" --no-project --python "%TQPY%" --with-editable "%TQROOT%\engine" --with "duckdb>=1.2.0" -- truequery %*
exit /b %ERRORLEVEL%

:findpy
rem The first line `uv python find` prints, run from the plugin folder.
set "TQPY="
setlocal
set "TQFOUND="
call :searchpath
pushd "%TQROOT%"
for /f "usebackq delims=" %%P in (`call "%TQUV%" python find --system ">=3.11" 2^>nul`) do if not defined TQFOUND set "TQFOUND=%%P"
popd
endlocal & set "TQPY=%TQFOUND%"
exit /b 0

:getpy
setlocal
call :searchpath
pushd "%TQROOT%"
"%TQUV%" run --quiet --no-project --python ">=3.11" python -I -c "" >nul 2>nul <nul
popd
endlocal
exit /b 0

:searchpath
rem The interpreter search reads PATH without the project's own folders
rem (up to three levels below its root: the nearest folder above the
rem current one that holds .git, not the home folder, else the current
rem folder) and without an activated environment's folders (VIRTUAL_ENV,
rem CONDA_PREFIX), however PATH spells them, and without empty entries.
rem The user's other Pythons stay. Called inside a setlocal.
rem (A variable is read with its quotes taken out, and only when it is set:
rem for one that isn't, cmd would leave the substitution in as text.)
set "TQHOME="
set "TQVENV="
set "TQCONDA="
if not defined USERPROFILE goto :searchpath_venv
set "TQX=%USERPROFILE:"=%"
for %%P in ("%TQX%\.") do set "TQHOME=%%~fP"
:searchpath_venv
if not defined VIRTUAL_ENV goto :searchpath_conda
set "TQX=%VIRTUAL_ENV:"=%"
for %%P in ("%TQX%\.") do set "TQVENV=%%~fP"
:searchpath_conda
if not defined CONDA_PREFIX goto :searchpath_start
set "TQX=%CONDA_PREFIX:"=%"
for %%P in ("%TQX%\.") do set "TQCONDA=%%~fP"
:searchpath_start
set "TQPROJ="
for %%P in ("%CD%\.") do set "TQUP=%%~fP"
:searchpath_up
if exist "%TQUP%\.git" goto :searchpath_root
for %%P in ("%TQUP%\..") do set "TQNEXT=%%~fP"
if /i "%TQNEXT%"=="%TQUP%" goto :searchpath_cwd
if /i "%TQNEXT%"=="%TQHOME%" goto :searchpath_cwd
set "TQUP=%TQNEXT%"
goto :searchpath_up
:searchpath_root
set "TQPROJ=%TQUP%"
goto :searchpath_proj
:searchpath_cwd
for %%P in ("%CD%\.") do set "TQPROJ=%%~fP"
:searchpath_proj
rem Not when the project folder is the home folder or a drive's root.
if /i "%TQPROJ%"=="%TQHOME%" set "TQPROJ="
if defined TQPROJ if "%TQPROJ:~-1%"=="\" set "TQPROJ="
set "TQSP="
set "TQREST="
if not defined PATH goto :searchpath_done
rem Quotes go first: Windows reads PATH without them, and the loop below
rem then keeps every entry inside one pair of quotes.
set "TQREST=%PATH:"=%"
:searchpath_next
if not defined TQREST goto :searchpath_done
set "TQCUR=%TQREST%"
set "TQREST="
set "TQENTRY="
for /f "tokens=1* delims=; eol=|" %%A in ("%TQCUR%") do (
  set "TQENTRY=%%A"
  set "TQREST=%%B"
)
if defined TQENTRY call :searchpath_keep
goto :searchpath_next
:searchpath_done
set "PATH=%TQSP%"
set "VIRTUAL_ENV="
set "CONDA_PREFIX="
exit /b 0

:searchpath_keep
set "TQDROP="
for %%P in ("%TQENTRY%\." "%TQENTRY%\.." "%TQENTRY%\..\.." "%TQENTRY%\..\..\..") do (
  if /i "%%~fP"=="%TQPROJ%" set "TQDROP=1"
  if /i "%%~fP"=="%TQVENV%" set "TQDROP=1"
  if /i "%%~fP"=="%TQCONDA%" set "TQDROP=1"
)
if defined TQDROP exit /b 0
if defined TQSP (set "TQSP=%TQSP%;%TQENTRY%") else (set "TQSP=%TQENTRY%")
exit /b 0

@echo off
rem `truequery` for the agent on Windows, in TrueQuery's package for
rem Cortex Code. It runs the engine this package was built with, from PyPI,
rem through uv's uvx (the sh script beside this file does the same).
setlocal EnableExtensions DisableDelayedExpansion
set "NoDefaultCurrentDirectoryInExePath=1"
rem (cmd.exe then looks for commands on PATH only, not in the current
rem folder; uvx is called by the full path of the uvx.exe found on PATH.)
rem PYTHONPATH and PYTHONHOME are the user's settings for their own Python
rem work; the engine needs neither, and an empty or relative PYTHONPATH
rem entry means the current folder, the project.
set "PYTHONPATH="
set "PYTHONHOME="
set "TQUVX="
for %%I in (uvx.exe) do set "TQUVX=%%~$PATH:I"
if not defined TQUVX (
  echo truequery: this TrueQuery package runs its checker with uv's uvx, which isn't installed. Install uv from https://docs.astral.sh/uv/ and try again. 1>&2
  exit /b 127
)
"%TQUVX%" --from "truequery==0.5.1" truequery %*
exit /b %ERRORLEVEL%

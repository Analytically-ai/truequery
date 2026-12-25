@echo off
rem `truequery` for the agent on Windows, in TrueQuery's package for
rem Cortex Code. It runs the engine this package was built with, from PyPI,
rem through uv's uvx (the sh script beside this file does the same).
where uvx >nul 2>nul
if errorlevel 1 (
  echo truequery: this TrueQuery package runs its checker with uv's uvx, which isn't installed. Install uv from https://docs.astral.sh/uv/ and try again. 1>&2
  exit /b 127
)
uvx --from "truequery==0.5.0" truequery %*
exit /b %ERRORLEVEL%

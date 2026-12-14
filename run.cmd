@echo off
rem ------------------------------------------------------------------
rem  yt2note - process every link file in the "input" folder.
rem  Double-click this file, or run it from a terminal.
rem  Extra options are passed through, e.g.:  run.cmd --whisper-model medium
rem ------------------------------------------------------------------
setlocal
cd /d "%~dp0"

rem Folder of the Python virtual environment that contains WhisperX.
rem Change this line if your environment lives somewhere else.
set "VENV=%USERPROFILE%\whisperx-env"

if not exist "%VENV%\Scripts\activate.bat" (
    echo Could not find the WhisperX environment at: %VENV%
    echo Edit the VENV line in run.cmd.
    pause
    exit /b 1
)

call "%VENV%\Scripts\activate.bat"
python yt2note.py %*

echo.
pause

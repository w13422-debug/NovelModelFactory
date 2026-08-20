@echo off
setlocal
cd /d "%~dp0"
if not exist "%~dp0dist\NovelModelFactory\NovelModelFactory.exe" (
  call "%~dp0build-windows.bat"
  if errorlevel 1 exit /b 1
)
start "" "%~dp0dist\NovelModelFactory\NovelModelFactory.exe"

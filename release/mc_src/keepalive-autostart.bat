@echo off
rem SafeShell Pro - auto-start resident WSL keepalive at Windows logon.
rem Installed by install.bat / install.sh into the Startup folder.
rem Keeps WSL2 VM, dockerd and gateway container alive; window minimizes.
start "" /min "C:\safeshell-keepalive\keep-wsl.bat"

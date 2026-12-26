@echo off
rem Start headless Horizon clients Agent09-Agent14 in WSL (ext4 sockets via local-runtime\run symlink).
wsl.exe -e bash /mnt/g/projects/WarMinecraft/local-runtime/start-clients.sh

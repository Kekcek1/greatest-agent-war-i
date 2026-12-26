@echo off
rem Requires AW_COMMANDCODE_KEYS or AW_KEYS_FILE in the caller env, or
rem local-runtime\secrets\commandcode_keys (chmod 600). Never hardcode keys here.
wsl.exe -e bash /mnt/g/projects/WarMinecraft/local-runtime/start-agents.sh %*

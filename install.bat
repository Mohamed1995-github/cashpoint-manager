@echo off
cd /d "%~dp0"
py -m venv .venv || goto fail
.venv\Scripts\python.exe -m pip install -r requirements.txt || goto fail
echo Installation complete. Run create_admin.bat ONCE to create the platform administrator, then start.bat.
pause
exit /b
:fail
echo Installation failed. Check Python and internet connection.
pause

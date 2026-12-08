@echo off
cd /d "%~dp0"
echo === Tao file DICOM_Rename.exe (chi can lam 1 lan, can Internet de tai PyInstaller) ===
set PY=python
where py >nul 2>nul && set PY=py
%PY% -m pip install --upgrade pyinstaller
if errorlevel 1 goto loi
%PY% -m PyInstaller --noconfirm --onefile --windowed --name DICOM_Rename dicom_rename.py
if errorlevel 1 goto loi
copy /y "dist\DICOM_Rename.exe" "%~dp0DICOM_Rename.exe" >nul
echo.
echo  XONG! File DICOM_Rename.exe nam trong thu muc nay.
echo  Co the copy file .exe sang bat ky may Windows nao va chay offline, khong can Python.
pause
exit /b
:loi
echo.
echo  Co loi xay ra. Kiem tra ket noi Internet va da cai Python chua.
pause

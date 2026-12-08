@echo off
cd /d "%~dp0"
where pyw >nul 2>nul && (start "" pyw "%~dp0dicom_rename.py" & exit /b)
where pythonw >nul 2>nul && (start "" pythonw "%~dp0dicom_rename.py" & exit /b)
where py >nul 2>nul && (py "%~dp0dicom_rename.py" & exit /b)
where python >nul 2>nul && (python "%~dp0dicom_rename.py" & exit /b)
echo.
echo  KHONG TIM THAY PYTHON TREN MAY.
echo  Hay cai Python 3 (python.org), khi cai nho tick "Add python.exe to PATH".
echo  Xem file HUONG_DAN.txt de biet chi tiet.
echo.
pause

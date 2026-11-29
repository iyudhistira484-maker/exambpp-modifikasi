@echo off
setlocal
cd /d "%~dp0"

REM ============================================================
REM  Cello Trading - build Windows (onedir + windowed)
REM  Hasil: dist\CelloTrading\CelloTrading.exe
REM  Jangan --onefile (start lambat & masalah data folder).
REM ============================================================

echo [1/3] Menyiapkan dependensi...
python -m pip install -r requirements.txt
python -m pip install pyinstaller

echo [2/3] Membuat logo.png 512px lalu konversi ke cello.ico (Pillow)...
python -c "from PIL import Image, ImageDraw; s=512; img=Image.new('RGBA',(s,s),(0,0,0,0)); d=ImageDraw.Draw(img); d.ellipse([16,16,s-16,s-16], fill=(16,185,129,255), outline=(15,23,42,255), width=10); d.arc([s//4,s//4,s-s//4,s-s//4], 40, 320, fill=(255,255,255,230), width=52); img.save('logo.png'); img.save('cello.ico', sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)]); print('logo.png + cello.ico dibuat')"
if errorlevel 1 goto :fail

echo [3/3] Build PyInstaller --onedir --windowed...
pyinstaller --onedir --windowed --icon cello.ico --name CelloTrading --add-data "app/ui;app/ui" main.py
if errorlevel 1 goto :fail

echo.
echo Selesai: dist\CelloTrading\CelloTrading.exe
echo Jalan di mesin bersih: salin seluruh folder dist\CelloTrading\
echo.
echo Catatan alternatif: Nuitka
echo   python -m pip install nuitka
echo   python -m nuitka --standalone --windows-disable-console --include-data-dir=app/ui=app/ui --output-filename=CelloTrading.exe main.py
goto :eof

:fail
echo BUILD GAGAL
exit /b 1

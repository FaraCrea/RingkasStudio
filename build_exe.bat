@echo off
REM Builds Ringkas Studio into dist\RingkasStudio\RingkasStudio.exe (PyInstaller, onedir).
REM Needs: pip install pyinstaller pillow-heif  +  ffmpeg\ffmpeg.exe + ffmpeg\ffprobe.exe  +  models\u2netp.onnx
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --windowed ^
  --name RingkasStudio --icon assets\icon.ico --paths src ^
  --add-data "assets;assets" --add-data "models;models" --add-data "ffmpeg;ffmpeg" ^
  --collect-all rapidocr_onnxruntime --collect-all faster_whisper --collect-all ctranslate2 ^
  --collect-all av --collect-all pdf2docx --collect-data pptx --collect-data docx ^
  --hidden-import selftest --hidden-import fitz --hidden-import pymupdf --collect-all pillow_heif ^
  --exclude-module tkinter --exclude-module matplotlib --exclude-module IPython --exclude-module pytest ^
  src\gui.py
echo.
echo Done. Output: dist\RingkasStudio\RingkasStudio.exe

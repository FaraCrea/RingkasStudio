# Ringkas Studio (folder: Foto Compres) — CLAUDE.md

Dibaca otomatis setiap sesi Claude dibuka di folder ini. Project TERPISAH dari
CLAUDE.md trading di `D:\Claude\` — jangan campur konteksnya.

## Apa ini

Desktop app Windows "Ringkas Studio": kompres + edit + konversi untuk **foto,
video, dan PDF**, semua diproses lokal (tanpa upload). Python 3.12 + PySide6
(GUI) + Pillow + PyMuPDF + FFmpeg (video) + ONNX (OCR, hapus background) +
faster-whisper (auto-caption).

## Menjalankan / build

```bash
pip install -r requirements.txt
python src/gui.py          # atau run.bat
build_exe.bat              # -> dist\RingkasStudio\RingkasStudio.exe (PyInstaller onedir)
python tools/make_icon.py  # regenerasi assets/icon.ico
```
Build butuh `ffmpeg/ffmpeg.exe` + `ffprobe.exe` (build "essentials" gyan.dev,
cukup — ada libx264/x265/vp9/vidstab/drawtext/subtitles; versi "full" 2x lebih
besar tanpa manfaat), `models/u2netp.onnx` (hapus background, 4,4 MB), dan
`assets/icon.ico`. Model Whisper TIDAK dibundel: diunduh sekali ke
`%LOCALAPPDATA%\RingkasStudio\whisper` saat pertama dipakai.

## Struktur `src/`

Logika murni (tanpa Qt, bisa dites mandiri):
- `compressor.py` kompres foto · `video_compressor.py` kompres video (FFmpeg) ·
  `pdf_compressor.py` kompres PDF (rekompres gambar)
- `pdf_tools.py` gabung/pisah/atur halaman/gambar↔PDF/password ·
  `pdf_editor.py` anotasi, watermark, nomor halaman, redaksi, form, bandingkan ·
  `pdf_convert.py` PDF→Word/Excel/PPT/teks/HTML + Office→PDF (COM/LibreOffice) ·
  `ocr.py` RapidOCR (PDF scan → PDF bisa dicari / teks)
- `photo_editor.py` penyesuaian, filter, crop, teks/stiker, hapus background ·
  `video_tools.py` trim, gabung, rasio, audio, GIF, subtitle, auto-caption, efek, stabilizer
- `watermark.py` posisi 9-arah bersama (foto/video/PDF) · `app_paths.py` path
  resource (aman saat frozen) + `APP_NAME` · `style.py` SATU-SATUNYA sumber
  warna/QSS (aksen per area via `accent_qss`)

GUI: `gui.py` (MainWindow: sidebar, beranda, halaman kompres Foto/Video/PDF,
alat PDF lama) + `page_pdf_editor.py`, `page_photo.py`, `page_video.py`,
`page_convert.py` + `ui_common.py` (WrapLabel, FlowLayout, TaskThread, helper) +
`dialogs.py` (FormDialog generik).

## Aturan penting / gotcha (JANGAN diulangi)

1. **Teks QPushButton/QCheckBox/QMenu/QGroupBox/tab TIDAK boleh berisi `&`** —
   Qt menjadikannya mnemonic (huruf berikutnya hilang). Tulis "dan", atau
   `&&` untuk literal. QLabel aman.
2. `style.py`: begitu `::indicator` disentuh, bentuk default radio/checkbox
   hilang — definisikan lengkap (checked/unchecked/disabled).
3. QComboBox disabled tidak konsisten redup → `make_combo_dim_reliably()`.
4. QLabel word-wrap bersarang salah hitung tinggi → pakai `WrapLabel`.
5. QTableWidget default editable → set `NoEditTriggers`.
6. Toolbar berisi banyak tombol → pakai `flow_row()`/`FlowLayout` (membungkus),
   jangan QHBoxLayout (memaksa lebar minimum jendela).
7. **FFmpeg drawtext/subtitles**: jangan pakai `font=` (fontconfig build ini
   tanpa config → proses crash 0xC0000005); pakai `fontfile=`/`fontsdir=` ke
   `C:\Windows\Fonts`. Path user (apostrof/titik dua) tidak bisa di-escape
   andal di filtergraph → salin ke nama temp aman (`_safe_temp_copy`).
   `scale2ref` `main_w` tidak merujuk video utama di build ini → hitung ukuran
   watermark di Python. `unsharp` setelah `vidstabtransform` bikin crash.
8. `-ss/-t` untuk sampel estimasi harus SEBELUM `-i` (kalau tidak, dihitung di
   timeline output setelah setpts).
9. App frozen tanpa konsol: `sys.stdout/stderr` bisa None dan child process
   tanpa stdin → `harden_subprocess()` + devnull di `main()`.
10. faster-whisper: decode audio sendiri lewat FFmpeg (PyAV baru merusak
    `av.open(metadata_errors=...)`).
11. Setelah mengedit file lewat heredoc bash, hati-hati dengan `\n` literal di
    string Python (rusak jadi baris baru) — pakai Edit tool atau tulis skrip
    patch via Write.
12. Jangan `QApplication.processEvents()` biasa di loop render thumbnail
    (input ulang mid-load merusak state) — pakai `ExcludeUserInputEvents`.

## Fitur utama (cek dulu sebelum menulis ulang)

Kompres Foto/Video/PDF (slider kualitas + target ukuran, preset medsos,
watermark, kecepatan video, estimasi live) · Editor Foto · Alat Video · Editor
PDF (baca 1 halaman, anotasi, redaksi, tanda tangan, dokumen-menu) · Kelola
Halaman (grid thumbnail, seleksi bertahan, mode baca 1 halaman) · Gabung/Pisah/
Password/Gambar↔PDF · Konversi & OCR. Tabel hasil double-click membuka file;
tiap tab punya "Buka Folder".

## Catatan verifikasi

Tanpa akses screenshot desktop, render halaman lewat
`QT_QPA_PLATFORM=offscreen` + `QT_QPA_FONTDIR=C:/Windows/Fonts` +
`widget.grab().save(png)` lalu baca PNG-nya. Tunggu event loop (`QTest.qWait`)
sebelum grab agar render lazy selesai.

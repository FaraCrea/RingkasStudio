# Ringkas Studio

Aplikasi desktop Windows (Python + PySide6) untuk kompres, edit, dan konversi
foto, video, dan PDF. Semua diproses lokal, tanpa upload.

Halaman: Kompres Foto, Kompres Video, Kompres PDF, Editor Foto, Alat Video,
Editor PDF, Kelola Halaman, Gabung PDF, Pisah PDF, Gambar ke PDF, Password PDF,
Konversi dan OCR.

## Cara Jalankan

Double-click `run.bat`, atau dari terminal:

```bash
python src/gui.py
```

Dependensi (`Pillow`, `PySide6`) sudah diinstall di environment ini. Kalau pindah
komputer: `pip install -r requirements.txt`.

## Kenyamanan pakai

- Seret file (foto, video, PDF, atau folder) ke Beranda: langsung masuk ke
  halaman Kompres yang tepat.
- Daftar file kosong menampilkan area "seret ke sini" yang juga bisa diklik
  untuk memilih file.
- Halaman Kompres punya bar aksi tetap di bawah: ringkasan file, progres,
  tombol Buka Folder Hasil, dan tombol kompres yang selalu terlihat.
- Ukuran dan posisi jendela diingat saat aplikasi dibuka lagi.
- Folder hasil yang terakhir dipilih diingat; semua alat memakai folder `RingkasStudio_Output`.
- Tombol kompres berubah jadi "Batalkan" saat proses berjalan.
- Kalau hasil kompres malah lebih besar (dan tidak ada resize/watermark), file asli
  yang disimpan, dengan metadata tetap dihapus bila opsinya aktif.
- Semua tombol punya penjelasan saat kursor diarahkan; tombol bawaan Qt
  (Ya/Tidak/Batal, menu salin-tempel) berbahasa Indonesia.
- Tombol Delete menghapus file terpilih dari daftar; baris di Gabung PDF dan
  Gambar ke PDF bisa digeser dengan mouse.

## Fitur baru (v2.1)

- Foto iPhone (HEIC/HEIF) dan AVIF bisa dibuka di semua alat foto (perlu `pillow-heif`).
- Menu klik kanan Explorer "Kompres dengan Ringkas Studio" (dipasang installer, opsional).
  Banyak file terpilih masuk ke satu jendela; membuka aplikasi lagi hanya memunculkan jendela yang ada.
- Pilihan "Tujuan" di halaman Kompres: Kirim WhatsApp, upload formulir maks 200 KB / 500 KB / 1 MB,
  lampiran email, marketplace, Instagram, dan lainnya. Pengaturan sendiri bisa disimpan sebagai favorit.
- Kolom "Nama hasil" untuk ganti nama massal: `produk-{no}`, `{nama}`, `{tanggal}`.
- Total ruang yang sudah dihemat tampil di Beranda.
- Tema terang dan gelap (tombol di menu samping, langsung berganti).

## Fitur (Kompres Foto)

- **Batch**: drag & drop banyak file/folder sekaligus, atau tombol "Tambah File..." (multi-select).
- **Mode Slider Kualitas** (1-100) atau **Target Ukuran File (KB)** — sistem otomatis
  cari kualitas terbaik lewat binary search supaya hasil sedekat mungkin ke target
  tanpa kualitas jatuh sia-sia. Kedua mode saling grey-out otomatis.
- **Format output**: JPEG (progressive + optimize, encoder Pillow terbaik tanpa
  binary eksternal), WebP (method=6, kompresi terbaik), PNG (palette quantization
  sebagai lever "quality" karena PNG lossless, transparansi tetap terjaga).
- **Resize opsional**: batasi sisi terpanjang (px), skala persen, atau preset
  medsos siap pakai (Instagram feed 1:1/4:5/landscape, Story/Reels, Facebook
  feed/cover/story, Facebook Marketplace) — preset pakai cover-crop supaya pas
  persis tanpa gambar gepeng.
- **Preview & estimasi real-time**: thumbnail + estimasi ukuran hasil kompres
  untuk file yang sedang dipilih, update otomatis tiap slider/setting diubah.
  Ini SELALU per-file, bukan akumulasi total semua file di batch.
- **Rekomendasi kualitas** dihitung dari encode nyata (quality 82), bukan tebakan.
- **Hapus metadata EXIF** (default aktif) untuk hemat ukuran ekstra.
- Tabel hasil (read-only): ukuran asli vs baru, persentase hemat (ditandai
  merah kalau hasil malah lebih besar dari asli), quality/colors yang dipakai per file.

## Struktur

- `src/compressor.py` — logika kompresi murni (tidak bergantung GUI), bisa dipakai ulang dari CLI/script lain.
- `src/gui.py` — aplikasi PySide6.
- `src/style.py` — semua warna & QSS tampilan.

Detail arsitektur, keputusan desain, dan beberapa Qt gotcha yang sudah
ditemukan & difix ada di [`CLAUDE.md`](CLAUDE.md) — baca itu dulu kalau mau
lanjut kembangkan.

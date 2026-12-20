# Laporan Penugasan Teknologi IoT

Buka laporan.pdf, atau edit laporan.tex untuk melengkapi identitas, pembagian kerja, tanggal dan tanda tangan.
Jalankan perintah berikut dari direktori ini.

    latexmk -pdf -interaction=nonstopmode -halt-on-error laporan.tex

Paket sumber memuat grafik PDF dan data sehingga kompilasi dapat berjalan tanpa akses ke perangkat, broker, atau database. Jalankan gnuplot grafik.gp untuk menggambar ulang. Ekspor ulang dari repositori lokal dengan python ekspor.py memerlukan snapshot SQLite dan artefak CO B-seed42. Ekspor membaca SQLite tanpa mengubahnya.

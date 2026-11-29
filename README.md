# Cello Trading

Aplikasi otomasi pribadi, bukan produk investasi dan bukan saran keuangan — profit tidak dijamin.

Desktop Windows untuk otomasi trading rule-based (if-then murni, tanpa ML / tanpa model
prediksi) di platform Stockity, aset **Crypto IDX Prediction (Z-CRY/IDX)** — binary option
PUT/CALL dengan nominal, expiry detik, dan hasil biner. Risiko dikelola di level stake dan
sesi (martingale terbatas, stop loss harian, target profit, batas kalah beruntun), bukan
stop loss per posisi.

## Instalasi

1. **Python 3.11** (wajib; versi 3.10–3.13 masih didukung, **Python 3.14 tidak**
   karena paket `pillow`/`pydantic-core` belum punya wheel untuknya) — untuk
   pemakaian akhir cukup hasil build (lihat *Build*).
2. `pip install -r requirements.txt`
3. Jalankan: `python main.py`

Jika mesin punya beberapa versi Python, buat venv dengan eksplisit:
`py -3.11 -m venv .venv` lalu `.venv\Scripts\activate`.

Semua data aplikasi berada di `%APPDATA%\CelloTrading` (config.yaml, `cello.db`, log,
kunci enkripsi). Aplikasi tidak pernah menulis ke folder `.exe`. Password disimpan
terenkripsi (Fernet) dengan kunci di file terpisah.

## Mode MOCK (demo tanpa akun)

Syarat nomor satu: aplikasi harus bisa didemokan tanpa akun.

- Set `mode: "mock"` di config (default), atau jalankan dengan env `MOCK=true`.
- Mock = **nol jaringan, nol kredensial**: tick sintetis random-walk, pipeline penuh
  (sinyal → risiko → order → settlement acak sesuai payout → DB), semua tercatat di
  `cello.db`.
- Saat mode mock, sesi berjalan otomatis begitu aplikasi dibuka.

## Pindah ke akun demo (live)

1. Buka **Konfigurasi** dari dashboard.
2. Isi email + password platform, pilih wallet `demo`, nominal stake, interval, batas risiko.
3. Tekan **Tes Koneksi** (login tanpa order). Tombol **Mulai** aktif setelah tes sukses.
4. Tekan **Mulai**.

Protokol mengikuti library komunitas yang terbukti jalan (login passport + WebSocket
Phoenix Channels).

**Run pertama mode live (penting):** semua event mentah yang belum dikenal dicatat
sekali per jenisnya di `%APPDATA%\CelloTrading\logs\cello.log` (level DEBUG, kunci
`event` + `keys`) untuk memetakan event tick. Jika chart masih kosong setelah
beberapa menit (parser tick belum terbukti), kirim isi `cello.log` ke pengembang
agar parser `app/market.py` dikunci ke nama event & field harga yang benar.

Menyimpan konfigurasi yang berubah saat sesi berjalan akan **menghentikan sesi
otomatis** — tekan **Mulai** lagi untuk memakai konfigurasi baru.

## Troubleshooting koneksi live

**"Tes Koneksi" timeout** (`Connection to api.stockity.id timed out`):
koneksi tidak sampai ke server (bukan kredensial) — biasanya blokiran ISP /
firewall. Urutan penanganan:

0. **Cek pembajakan DNS**: jalankan `nslookup api.stockity.id` — bila jawabnya
   mengarah ke host aneh (mis. `filter.*.com`, `internetpositif`, dsb.) DAN
   `nslookup api.stockity.id 1.1.1.1` juga memberi jawaban palsu yang sama,
   berarti ISP melakukan **intercept DNS transparan** (jawaban resolver apa pun
   dipalsukan). Ganti DNS biasa TIDAK cukup. Uji apakah IP asli masih bisa
   dihubungi (bypass DNS total):
   `curl -I --connect-timeout 10 --resolve stockity.id:443:104.21.42.217 https://stockity.id`
   - Berhasil → jaringan tembus ke server asli; perbaiki dengan salah satu:
     (a) **pin IP di file hosts** (jalankan Notepad sebagai Administrator, buka
     `C:\Windows\System32\drivers\etc\hosts`, tambah baris
     `104.21.42.217 stockity.id` / `api.stockity.id` / `ws.stockity.id`
     (IP cadangan `172.67.166.154`), simpan, `ipconfig /flushdns`);
     (b) aktifkan **DNS terenkripsi (DoH)** di Windows (Settings → Network →
     DNS → Manual → 1.1.1.1 dengan "DNS over HTTPS: On");
     (c) VPN.
   - Timeout juga → ISP memblokir sampai level IP/SNI → **VPN / proxy**
     (atau hotspot operator lain).
   Jangan menilai dari browser: browser bisa tembus karena Secure DNS/DoH.
1. Buka `https://stockity.id` di browser dari jaringan yang sama. Kalau juga
   tidak bisa → jaringan memang memblokir. (Browser bisa tetap tembus karena
   Secure DNS/DoH — bukan berarti jaringan bersih.)
2. **Pakai VPN**, atau coba jaringan lain (mis. hotspot HP operator lain).
3. Lewat proxy (DNS di-resolve di sisi proxy, ikut mem-bypass filter DNS
   lokal): set env sebelum menjalankan aplikasi
   `set HTTPS_PROXY=http://host:port` (dipakai login via requests, dan
   otomatis juga untuk WebSocket).
4. Bila platform memberikan **domain mirror resmi**, ubah field `platform` di
   Konfigurasi (semua URL dibangkitkan dari field ini).

**Login ditolak** (ada balasan server): periksa email/password — coba login
manual di web Stockity dulu.

## Build (Windows)

```
build.bat
```

Menghasilkan `dist\CelloTrading\CelloTrading.exe` (PyInstaller `--onedir --windowed`,
ikon `cello.ico` dibuat dari `logo.png` 512px via Pillow). Salin seluruh folder
`dist\CelloTrading` ke mesin target. Alternatif build dengan Nuitka tercatat di dalam
`build.bat`.

## Fitur desktop

- Mutex `Global\CelloTradingSingleton` — instance kedua memfokuskan jendela lama.
- Jendela 1280x800; tombol close menyembunyikan jendela ke tray (proses tetap hidup).
  Keluar hanya dari menu tray (menutup WS dan flush DB dengan rapi).
- Ikon tray mengikuti status; autostart HKCU Run opsional (`autostart: true`).
- Tanpa WebView2: otomatis membuka browser default.
- Log JSON rotasi harian; email/password/token disensor jadi `***`; data > 90 hari
  dihapus tiap start.

## Konfigurasi ringkas

| Kunci | Keterangan |
| --- | --- |
| `mode` | `mock` / `live` |
| `wallet_type` | `demo` / `live` |
| `interval_seconds` | kelipatan 5 (default 5) |
| `expiry_strategy` | `grid` (expire_at jatuh tepat di batas interval) / `absolute` (fallback bila server komplain) |
| `base_stake`, `martingale_multiplier`, `max_martingale_steps` | manajemen stake (kalah: x multiplier dibulatkan 1000; menang/draw: reset) |
| `daily_stop_loss_pct`, `daily_target_profit_pct`, `max_trades_per_session`, `max_consecutive_losses`, `cooldown_seconds` | guard sesi |
| `min_confidence`, `entry_offset_ms` | ambang sinyal & jendela entry (sisa wajib >= 1500 ms; jendela efektif minimal seluas satu interval supaya entry saat candle close selalu mungkin) |
| `payout_pct` | payout aset (mock); di live dibaca dari event server |

## Sinyal (deterministik, pada candle close)

EMA 9 vs 21 (arah tren), RSI 14 (tolak CALL saat > 78, tolak PUT saat < 22),
Bollinger 20/2 (mean-reversion di band luar), filter ATR(14) di bawah persentil 30
dari 100 candle (skip), konfirmasi minimal 2 candle searah. Semua keputusan — termasuk
penolakan — masuk log dan tabel `signals`.

## Pengujian

```
python -m pytest tests/ -q
```

Mencakup martingale stake, guard stop tepat di batas, transisi state, validasi
konfigurasi, sinyal sintetis, dan perhitungan `expire_at` grid untuk interval
5/15/30/60 detik termasuk kasus detik tepat di batas.

## Struktur

```
main.py              entry point desktop (mutex, tray, jendela, lifecycle)
app/paths.py         lokasi %APPDATA%\CelloTrading
app/config.py        konfigurasi Pydantic + enkripsi password
app/protocol.py      protokol Stockity (join, order, expiry grid, parser event)
app/connection.py    MockConnection (tanpa jaringan) & LiveConnection (WS)
app/market.py        ring buffer tick + candle + parser tick (TODO live)
app/signals.py       indikator & sinyal deterministik
app/risk.py          martingale stake + guard sesi
app/executor.py      eksekusi order (satu per waktu) + engine pipeline
app/state.py         state machine + runtime context
app/store.py         SQLite: sessions, trades, signals
app/api.py           FastAPI lokal (127.0.0.1, port acak)
app/tray.py          system tray
app/ui/              dashboard, settings, app.js
tests/               pytest
```

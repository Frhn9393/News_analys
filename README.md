# Sistem Analisis Berita Ekonomi XAUUSD (Gold)

Sistem analisis berita ekonomi semi-otomatis untuk **XAUUSD (Gold)** berbasis Python 3.10+, dilengkapi mesin skor kuantitatif `decimal.Decimal` presisi penuh, antarmuka CLI lokal kontras tinggi, **Dashboard Web Dark-Mode (FastAPI + Vercel Serverless)**, notifikasi Telegram HTML, dan **Radar Berita Non-USD**.

---

## Fitur Utama

1. **Mesin Z-Score `Decimal` Presisi Penuh (Tanpa Float):**
   - Konvensi Hawkishness: `(+)` = Hawkish USD / Bearish XAUUSD (`SELL`), `(-)` = Dovish USD / Bullish XAUUSD (`BUY`).
   - 9 paket rilis resmi AS & 19 indikator terdaftar (Inflasi CPI/PPI/PCE termasuk `CORE_PCE_YOY` & `HEADLINE_PCE_YOY`, Ketenagakerjaan NFP/Unemployment/AHE/Initial Jobless Claims, Pertumbuhan GDP/Retail Sales/ISM Mfg & Services).
   - Normalisasi bobot dinamis tanpa dilusi, pengaman typo batas wajar lintas-lokal (`0.3%`, `0,3%`, `-0,2%`, `250K`, `250,000`, `1.2M`, `0.0%`), dan winsorization cap `±5.00`.
2. **Filter Konflik 3-Tingkat & Sensitivitas Revisi Per Paket:**
   - **Konflik Keras 1:** Dua komponen utama (bobot ternormalisasi `>= 0.20`) berlawanan tanda dengan `|Z| >= 0.50`.
   - **Konflik Keras 2:** Komponen minor (`< 0.20`) berlawanan ekstrem (`|Z| >= 1.50`) terhadap Komposit Primer.
   - **Konflik Keras 3 (Paket Sensitif Revisi — NFP & Retail Sales):** Koefisien revisi `0.25` (clip `±1.00`), memblokir entry bila `|Z_rev| >= 1.50` berlawanan arah dengan Komposit Primer.
   - **Konflik Lintas-Paket (`[SERENTAK]`):** Mendeteksi konflik arah ketika 2+ paket resmi rilis pada waktu yang sama.
3. **5 Regime Makro & Deteksi Otomatis `THIN_LIQUIDITY`:**
   - `NORMAL` (`±0.50`), `HAWKISH_FED` (`SELL >= +0.45`, `BUY <= -0.60`), `DOVISH_FED` (`SELL >= +0.60`, `BUY <= -0.45`), `GEOPOLITICAL_RISK` (`SELL >= +0.85`, `BUY <= -0.50`), dan `THIN_LIQUIDITY` (`±0.90`).
   - Deteksi otomatis `Bank Holiday` pada `USD` atau `>= 2` mata uang utama (`EUR`, `GBP`, `JPY`) pada H / H+1 untuk memicu peringatan likuiditas tipis.
   - Guardrail regime defensif: membatasi `MACRO_MULTIPLIER <= 1.00` secara default pada `GEOPOLITICAL_RISK` dan `THIN_LIQUIDITY` kecuali dipaksa eksplisit.
4. **Filter Relevansi XAUUSD & Cross-Enrichment (Biquote + ForexFactory):**
   - Event kualitatif FOMC/Fed (`FOMC Meeting Minutes`, `Fed Chair Powell`, `Federal Funds Rate`, dll.) selalu lolos sebagai `TINGGI (KUALITATIF)` (`FOMC/FED`).
   - Kebisingan energi (`Crude Oil`, `Natural Gas`, `EIA`) disembunyikan secara default; PMI regional (`Chicago PMI`, `Empire State`, `Philly Fed`) diturunkan ke `SEDANG`.
   - Backfill otomatis `Forecast`/`Previous` kosong pada Biquote dari ForexFactory tanpa menimpa data valid Biquote, plus dynamic cache bypass T-30 menit sebelum rilis Tier-1.
5. **Radar Berita Non-USD (Read-Only Volatility Awareness):**
   - Pemantauan berita `EUR`, `GBP`, `JPY`, `CNY`, `AUD`, `CAD`, `CHF` lengkap dengan daftar `Pair Terdampak` dan `Efek ke XAUUSD` (tersedia di Tab 3 Web UI dan Menu `[7]` / `--radar` di CLI).
6. **Jurnal Kalibrasi 19 Kolom (`utf-8-sig`) & Mode Latihan (`dry_run`):**
   - Lokal: tersimpan otomatis ke `logs/news_journal.csv`.
   - Web/Vercel: tersimpan di `localStorage` browser dengan edit inline 5 kolom pasca-berita (`XAU_Move_1m`, `XAU_Move_5m`, `XAU_Move_15m`, `Max_Spread`, `Execution_Notes`) + 1-klik **Ekspor/Impor CSV**.

---

## Struktur Proyek

```text
.
├── api/
│   └── index.py             # Entrypoint FastAPI (Vercel Serverless & lokal)
├── public/
│   ├── index.html           # Dashboard Web Dark-Mode (4 Tab, Bahasa Indonesia)
│   ├── styles.css           # Tema gelap responsif + container-query tables
│   └── app.js               # Logika kalkulator, jadwal, radar, & jurnal CSV
├── config.py                # Konstanta Decimal, 19 indikator, 9 paket, 5 regime
├── models.py                # Dataclasses & Enums bertipe ketat
├── utils.py                 # Parser Decimal lintas-lokal, TZ WIB/ET, sensor rahasia
├── data_fetcher.py          # Biquote + ForexFactory cross-enrichment, Radar Non-USD
├── scoring_engine.py        # Mesin Z-Score Decimal, filter konflik, evaluasi serentak
├── notifier.py              # Dashboard terminal Rich + pengirim Telegram HTML aman
├── logger.py                # Jurnal 19 kolom CSV utf-8-sig & exporter bytes
├── main.py                  # Aplikasi CLI lokal & Menu Interaktif [0-7]
├── jalankan.bat             # Peluncur cepat CLI untuk Windows
├── test_simulation.py       # 25 suite pengujian otomatis (pytest & simulasi visual)
├── vercel.json              # Routing Vercel (/api/* -> api/index.py, static public/)
├── requirements.txt         # Dependensi ringan untuk Vercel Serverless
├── requirements-dev.txt     # Dependensi lengkap untuk CLI lokal, uvicorn & pytest
└── .env.example             # Template konfigurasi environment (tanpa rahasia asli)
```

---

## Instalasi & Menjalankan Secara Lokal

### 1. Siapkan Virtual Environment & Dependensi

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements-dev.txt
copy .env.example .env
```

Isi `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID` di file `.env` Anda.

### 2. Menjalankan Aplikasi CLI Lokal

```powershell
# Membuka Menu Interaktif [1-7] (atau klik ganda jalankan.bat di Windows)
.\.venv\Scripts\python.exe main.py

# Perintah langsung CLI:
.\.venv\Scripts\python.exe main.py --schedule
.\.venv\Scripts\python.exe main.py --schedule --all
.\.venv\Scripts\python.exe main.py --manual --bundle cpi --dry-run
.\.venv\Scripts\python.exe main.py --radar --include-medium
.\.venv\Scripts\python.exe main.py --test-telegram
```

### 3. Menjalankan Web Dashboard Secara Lokal (`uvicorn`)

```powershell
.\.venv\Scripts\uvicorn.exe api.index:app --reload --port 8000
```

Lalu buka `http://127.0.0.1:8000` di browser.

### 4. Menjalankan Pengujian Otomatis (`pytest`)

```powershell
.\.venv\Scripts\pytest.exe -v test_simulation.py
```

---

## Deployment ke Vercel

Proyek ini sudah dikonfigurasi untuk **Vercel Python Serverless + Static Hosting** (`vercel.json` + `api/index.py` + `public/` + `requirements.txt`):

- Ketika variabel lingkungan `VERCEL=1` aktif (otomatis di Vercel), seluruh cache disk dialihkan ke `/tmp/xauusd_cache/` dengan cadangan cache in-memory sehingga tidak pernah terkena `OSError: Read-only file system`.
- Impor repositori GitHub (`https://github.com/Frhn9393/News_analys`) di Vercel Workspace dengan **Framework Preset: Other** dan **Root Directory: `./`**.

### Environment Variables Wajib / Disarankan di Vercel

Tambahkan variabel berikut di **Vercel Project Settings &rarr; Environment Variables**:

| Nama Variabel | Contoh / Nilai | Keterangan |
| :--- | :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | `123456789:ABC...` | Token dari `@BotFather` (wajib untuk kirim Telegram) |
| `TELEGRAM_CHAT_ID` | `123456789` | Chat ID tujuan alert Telegram |
| `TELEGRAM_ENABLED` | `true` | Aktifkan pengiriman alert Telegram |
| `APP_ACCESS_PIN` | `pin-rahasia-anda` | **Sangat disarankan:** melindungi `POST /api/notify/telegram` dari spam publik |
| `CALENDAR_PROVIDER` | `biquote` | Provider gratis default (dengan cross-enrichment ForexFactory) |
| `MACRO_MULTIPLIER` | `1.0` | Pengali makro default (`0.5` s/d `2.0`) |
| `MARKET_REGIME` | `NORMAL` | Regime default (`NORMAL` / `HAWKISH_FED` / `DOVISH_FED` / `GEOPOLITICAL_RISK` / `THIN_LIQUIDITY`) |

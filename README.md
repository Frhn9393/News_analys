# Sistem Analisis Berita Ekonomi XAUUSD (Gold)

Sistem analisis berita ekonomi semi-otomatis untuk **XAUUSD (Gold)** berbasis Python 3.10+, dilengkapi mesin skor kuantitatif `decimal.Decimal` presisi penuh, **Workstation 4 Pilar Dark-Mode (FastAPI + Vercel Serverless)**, antarmuka CLI lokal kontras tinggi, **otomasi Telegram permanen via GitHub Actions**, dan **Radar Berita Non-USD**.

---

## Fitur Utama

1. **Mesin Z-Score `Decimal` Presisi Penuh (Tanpa Float):**
   - Konvensi Hawkishness: `(+)` = Hawkish USD / Bearish XAUUSD (`SELL`), `(-)` = Dovish USD / Bullish XAUUSD (`BUY`).
   - 9 paket rilis resmi AS & 19 indikator terdaftar (CPI, PPI, PCE termasuk `CORE_PCE_YOY` & `HEADLINE_PCE_YOY`, NFP, Unemployment Rate, AHE, Initial Jobless Claims, Retail Sales, GDP, ISM Mfg & Services PMI).
   - Normalisasi bobot dinamis tanpa dilusi, pengaman typo batas wajar lintas-lokal (`0.3%`, `0,3%`, `-0,2%`, `250K`, `250,000`, `1.2M`, `0.0%`), dan winsorization cap `±5.00`.
2. **Workstation 4 Pilar & Peta Ambang Pra-Rilis:**
   - 4 Pilar Makro (`Tenaga Kerja`, `Inflasi Konsumen`, `Inflasi The Fed`, `Pertumbuhan & Konsumsi`) lengkap dengan **Tahap 1: Data Pendukung Pra-Rilis** (auto-hint ADP & hasil CPI/PPI 30 hari terakhir dari Jurnal).
   - **Peta Ambang Pra-Rilis** 3-zona exact-Decimal (**BUY XAUUSD** | **ZONA NETRAL / SKIP** | **SELL XAUUSD** + level **KUAT**) serta deteksi **`HIGH CONFLUENCE`** vs **`MAXIMUM SURPRISE`**.
3. **Filter Konflik 3-Tingkat, Panduan Pasca-15 Menit & 5 Regime Makro:**
   - Konflik Keras 1 (utama vs utama), Konflik Keras 2 (minor ekstrem), Konflik Keras 3 (revisi ekstrem `NFP` / `Retail Sales` koefisien `0.25`), dan Konflik Lintas-Paket (`[SERENTAK]`).
   - Setiap sinyal `KONFLIK / CAMPURAN (TUNGGU 15 MENIT)` menyertakan panduan pasca-15 menit (pullback FVG dengan 50% risiko jika 4/4 checklist searah Skor Akhir).
   - 5 regime (`NORMAL`, `HAWKISH_FED`, `DOVISH_FED`, `GEOPOLITICAL_RISK`, `THIN_LIQUIDITY`) dengan deteksi otomatis `Bank Holiday` dan guardrail pengali defensif.
4. **Otomasi Notifikasi Telegram Permanen (100% Free Tier — GitHub Actions → Vercel):**
   - **Morning Briefing (`07:00 WIB`, Sen–Jum):** Agenda USD Tier-1 & FOMC/Fed hari ini + ringkasan Peta Ambang Pra-Rilis + peringatan Libur Bank + Radar Non-USD berdampak tinggi.
   - **News Watcher (`setiap 15 menit`, Sen–Jum):** Pengingat pra-rilis **T-30m** (numerik & kualitatif FOMC/Fed) dan **Auto-Scoring T+0** begitu angka Aktual rilis (mendukung rilis `[SERENTAK]`), dengan deduplikasi stateless melalui cache GitHub Actions (`actions/cache@v4`) + fallback `/tmp`.
   - Tidak menggunakan sub-daily cron di `vercel.json` sehingga 100% kompatibel dengan paket **Vercel Hobby**.
5. **Radar Berita Non-USD (Read-Only):**
   - Pemantauan berita `EUR`, `GBP`, `JPY`, `CNY`, `AUD`, `CAD`, `CHF` lengkap dengan `Pair Terdampak` dan `Efek ke XAUUSD`.
6. **Jurnal Kalibrasi 19 Kolom (`utf-8-sig`) & Mode Latihan (`dry_run`):**
   - Lokal: tersimpan otomatis ke `logs/news_journal.csv`.
   - Web/Vercel: tersimpan di `localStorage` browser dengan edit inline 5 kolom pasca-berita + Ekspor/Impor CSV.

---

## Struktur Proyek

```text
.
├── .github/workflows/
│   ├── telegram-morning-briefing.yml  # Jadwal 07:00 WIB Sen–Jum (00:00 UTC)
│   └── telegram-news-watcher.yml      # Watcher setiap 15 menit Sen–Jum + cache dedup
├── api/
│   └── index.py                       # Entrypoint FastAPI (Web + /api/cron/*)
├── public/
│   ├── index.html                     # Dashboard Web Dark-Mode (4 Pilar, 4 Tab)
│   ├── styles.css                     # Palet Deep Obsidian + multi-aksen pilar
│   └── app.js                         # Kalkulator, Peta Ambang, Telegram UX & Jurnal
├── config.py                          # Konstanta Decimal, 4 pilar, 19 indikator, 5 regime
├── models.py                          # Dataclasses & Enums bertipe ketat
├── utils.py                           # Parser Decimal lintas-lokal, TZ WIB/ET, sensor rahasia
├── data_fetcher.py                    # Biquote + ForexFactory cross-enrichment, Radar Non-USD
├── scoring_engine.py                  # Z-Score Decimal, Ambang Pra-Rilis, Confluence, Konflik
├── notifier.py                        # Dashboard Rich + formatter HTML Telegram (manual & auto)
├── logger.py                          # Jurnal 19 kolom CSV utf-8-sig & exporter bytes
├── main.py                            # Aplikasi CLI lokal & Menu Interaktif [0-7]
├── jalankan.bat                       # Peluncur cepat CLI untuk Windows
├── test_simulation.py                 # Suite pengujian otomatis lengkap (pytest)
├── vercel.json                        # Rewrite /api/* -> api/index.py (tanpa sub-daily cron)
├── requirements.txt                   # Dependensi ringan untuk Vercel Serverless
├── requirements-dev.txt               # Dependensi lokal, uvicorn & pytest
└── .env.example                       # Template environment variables (tanpa rahasia asli)
```

---

## Menjalankan Secara Lokal

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements-dev.txt
copy .env.example .env

# CLI Interaktif (atau klik ganda jalankan.bat)
.\.venv\Scripts\python.exe main.py

# Web Dashboard Lokal
.\.venv\Scripts\uvicorn.exe api.index:app --reload --port 8000

# Pengujian Otomatis
.\.venv\Scripts\pytest.exe -v test_simulation.py
```

---

## Setup Otomasi Telegram Permanen (Vercel + GitHub Actions)

### 1. Environment Variables di Vercel
Buka **Vercel Dashboard → Project `news-analys` → Settings → Environment Variables**, tambahkan 4 variabel berikut (tipe **Sensitive** untuk rahasia), lalu **Redeploy**:

| Variabel Vercel | Keterangan |
| :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | Token bot dari `@BotFather` |
| `TELEGRAM_CHAT_ID` | Chat ID Telegram tujuan notifikasi |
| `APP_ACCESS_PIN` | PIN rahasia untuk tombol **Kirim ke Telegram** / **Tes Telegram** di Web UI |
| `CRON_SECRET` | String acak panjang untuk mengamankan endpoint `/api/cron/*` |

*(Opsional default yang sudah terpasang: `CALENDAR_PROVIDER=biquote`, `MACRO_MULTIPLIER=1.0`, `MARKET_REGIME=NORMAL`, `TELEGRAM_ENABLED=true`, `WEB_APP_URL=https://news-analys.vercel.app`.)*

### 2. Repository Secrets di GitHub Actions
Buka **GitHub Repo `Frhn9393/News_analys` → Settings → Secrets and variables → Actions → New repository secret**, lalu tambahkan secret berikut:

| Secret GitHub | Wajib? | Nilai |
| :--- | :---: | :--- |
| `CRON_SECRET` | **Wajib** | **Harus persis sama** dengan `CRON_SECRET` di Vercel |
| `VERCEL_APP_URL` | Opsional | Default otomatis `https://news-analys.vercel.app` (isi hanya jika domain berubah) |

### 3. Uji Coba Manual 1-Klik
Setelah kedua sisi di atas diisi:
1. Buka tab **Actions** di GitHub (`https://github.com/Frhn9393/News_analys/actions`).
2. Pilih **Telegram Morning Briefing (07:00 WIB)** atau **Telegram News Watcher (Setiap 15 Menit)** → **Run workflow** (tersedia opsi `dry_run` untuk latihan tanpa mengirim pesan).
3. Setelah terverifikasi, kedua workflow akan berjalan otomatis setiap Senin–Jumat untuk seluruh minggu trading mendatang.

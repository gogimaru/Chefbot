# 🍳 Smart Kitchen Assistant

Aplikasi **agentic AI** asisten dapur berbahasa Indonesia: membuat **satu resep** sesuai porsi, budget (Rupiah),
isi pantry, waktu, tingkat kesulitan, preferensi diet, target kalori, alergi, dan keterbatasan memasak — lengkap dengan
nutrisi, rincian biaya, catatan food safety, dan daftar belanja.

- **Python 3.11**, **LangChain** + **LangGraph** (StateGraph + subgraph)
- **LLM:** Groq `openai/gpt-oss-120b` (bisa diganti lewat `.env`) dengan output terstruktur Pydantic
- **UI:** Streamlit (multi-halaman, multi-user)
- **Database & Auth:** Supabase (PostgreSQL + Row Level Security + Supabase Auth)
- **Semua layanan memakai free tier.** Dijalankan lokal.

---

## 1. Fitur utama

Menu di sidebar: **Profil, Generate Resep, Pantry, Shopping List, Riwayat Resep**. Asisten Dapur berupa
tombol bulat 💬 di kanan bawah setiap halaman.

| Menu | Isi |
|---|---|
| 🥫 Pantry | Tambah bahan dalam satu baris (kategori otomatis), peringatan kedaluwarsa & **kekurangan stok**, daftar per kategori berbentuk tabel (tab kategori tetap setelah tambah/hapus) |
| 🍳 Generate Resep | Default **hanya dari pantry** (budget muncul saat memilih *Boleh belanja*), porsi, waktu, masakan, target kalori, kesulitan, preferensi diet, catatan. Hasil: tombol **✅ Konfirmasi menu** & **🔄 Generate ulang**, tab Bahan (tombol 🔁 ganti bahan per baris), Langkah, Belanja (daftar + harga), Nutrisi, Keamanan pangan |
| 🛒 Shopping List | Dikelompokkan per kategori; **jumlah & harga bisa diubah langsung** di tabel (harga ikut menyesuaikan jumlah); centang ⬜ = langsung sudah dibeli, harga di baris itu diingat; 🗑️ hapus; pindahkan yang sudah dibeli ke pantry |
| 📚 Riwayat Resep | Menu yang sudah dikonfirmasi; tombol ☆/⭐ **favorit** (dipin di atas), lihat, masak ulang, hapus (dengan konfirmasi) |
| 💬 Asisten Dapur | Tombol bulat melayang di kanan bawah; diklik → panel chat menutupi sisi kanan layar (halaman tetap terlihat di kiri). Perintah bebas (Indonesia/Inggris), riwayat chat tersimpan, jawaban muncul kata per kata |
| 👤 Profil | Tampilan seperti Pantry: tambah batasan dalam satu baris (pilih atau ketik sendiri), tab **Alergi** (alergi & pantangan) / **Limitasi** (keterbatasan memasak) berbentuk tabel (+ apa yang dihindari, 🗑️ hapus), akun & logout dengan konfirmasi |

**Refresh halaman** tidak mengeluarkan Anda: tetap login, di menu & tab yang sama (mis. Pantry → Karbohidrat),
dan resep terakhir di Generate Resep tetap tampil. Ini berlaku selama server Streamlit masih berjalan; setelah
`streamlit run` dijalankan ulang, login sekali lagi.

**Hasil Generate Resep tersimpan otomatis** (tabel `generated_recipes`, 20 terakhir) walaupun belum
dikonfirmasi: tetap ada setelah logout, refresh, atau server dijalankan ulang, dan dibaca Asisten Dapur sebagai
"resep aktif" (mis. *"berapa kalori resep tadi?"*, *"konfirmasi menu ini"*, *"resep apa saja yang sudah aku buat?"*).

**Resep mengikuti isi pantry terbaru:** resep yang **belum dikonfirmasi** dicocokkan ulang dengan pantry setiap kali
isi pantry berubah (bahan dibeli, dipakai, dihapus) atau resep dibuka lagi dari database — status bahan, tab Belanja,
biaya, dan item yang nanti masuk shopping list dihitung ulang (resepnya sendiri tidak berubah, tanpa AI). Resep yang
**sudah dikonfirmasi** ditampilkan apa adanya, karena stok pantry-nya sudah dipakai.

**✅ Konfirmasi menu** sekali klik: simpan ke riwayat + kurangi stok pantry (bahan masak) + masukkan bahan yang
perlu dibeli ke shopping list.

**Kemasan beli yang wajar:** kebutuhan belanja dibulatkan ke kemasan yang biasa dijual (kolom `kemasan_beli` &
`nama_kemasan` di `data/harga_bahan.csv`, mis. ayam ½ kg, bayam 1 ikat, cabai 100 g, kecap 200 ml, minyak 1 liter);
biaya belanja = harga kemasan itu. Bahan di luar CSV memakai kemasan default per kategori.

**Harga beli Anda:** ubah harga di baris shopping list bila berbeda, lalu centang ⬜ saat sudah dibeli. Harga di
baris itu disimpan (tabel `user_prices`) dan dipakai **lebih dulu** saat menghitung biaya resep berikutnya
(semua harga pribadi dimuat sekaligus dalam satu permintaan).

Semua angka memakai pemisah ribuan koma, mis. **Rp100,000**. Input budget menerima `90000`, `90.000`, atau `90rb`.

### Lima tool agent (`tools/`, satu file per tool) + rantai fallback

Setiap tool mencoba sumber pertama; bila gagal (error, kuota habis, data tidak ditemukan) otomatis pindah
ke sumber berikutnya. "Web search" = Firecrawl (mode keyless, tanpa API key). "LLM" = Groq model utama,
lalu model cadangan bila model utama gagal/kena rate limit.

| Tool | Rantai sumber (kiri → kanan) |
|---|---|
| `recipe_generator` | Referensi: **TheMealDB** → **web search** → tanpa referensi · Penyusun: **LLM utama** → **LLM cadangan** → resep TheMealDB dikonversi |
| `nutritionist` | **USDA FoodData Central** (DEMO_KEY) → **wger** → **web search + LLM** → **estimasi LLM** → data lokal per kategori |
| `budget_planner` | **Harga beli Anda** → CSV lokal → **price_cache** Supabase → **web search Firecrawl + LLM** → **estimasi LLM** (label "estimasi") → estimasi kasar lokal |
| `pantry` | Kategori: kamus lokal → **LLM** → aturan kata kunci |
| `food_safety` | **LLM** → aturan lokal (alergen, risiko & kombinasi bahan, cara simpan, higiene) |

Tambahan pengaman:
- **Retry + exponential backoff** (`utils/retry.py`) untuk gangguan sementara (timeout, 5xx).
- API yang kena batas kuota (429/403) **didinginkan** sementara (USDA 1 jam, Firecrawl 30 menit, wger 10 menit)
  sehingga aplikasi langsung memakai fallback tanpa membuang waktu menunggu.
- Bila `FIRECRAWL_API_KEY` diisi tetapi ditolak, aplikasi **otomatis kembali ke mode keyless**.

---

### 🤖 Asisten Dapur (chatbot perintah)

Ketik perintah seperti berbicara biasa, misalnya:

| Perintah | Yang terjadi |
|---|---|
| `remove the onion from shopping list` | "onion" dicocokkan ke **bawang bombay** → minta konfirmasi → dihapus setelah **Ya** |
| `hapus bawang dari shopping list` | Bila ada bawang merah & bawang bombay, asisten **bertanya** yang mana |
| `tambah 1 kg ayam dan 10 butir telur ke shopping list` | Dua item ditambah (1 kg → 1000 g); item yang sama digabung |
| `tandai telur sudah dibeli`, `pindahkan yang sudah dibeli ke pantry` | Centang item / pindah ke pantry (dengan konfirmasi) |
| `garam hampir habis`, `apa yang hampir kedaluwarsa?` | Ubah status bumbu / tampilkan peringatan pantry |
| `saya alergi udang dan gak punya oven` | Profil diperbarui (alergi seafood, keterbatasan "Tidak punya oven") |
| `buatkan resep 2 porsi budget 40 ribu maksimal 30 menit` | Menjalankan graph resep lengkap; hasil terbuka juga di menu Generate Resep |
| `ganti bawang merah dengan yang lebih murah`, `kurangi stoknya` | Subgraph substitusi / kurangi stok pantry |
| `berapa kalori resep tadi?`, `bahan apa yang perlu dibeli?` | Dijawab dari ringkasan resep aktif yang selalu dikirim ke model |
| `aku masak ini`, `konfirmasi menu` | Sama dengan tombol ✅ Konfirmasi menu (dengan konfirmasi Ya/Batal) |
| `resep apa saja yang sudah aku buat?`, `pakai resep sup tadi` | Daftar hasil generate yang tersimpan / jadikan salah satunya resep aktif |

- **Konfirmasi:** semua aksi yang menghapus atau memindahkan data (hapus, kosongkan, pindah ke pantry,
  kurangi stok, konfirmasi menu) **tidak langsung dijalankan**. Asisten menampilkan tombol **Ya/Batal** (atau ketik `ya`/`batal`).
  Pesan baru yang bukan jawaban konfirmasi otomatis membatalkan aksi yang menunggu.
- **Cara kerja:** agent LangChain `create_agent` + middleware (`agents/chat_agent.py`); LLM Groq memilih tool
  dari `tools/kitchen_actions.py` (maks. 5 putaran tool per pesan); model melihat 6 giliran terakhir.
- **Riwayat tersimpan permanen:** percakapan (30 giliran terakhir) dan konfirmasi yang belum dijawab tetap ada
  setelah aplikasi ditutup atau logout, disimpan di Supabase per pengguna (RLS). Tombol **🧹 Hapus percakapan**
  menghapusnya.
- **Jawaban muncul kata per kata** saat asisten mengetik.
- **Fallback:** model utama → model cadangan → **mode tanpa AI** (parser aturan) yang tetap memahami perintah
  dasar: tambah/hapus/tandai/lihat shopping list dan hapus/lihat pantry, dalam Bahasa Indonesia dan Inggris.

---

## 2. API key — hanya yang pasti didapat seketika

Tidak ada API key yang dikirim lewat email atau perlu menunggu persetujuan.

| Layanan | Perlu key? | Cara mendapatkan |
|---|---|---|
| **Groq** (LLM) | ✅ Wajib | Key aktif seketika di dashboard (lihat 2a) |
| **Supabase** (database & login) | ✅ Wajib | Publishable key tampil seketika di dashboard (lihat bagian 3) |
| **Firecrawl** (web search & harga) | ⚪ Opsional | Tanpa key = mode keyless. Key akun tampil seketika di dashboard |
| **USDA FoodData Central** (nutrisi) | ❌ Tidak | Memakai kunci publik bawaan `DEMO_KEY` |
| **wger** (nutrisi cadangan) | ❌ Tidak | Endpoint publik |
| **TheMealDB** (referensi resep) | ❌ Tidak | Kunci uji publik `1` |

### a. Groq (LLM) — wajib
1. Buka <https://console.groq.com> → login (Google/GitHub/email, gratis, tanpa kartu kredit).
2. Menu **API Keys** → **Create API Key** → key (`gsk_...`) langsung tampil → salin ke `GROQ_API_KEY`.
3. `GROQ_MODEL` (default `openai/gpt-oss-120b`) dan `GROQ_FALLBACK_MODEL` (default `openai/gpt-oss-20b`)
   bisa diganti. Batas free tier dihitung per model, jadi model cadangan tetap bisa dipakai saat model utama
   kena rate limit. Batas akun Anda terlihat di console Groq (**Settings → Limits**).

### b. Firecrawl — opsional
- **Tanpa key (default):** aplikasi memanggil `POST /v2/search` dan `/v2/scrape` tanpa header Authorization
  (mode keyless, gratis, dibatasi per IP per hari). Tidak perlu daftar.
- **Dengan key:** daftar di <https://www.firecrawl.dev>, buka **API Keys**, salin key ke `FIRECRAWL_API_KEY`
  untuk kuota akun sendiri.
- Hemat kuota: harga disimpan di tabel `price_cache` selama 7 hari, pencarian harga dibatasi
  `FIRECRAWL_MAX_LOOKUPS` per generate, web search nutrisi maksimal 3 bahan per resep.

### c. USDA, wger, TheMealDB
Tidak perlu diisi apa pun. `DEMO_KEY` USDA punya kuota kecil per IP. Hasil lookup di-cache 90 hari
(`data/cache/usda_nutrisi.json`); bila kuota habis, nutrisi otomatis diambil dari wger → web search → LLM.

---

## 3. Setup Supabase (gratis)

1. Buat akun di <https://supabase.com> → **New project** (pilih region terdekat, mis. Singapore).
2. **Project Settings → API Keys**: salin **Project URL** ke `SUPABASE_URL` dan **Publishable key**
   (`sb_publishable_...`) ke `SUPABASE_PUBLISHABLE_KEY`. Bila belum ada, klik **Create new API keys** — key
   langsung dibuat. Supabase menghentikan kunci lama `anon`/`service_role` pada akhir 2026, jadi gunakan
   publishable key. ⚠️ Jangan pernah memakai **secret key** (`sb_secret_...`) atau `service_role`; aplikasi
   akan menolaknya.
3. **SQL Editor → New query** → tempel seluruh isi `database/schema.sql` → **Run**.
   Ini membuat tabel `user_profile`, `pantry`, `shopping_list`, `recipe_history`, `price_cache`,
   `chat_checkpoints`, `chat_checkpoint_writes` (riwayat Asisten Dapur), `user_prices` (harga beli Anda),
   `generated_recipes` (hasil Generate Resep, juga yang belum dikonfirmasi),
   constraint satuan (`g`/`ml`/`pcs`), constraint kategori pantry, serta **RLS + semua policy**
   (setiap pengguna hanya bisa SELECT/INSERT/UPDATE/DELETE barisnya sendiri; `price_cache` adalah tabel bersama).
4. **Matikan konfirmasi email:** **Authentication → Sign In / Providers → Email** → nonaktifkan
   **Confirm email** → **Save**. Dengan begitu pengguna langsung bisa login setelah daftar.
5. **URL aplikasi:** **Authentication → URL Configuration** → isi **Site URL** dengan `http://localhost:8501`
   dan tambahkan `http://localhost:8501/**` ke **Redirect URLs**.
6. **Template email reset password** (untuk menu Lupa password): **Authentication → Emails → Templates →
   Reset Password**, ganti isinya menjadi:

   ```html
   <h2>Reset Password Smart Kitchen</h2>
   <p>Kode reset Anda: <strong>{{ .Token }}</strong></p>
   <p>Atau klik tautan berikut:
     <a href="{{ .SiteURL }}/?token_hash={{ .TokenHash }}&type=recovery">Buat password baru</a>
   </p>
   ```

   Pengguna bisa memasukkan **kode 6 digit** di tab "Masukkan kode & password baru", atau mengklik
   tautan (aplikasi membaca `token_hash` dari URL lalu menampilkan form password baru).

   > ⚠️ Layanan email bawaan Supabase hanya untuk uji coba: email hanya terkirim ke alamat anggota tim
   > organisasi Supabase Anda dan jumlahnya sangat dibatasi per jam. Agar email reset bisa terkirim ke
   > pengguna lain, aktifkan **Custom SMTP** (Authentication → Emails → SMTP Settings) memakai penyedia
   > SMTP gratis, misalnya Brevo atau Resend.

---

## 4. Menjalankan aplikasi

```bash
cd smart_kitchen
python3.11 -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # lalu isi semua key
streamlit run app.py
```

Buka <http://localhost:8501> → **Daftar** → isi **Profil** (alergi & keterbatasan memasak) → isi **Pantry** → **Generate Resep**.

> Memperbarui dari versi lama? Salin file baru ke folder yang sama (file `.env` Anda tidak ikut tertimpa),
> jalankan `pip install -U -r requirements.txt` karena versi minimum LangChain/LangGraph naik, lalu jalankan
> ulang seluruh `database/schema.sql` di SQL Editor (aman dijalankan ulang; data lama tidak terhapus) agar
> tabel & kolom baru dibuat (riwayat chat, harga beli Anda, kemasan belanja, keterbatasan memasak, resep favorit,
> hasil generate). File `ui/pages/asisten.py` dan `ui/pages/harga_bahan.py` tidak dipakai lagi; hapus bila masih ada.

---

## 5. Arsitektur LangChain & LangGraph

### Ringkasan fitur yang dipakai

| Bagian | Fitur LangChain / LangGraph | Fungsinya di aplikasi |
|---|---|---|
| Prompt (`utils/prompts.py`) | `ChatPromptTemplate` | Prompt sistem + variabel terisi otomatis, tidak ada string yang dirakit manual |
| Output terstruktur (`services/llm.py`) | LCEL `prompt \| llm.with_structured_output(...)` | Resep, nutrisi, harga, food safety langsung jadi objek Pydantic |
| Cadangan output | `PydanticOutputParser` + JSON mode (`llm.bind(response_format=...)`) | Bila tool calling gagal, model diminta JSON lalu diparse |
| Retry & model cadangan LLM | `.with_retry(...)`, `.with_fallbacks([...])` | 429/5xx diulang; model utama → model cadangan |
| 5 tool agent (`tools/`) | `@tool` | Tool dengan skema argumen otomatis |
| Graph resep, ganti bahan, masak ulang (`agents/`) | `StateGraph`, conditional edges, loop retry | Alur bercabang (mode pantry, retry budget/kalori) |
| Objek per pengguna | `context_schema` + `Runtime` | Client Supabase & toolkit masuk lewat context, bukan state |
| Gangguan sementara di node | `RetryPolicy` | Node LLM/API diulang sekali bila timeout/429 |
| Progres di layar | custom stream (`stream_writer`, `stream_mode="custom"`) | Teks "✅ Membuat resep — …" di `st.status` |
| Chatbot (`agents/chat_agent.py`) | `create_agent` | Loop model → tool → model |
| Konfirmasi hapus | `HumanInTheLoopMiddleware` (per_call) + `Command(resume=...)` | Graph berhenti, lanjut setelah **Ya/Batal** |
| Riwayat chat permanen | checkpointer (`BaseCheckpointSaver` → `SupabaseCheckpointSaver`), satu thread per pengguna, `durability="exit"` | Percakapan & konfirmasi tertunda tetap ada setelah aplikasi ditutup |
| Jawaban kata per kata | `stream_mode="messages"` | Token dari node `model` langsung tampil di layar |
| Batas riwayat tersimpan | middleware `before_agent` + `RemoveMessage` | Checkpoint hanya menyimpan 30 giliran terakhir |
| Model cadangan chatbot | `ModelFallbackMiddleware`, `ModelRetryMiddleware` | Model utama → cadangan → mode tanpa AI |
| Batas langkah | `ModelCallLimitMiddleware` | Maksimal 5 putaran tool per pesan |
| Prompt dinamis | `dynamic_prompt` | Tanggal hari ini + resep aktif disisipkan tiap giliran |
| Error tool | `ToolErrorMiddleware` | Error tool dikirim ke model sebagai pesan, bukan crash |
| Riwayat yang dikirim ke model | `wrap_model_call` + `trim_messages` | Hanya 6 giliran terakhir yang dikirim ke model |
| Akses tool ke sesi | `ToolRuntime` | Tool chatbot membaca client/user/resep aktif tanpa terlihat oleh LLM |

Yang tetap Python biasa (LangChain tidak punya padanan yang lebih baik): klien REST API (TheMealDB, USDA, wger,
Firecrawl), Supabase (auth & repository), Streamlit, konversi satuan, aturan
validasi resep, dan parser perintah mode tanpa AI.

### Graph utama (`agents/graph.py`)

```
START → load_profile → parse_input → cek_pantry → generate_resep → nutrisi
           ├─[mode belanja]─→ budget ─────────→ evaluasi
           └─[mode pantry]── (lewati budget) ─→ evaluasi
evaluasi ─[biaya > budget ATAU kalori di luar ±10%, retry < 2]→ generate_resep   (loop)
         ─[mode pantry]→ nilai_pantry → food_safety
         ─[lainnya]────────────────────→ food_safety
food_safety → shopping_list → END
```

- State: `KitchenState` (TypedDict); runtime context: `PipelineContext` (toolkit, client Supabase, user_id)
  di `agents/state.py`. Node menerima `(state, runtime)` dan memakai `runtime.context`.
- Loop retry gabungan (budget + kalori) **maksimal 2 kali**; setelah itu peringatan ditampilkan.
- Node yang memanggil LLM/API punya `RetryPolicy(max_attempts=2)` untuk gangguan sementara.
- Validasi resep (waktu maksimal, kesulitan, diet, keterbatasan memasak, alergi, pantangan, aturan mode pantry)
  dilakukan di `recipe_generator`; pelanggaran memicu satu kali koreksi LLM.
- "Masak ulang" dari riwayat memakai graph kecil `build_refresh_graph()`:
  `cek_pantry_refresh → (budget | nilai_pantry) → shopping_list`.

### Subgraph "ganti satu bahan" (`agents/substitution.py`)

```
START → sub_kandidat → sub_evaluasi → sub_terapkan ─[gagal]→ END
                                          └─[ok]→ nutrisi → (budget | nilai_pantry) → sub_cek → food_safety → shopping_list → END
```

- `sub_kandidat`: LLM mengusulkan kandidat sesuai alasan (lebih murah / food safety / nutrisi) dan profil;
  kandidat difilter deterministik (alergen, pantangan, diet, ketersediaan pantry pada mode pantry).
- `sub_evaluasi`: tiap kandidat dinilai biaya (CSV/cache/estimasi), nutrisi (USDA/lokal), risiko, dan status pantry.
- `sub_terapkan`: hanya bahan target dan penyebutannya di langkah yang diganti; bagian lain resep tetap.

### Chatbot Asisten Dapur (`agents/chat_agent.py`)

- Agent dibuat dengan `create_agent` + 6 tool (`tools/kitchen_actions.py`).
- System prompt (`dynamic_prompt`) setiap giliran berisi ringkasan **resep aktif** (hasil Generate Resep terakhir:
  nama, porsi, bahan, kalori, biaya belanja, status konfirmasi), jadi model langsung tahu resep yang sedang dibuka.
- Tampilan: `ui/chat_panel.py` (`st.fragment`); mengetik di panel hanya menjalankan ulang panel. Setelah asisten
  memakai tool, seluruh halaman dijalankan ulang agar halaman di belakang panel ikut diperbarui.
- Tool chatbot dijalankan `ToolNode` LangGraph di thread terpisah yang tidak bisa mengakses `st.session_state`.
  Karena itu resep aktif diberikan ke tool sebagai salinan biasa (`ActiveRecipe` di `ui/chat_panel.py`);
  perubahan dari tool (resep baru, ganti bahan, konfirmasi) disimpan ke sesi & database oleh thread utama
  setelah giliran selesai.
- Aksi hapus/kosongkan/pindah ke pantry/kurangi stok/konfirmasi menu dijaga `HumanInTheLoopMiddleware`: graph berhenti
  (interrupt), UI menampilkan **Ya/Batal**, lalu graph dilanjutkan (`Command(resume=...)`). Bila item tidak
  ditemukan atau ambigu, tidak ada konfirmasi; asisten langsung bertanya.
- Setelah **Ya/Batal**, giliran ditutup dengan hasil aksinya tanpa memanggil LLM lagi.
- Mode tanpa AI: `RuleBasedChatModel` (chat model LangChain buatan sendiri, berbasis regex) dipakai sebagai
  model cadangan terakhir, jadi perintah umum dan konfirmasinya tetap berjalan tanpa Groq.
- Riwayat: satu thread LangGraph per pengguna (`asisten-<user_id>`), disimpan oleh `SupabaseCheckpointSaver`
  (`database/chat_checkpointer.py`). Saver ini memakai client Supabase pengguna yang login, jadi RLS tetap
  berlaku. `PostgresSaver` resmi tidak dipakai karena butuh password database yang melewati RLS. Hanya
  checkpoint terbaru (+ induknya) yang disimpan. Bila tabelnya belum ada, aplikasi memakai `InMemorySaver`
  (riwayat hanya selama aplikasi berjalan) dan menampilkan pemberitahuan.
- Graph resep/ganti bahan di-compile dengan `checkpointer=False`, jadi saat dipanggil dari chatbot graph itu
  tidak ikut menulis checkpoint.

---

## 6. Aturan data penting

- **Satuan universal hanya `g`, `ml`, `pcs`** — di pantry (bahan masak), shopping list, CSV harga, dan resep.
  LLM wajib mengonversi takaran rumah tangga (sdm, sdt, gelas, siung, ikat); ukuran rumah tangga
  ditampilkan di dalam kurung, mis. `15 ml (1 sdm)`. Logika konversi & perbandingan ada di `utils/units.py`.
- **Kategori pantry:** `protein`, `sayur_buah`, `karbohidrat` (bahan masak: jumlah + satuan + tanggal
  kedaluwarsa, dikurangi otomatis) dan `bumbu_rempah`, `pelengkap_saus` (bumbu: status
  `ada`/`hampir habis`/`habis`, diubah manual).
- **Mode "Hanya dari pantry" (default):** input budget disembunyikan, node budget dilewati, hanya bahan masak
  berstok cukup + bumbu berstatus ada/hampir habis yang boleh dipakai, dan tidak ada yang perlu dibeli.
- **Budget** dibandingkan dengan **biaya belanja**: bahan yang belum ada/kurang di pantry, dibulatkan ke kemasan beli.
- **Keterbatasan memasak** di profil (mis. "Tidak punya oven", "Tidak bisa membakar / memanggang") dikirim ke LLM
  dan dicek ulang: resep yang memakai alat/teknik itu dikoreksi.
- `data/harga_bahan.csv` berisi ±135 harga **perkiraan** pasar Indonesia (Desember 2026) + kemasan beli. Harga yang
  Anda isi saat menandai belanjaan "sudah dibeli" otomatis menggantikan harga CSV untuk akun Anda.
- `data/ingredient_map.csv` adalah kamus sinonim Indonesia–Inggris + kategori + berat per pcs + densitas + alergen.

---

## 7. Struktur folder

```
smart_kitchen/
├── app.py                      # entry point Streamlit + navigasi & gerbang login
├── agents/
│   ├── graph.py                # StateGraph utama + graph "masak ulang" + runner (custom stream progres)
│   ├── state.py                # KitchenState (TypedDict) + PipelineContext (runtime context)
│   ├── nodes.py                # node: load_profile … shopping_list, evaluasi, router
│   ├── substitution.py         # subgraph ganti satu bahan
│   ├── chat_agent.py           # chatbot: create_agent + middleware (konfirmasi, fallback, batas langkah)
│   └── schemas.py              # model Pydantic (resep, nutrisi, biaya, food safety, dll.)
├── tools/                      # 5 tool LangChain (@tool)
│   ├── recipe_generator.py
│   ├── nutritionist.py
│   ├── budget_planner.py
│   ├── pantry.py
│   ├── food_safety.py
│   └── kitchen_actions.py      # 6 tool chatbot (@tool + ToolRuntime): shopping list, pantry, profil, resep, harga
├── services/
│   ├── llm.py                  # ChatGroq + rantai LCEL: structured output → JSON mode, retry, model cadangan
│   ├── api_clients.py          # TheMealDB, USDA (DEMO_KEY), wger (+ klien Open Food Facts/openFDA, tidak dipakai UI)
│   ├── firecrawl_client.py     # Firecrawl search/scrape (keyless/API key) + helper web search
│   └── auth.py                 # Supabase Auth
├── database/
│   ├── db.py                   # client Supabase per login (publishable key)
│   ├── chat_checkpointer.py    # checkpointer LangGraph untuk riwayat chat (Supabase + RLS)
│   ├── schema.sql              # tabel + constraint + RLS + policy
│   └── repositories.py         # query selalu difilter user_id
├── data/
│   ├── harga_bahan.csv
│   └── ingredient_map.csv
├── ui/
│   ├── components.py           # sesi, akses repo, gaya tabel, input uang, tampilan hasil resep
│   ├── session_store.py        # login tetap aktif saat refresh (cookie berisi ID acak, token tetap di server)
│   ├── chat_panel.py           # Asisten Dapur: tombol bulat melayang + panel chat di kanan (st.fragment)
│   └── pages/                  # satu file per menu (+ login, daftar, lupa password)
├── utils/
│   ├── config.py               # pembacaan .env & konstanta
│   ├── prompts.py              # ChatPromptTemplate (Bahasa Indonesia)
│   ├── units.py                # satuan g/ml/pcs, konversi, format Rupiah
│   ├── retry.py                # exponential backoff untuk HTTP API & deteksi error sementara
│   └── ingredient_map.py       # pemuat kamus bahan (dipakai units & tools)
├── .env.example
├── requirements.txt
└── README.md
```

---

## 8. Keamanan & multi-user

- Setiap login memakai **client Supabase sendiri** (tidak pernah dibagi antar pengguna) sehingga token antar
  pengguna tidak tertukar; client disimpan di `st.session_state` dan dipakai lagi setelah refresh.
- Semua menu selain Login/Daftar/Lupa password wajib login.
- Agar refresh tidak mengeluarkan pengguna, browser hanya menyimpan cookie `sk_sesi` berisi **ID acak**
  (bukan token Supabase). Client Supabase per pengguna tetap di memori server dan dicari lewat ID itu;
  logout menghapusnya dari server sekaligus menghapus cookie. Sesi tidak dipakai lebih dari 30 hari.
- Setiap query tabel per-pengguna memakai `.eq("user_id", ...)` **dan** dilindungi RLS di database.
- Aplikasi hanya memakai publishable key (`SUPABASE_PUBLISHABLE_KEY`) dan menolak secret/service_role key.
- Riwayat chat disimpan lewat client yang sama dan dilindungi RLS; tidak ada password database di aplikasi.

---

## 9. Troubleshooting

| Masalah | Solusi |
|---|---|
| "Email belum dikonfirmasi" | Matikan **Confirm email** (langkah 3.4). Akun yang telanjur dibuat bisa dikonfirmasi manual di Authentication → Users. |
| Tabel tidak ditemukan / "Hasil resep belum bisa disimpan permanen" | Jalankan ulang seluruh `database/schema.sql`. |
| Rate limit Groq (429) | Aplikasi menunggu sebentar, lalu pindah ke `GROQ_FALLBACK_MODEL`. Bila sering terjadi, gunakan `LLM_REASONING_EFFORT=low`. |
| Harga belum tepat | Ubah harga di Shopping List lalu centang ⬜ (sudah dibeli); harga itu dipakai untuk resep berikutnya. |
| Refresh kembali ke halaman login | Terjadi setelah server Streamlit dijalankan ulang, setelah logout, atau bila cookie diblokir browser. Login sekali lagi. |
| Tombol ⭐ favorit menampilkan pesan "Jalankan ulang database/schema.sql" | Jalankan ulang seluruh `database/schema.sql` (menambah kolom `favorit`). |
| Nutrisi berlabel "Data lokal" | USDA, wger, web search, dan kedua model LLM gagal. Cek koneksi internet & `GROQ_API_KEY`. |
| "Invalid API key" dari Supabase | Pastikan memakai publishable key (`sb_publishable_...`) dan `supabase>=2.25`. |
| Email reset tidak masuk | Lihat catatan Custom SMTP pada langkah 3.6. |
| Riwayat chat hilang setelah aplikasi ditutup / muncul info "hanya tersimpan selama aplikasi berjalan" | Jalankan ulang seluruh `database/schema.sql`, lalu logout & login lagi. |

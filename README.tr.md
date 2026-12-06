[English](README.md) | **Türkçe**

# Metis

[![CI](https://github.com/akitass/metis/actions/workflows/ci.yml/badge.svg)](https://github.com/akitass/metis/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero-brightgreen)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Metis, Obsidian Markdown kasanızı (vault) CLI yapay zeka ajanlarıyla birleştiren yerel öncelikli ve çapraz platform bir ikinci beyin motorudur. Kasa yapılandırmasını, sert gizlilik sınırlarını, kasa dışı SQLite FTS5 indekslemeyi, yaşam döngüsü hook'larını, SHA-256 optimistic locking tabanlı güvenli not düzenlemeyi, onay kuyruklu proposal akışını, kayıpsız compaction'ı, deterministik bakımı ve salt-okunur sağlık denetimlerini yalnızca Python 3.11+ standart kütüphanesiyle yönetir.

## Tasarım İlkeleri

- **Motor != Kasa (Engine != Vault):** Metis motor kodu bu repoda yaşar; notlarınız düz Markdown olarak kendi yerel Obsidian kasanızda kalır.
- **Sıfır Harici Bağımlılık:** Windows, macOS ve Linux üzerinde saf Python `>=3.11` standart kütüphanesi (`dependencies = []`). Harici API anahtarı veya zorunlu arka plan daemon'ı yok.
- **`config.toml` ile Yapılandırılabilir Yollar:** Tüm klasörler (`mind`, `stream`, `wiki`, `inbox`, `projects`, `areas`, `archive`, `private`), çekirdek dosyalar, gizlilik istisnaları, arama token bütçeleri ve compaction eşikleri `config.toml` üzerinden `VaultConfig` ile çözülür.
- **Fail-Closed Gizlilik Sınırı (`PrivacyGuard`):** `paths.private`, `privacy.exclude_paths`, gizli nokta dizinleri (`.obsidian/`, `.git/` vb.) ve YAML frontmatter'ında `visibility: private` bulunan notlar hiçbir hook'a, FTS5 indeksine, aramaya, `lint`, `compact`, `distill` veya `maintain` akışına giremez.
- **Kasa Dışı Runtime State:** Türetilmiş veriler — SQLite FTS5 (`search.sqlite3`) ve derleme imleci (`distill-state.json`) — kasa klasörü dışında saklanır (Windows'ta `%LOCALAPPDATA%\metis`, macOS'ta `~/Library/Application Support/metis`, Linux'ta `$XDG_STATE_HOME/metis` veya `~/.local/state/metis`; `METIS_STATE_DIR` ile özelleştirilebilir).
- **Ajan-Bağımsız Çekirdek + İnce Adaptörler:** Çekirdek hook mantığı `metis/hooks.py` içinde, istemciye özel adaptörler `metis/adapters/` altında (`antigravity`, `claude`, `codex`, `hermes`, `plain`) yaşar.
- **Git Opsiyonel:** Kasalar varsayılan olarak düz yerel klasör şeklinde çalışır (`metis init --git` isteğe bağlıdır). `stop` hook'ları cihaz başına ayrı append-only dosyalara (`stream/YYYY-MM-DD-<device>.md`, `METIS_DEVICE_ID` ile özelleştirilebilir) yazar.

## Kurulum

Tercih ettiğiniz araçla doğrudan GitHub'dan kurabilirsiniz (Python 3.11+ gerekir):

```bash
# Önerilen izole CLI kurulumları
pipx install git+https://github.com/akitass/metis.git
# veya
uv tool install git+https://github.com/akitass/metis.git

# Veya pip ile
pip install git+https://github.com/akitass/metis.git
```

Yerel geliştirme için klonlanan repo kökünden:

```bash
pip install -e .
```

> **İzole kurulumlar (`pipx`, `uv tool` veya sanal ortam):** `metis init` ve `metis setup` varsayılan olarak aktif `sys.executable` yolunu hook komutlarına yazar; bu sayede izole kurulumlar `--python` vermeden doğrudan çalışır. Yalnızca farklı bir yorumlayıcı seçmek isterseniz `--python <yol>` kullanın.

## Ajanınla Kur

Claude Code, Antigravity, Codex veya Hermes sohbetine aşağıdaki tek cümlelik prompt'u yapıştırmanız yeterlidir:

```text
https://github.com/akitass/metis adresindeki Metis motorunu README'deki ajan kurulum kurallarına uyarak <kasa-yolu> konumundaki Obsidian kasama kur ve yapılandır.
```

### Ajanın Doğrudan Uygulayacağı Kurallar

1. **Metis reposunu asla kullanıcının Obsidian kasasının içine klonlama.** Metis'i CLI paketi olarak kur: `pipx install git+https://github.com/akitass/metis.git` (veya `uv tool install git+https://github.com/akitass/metis.git` / `pip install git+https://github.com/akitass/metis.git`).
2. **Terminalde `input()` bekleyip takılmamak için her zaman `--non-interactive` kullan.** Mevcut bir Obsidian kasasıysa önce diske dokunmadan önizleme göster:
   `metis init --vault <path> --adopt --dry-run --non-interactive --adapter <client>`
3. **Kullanıcı onayından sonra** komutu `--dry-run` olmadan çalıştır (yeni kasa oluşturuyorsan `--adopt` kullanma).
4. **Sağlık doğrulaması yap:** `metis doctor --vault <path> --strict --json` ile `"ok": true` olduğunu doğrula. İlk sohbette `mind/profile.md` (veya yapılandırılmış profil dosyası) boşsa kullanıcıyla 3–4 kısa soruyla tanışıp tercihlerini kaydet.

## Hızlı Başlangıç

### Yeni Kasa Kurulumu

```bash
metis init --vault /path/to/my-brain --adapter all
metis maintain --vault /path/to/my-brain --strict
metis doctor --vault /path/to/my-brain --strict
```

Etkileşimsiz kurulum (`--adapter` verilmezse kullanılmayan istemci klasörleri oluşturmamak için varsayılan olarak yalnızca `antigravity` kurulur):

```bash
metis init --vault /path/to/my-brain --non-interactive --name MyBrain --language tr --adapter codex
```

### Mevcut Obsidian Kasasına Sıfır-Zararlı Giriş (`--adopt`)

Tek bayt yazmadan keşfedilen klasör eşlemelerini ve yapılacak işlemleri önizleyin:

```bash
metis init --vault /path/to/existing-vault --adopt --dry-run
```

Mevcut `.obsidian/` klasörüne ve notlarınıza dokunmadan entegre edin (mevcut `AGENTS.md`/`CLAUDE.md` dosyaları kullanıcı içeriğini koruyarak `<!-- metis:start --> ... <!-- metis:end -->` bloğuyla idempotent biçimde güncellenir):

```bash
metis init --vault /path/to/existing-vault --adopt --adapter claude codex
metis maintain --vault /path/to/existing-vault --strict
```

## Desteklenen Ajan Adaptörleri

| Adaptör | Kasa İçinde Yazılan Dosyalar | Olaylar / Köprü |
| --- | --- | --- |
| `antigravity` | `.agents/hooks.json` | `SessionStart`, `PreInvocation`, `Stop` |
| `claude` | `.claude/settings.json` | `SessionStart`, `UserPromptSubmit`, `Stop` |
| `codex` | `.codex/hooks.json`, `.codex/config.toml` (`[features] hooks = true`) | `SessionStart`, `UserPromptSubmit`, `Stop` |
| `hermes` | `.hermes/skills/metis-memory/SKILL.md`, `.hermes/hooks/metis-memory/HOOK.yaml`, `.hermes/hooks/metis-memory/handler.py` | `SKILL.md` deterministik CLI köprüsü (`metis hook ... --adapter hermes`) + Gateway olayları (`session:start`, `agent:end`, `session:end`). `~/.hermes/` dizinine yazmaz ve sahte JSON hook dosyası üretmez. |
| `plain` | Yok (yalnızca CLI çalışma zamanı adaptörü) | Özel script ve runner'lar için düz `{"context": ...}` JSON sözleşmesi |

## Örnek Terminal Çıktısı (`metis maintain` ve `metis doctor`)

Temiz sanal ortamda kurulmuş geçici bir smoke test kasasından alınmış (kişisel yolları nötrleştirilmiş) gerçek çıktı:

```text
$ metis maintain --vault /path/to/my-brain --strict
Metis Maintain [OK]
Vault: /path/to/my-brain

1. FTS5 Index: synced 8 notes (+8 added, ~0 updated, -0 removed, =0 unchanged)
2. Compaction: nothing to archive (within configured thresholds)
3. Doctor Audit [OK]: 0 error(s), 0 warning(s), privacy_leaks=0
4. Queue & Distillation Summary:
   - Inbox pending: 0
   - Proposals awaiting approval: 0
   - Distill needed: no (pending sources: 0 inbox, 0 stream; last distilled: never)
```

```text
$ metis doctor --vault /path/to/my-brain --strict
Metis Doctor [OK]
Vault: /path/to/my-brain (8 public notes scanned)

1. Config & State Boundary [OK]
   - config.toml: present (/path/to/my-brain/config.toml)
   - runtime_state_dir: /var/state/metis/vaults/my-brain-b89a5ccec9ec (outside vault: yes)
2. Harness Hooks [OK]
   - antigravity: installed (events: SessionStart, PreInvocation, Stop; python import: ok)
   - claude: installed (events: SessionStart, UserPromptSubmit, Stop; python import: ok)
   - codex: installed (events: SessionStart, UserPromptSubmit, Stop; python import: ok; features.hooks: enabled)
   - hermes: installed (events: session:start, agent:end, session:end; python import: ok)
3. Search Index (FTS5) [OK]
   - db_path: /var/state/metis/vaults/my-brain-b89a5ccec9ec/search.sqlite3
   - documents: 8, fts_rows: 8, public_notes: 8
   - sync: missing=0, outdated=0, extra=0
4. Memory Hygiene [OK]
   - archive_dir: 04-archive/compacted
   - mind_overflows: 0, old_stream_logs: 0
5. Vault Lint & Proposals [OK]
   - inbox pending: 0
   - proposals awaiting approval: 0
   - broken wikilinks: 0
   - wiki index: OK (0 pages indexed)
```

## CLI Referansı

Tüm komutlar `--vault <path>` bayrağını kabul eder. Çoğu komut çalışma dizininden yukarı doğru `config.toml` araması yapar ve `--strict` (`config.toml` yoksa çıkış kodu `2`) bayrağını destekler; `metis init` varsayılan olarak mevcut çalışma dizinini kullanır ve `metis init` / `metis hook` komutları `--strict` almaz.

| Komut | Amaç | Temel Bayraklar |
| --- | --- | --- |
| `metis init` | Yeni kasa başlat veya mevcut Obsidian kasasını sıfır-zararlı entegre et (`--adopt`, `--dry-run`) | `--vault`, `--non-interactive`, `--name`, `--assistant`, `--language`, `--user`, `--focus`, `--style`, `--adapter {antigravity,claude,codex,hermes,all,none}`, `--python`, `--adopt`, `--dry-run`, `--git`, `--force`, `--json` |
| `metis setup` | Ajan adaptör yapılandırmalarını kur, FTS5 indeksini ısıt ve Python `import metis` kontrolü yap | `--vault`, `--adapter {antigravity,claude,codex,hermes,all}`, `--python`, `--no-index`, `--strict`, `--json` |
| `metis maintain` | Deterministik, sıfır-LLM bakım (`index` -> `compact` -> `doctor` -> distill kuyruk özeti) | `--vault`, `--dry-run`, `--no-python-probe`, `--strict`, `--json` |
| `metis schedule` | Salt-okunur zamanlayıcı şablonları üret (OS zamanlayıcısına veya `~/.hermes/` dizinine yazmaz) | `--format {hermes,cron,windows,launchd}`, `--time`, `--vault`, `--python`, `--strict`, `--json` |
| `metis config` | Çözülmüş kasa yollarını, kasa üst verilerini ve kasa dışı state yollarını JSON olarak yazdır | `--vault`, `--strict` |
| `metis index` | Kasa dışı SQLite FTS5 arama indeksini oluştur veya artımlı güncelle | `--vault`, `--strict`, `--rebuild`, `--json` |
| `metis search [query]` | Kademeli arama (`wiki/index.md` kataloğu veya token bütçeli SQLite FTS5) | `--vault`, `--strict`, `--mode {auto,fts,index}`, `--max-tokens`, `--limit`, `--no-sync`, `--json` |
| `metis note read <path>` | Genel bir Markdown notunu, ham bayt `sha256` özetini ve bayt boyutunu oku | `--vault`, `--strict`, `--json` |
| `metis note create <path>` | Mevcut dosyaları ezmeden atomik biçimde yeni genel not oluştur | `--content` \| `--stdin`, `--allow-protected`, `--vault`, `--strict`, `--json` |
| `metis note edit <path>` | Mevcut notu `--expected-sha256` optimistic locking ile güvenle güncelle | `--expected-sha256`, `--content` \| `--stdin` \| (`--old` + `--new`), `--allow-protected`, `--vault`, `--strict`, `--json` |
| `metis proposals list` | `mind/proposals.md` içindeki önerileri duruma göre listele | `--status {pending,approved,rejected,all}`, `--vault`, `--strict`, `--json` |
| `metis proposals approve <id>` | Bekleyen öneriyi (`p-xxxxxxxx` veya 1-tabanlı sıra) hedef dosyayı önce güncelleyip `[x]` işaretleyerek onayla | `--vault`, `--strict`, `--json` |
| `metis proposals reject <id>` | Hedef nota dokunmadan bekleyen öneriyi reddet | `--reason`, `--vault`, `--strict`, `--json` |
| `metis compact` | Taşan `mind/` girdilerini ve eski `stream/` kayıtlarını `04-archive/compacted/` altına kayıpsız arşivle | `--vault`, `--dry-run`, `--strict`, `--json` |
| `metis distill` (`compile`) | Token bütçeli derleme paketi üret, imleci ilerlet (`mark-done`) veya öneri kuyruğuna ekle (`propose`) | `prepare` (`--all`, `--max-tokens`), `mark-done` (`--no-index`), `propose` (`--target {profile,decisions}`, `--summary`, `--rationale`, `--source`), `--vault`, `--strict`, `--json` |
| `metis lint` | 0-token yapısal kontrol (inbox kuyruğu, proposals, kırık `[[wikilink]]`, `wiki/index.md` kayması) | `--vault`, `--strict`, `--json`, `--fail-on-pending` |
| `metis doctor` | Salt-okunur sağlık denetimi (config sınırı, adaptörler, FTS5 gizlilik denetimi, compaction, lint) | `--vault`, `--strict`, `--json`, `--fail-on-pending`, `--no-python-probe` |
| `metis hook session-start` | `SessionStart` sıcak bağlam JSON'ı üret (`stdin` -> `stdout`, fail-open) | `--adapter {antigravity,claude,codex,hermes,plain}`, `--vault`, `--max-tokens` |
| `metis hook pre-invocation` | Tur başına FTS5 bağlam JSON'ı üret (`PreInvocation` / `UserPromptSubmit`, fail-open) | `--adapter {antigravity,claude,codex,hermes,plain}`, `--vault`, `--max-tokens`, `--limit`, `--no-sync` |
| `metis hook stop` | Cihaz başına append-only `stream/` kontrol noktası düş (`stdout`: `{}`, fail-open) | `--adapter {antigravity,claude,codex,hermes,plain}`, `--vault` |
| `metis hook install` | Ajan adaptör dosyalarını mevcut kullanıcı ayarlarını koruyarak kasaya kur | `--adapter {antigravity,claude,codex,hermes,all}`, `--vault`, `--python`, `--json` |

### Sık Kullanılan Örnekler

```bash
# Diske ve SQLite DB'ye tek bayt dokunmadan bakım önizlemesi yap
metis maintain --dry-run --json

# Günlük 03:00 için salt-okunur Hermes cron şablonu üret
metis schedule --format hermes --time 03:00

# Windows Task Scheduler (schtasks) veya macOS launchd için kopyala-yapıştır şablon üret
metis schedule --format windows --time 03:00
metis schedule --format launchd --time 03:00

# Bir notu SHA-256 optimistic locking ile güvenle oku ve güncelle
metis note read wiki/architecture.md --json
metis note edit wiki/architecture.md --expected-sha256 <sha256> --old "v0.2" --new "v0.3"

# Onay bekleyen profile/decisions önerilerini incele ve onayla
metis proposals list
metis proposals approve 1
```

## Güvenlik ve Veri Bütünlüğü Modeli

- **Fail-Closed Gizlilik Sınırı (`PrivacyGuard`):** Kasa dışına çıkan yolları, kasa dışına veya gizli/mahrem dizinlere işaret eden symlink/junction'ları, okunamayan UTF-8 dışı dosyaları, yapılandırılmış gizli klasörleri ve `visibility: private` frontmatter'lı notları reddeder. `metis doctor`, SQLite veritabanlarını yalnızca `?mode=ro` URI moduyla açar ve hem `documents` hem `documents_fts` tablolarında sızıntı taraması yapar.
- **Korunan Çekirdek Notlar ve Proposal Akışı:** `mind/profile.md` ve `mind/decisions.md` (veya `config.toml` karşılıkları) otomatik derleme ve varsayılan `metis note create|edit` yazımlarına karşı korunur (`--allow-protected` verilmedikçe). Güncellemeler `mind/proposals.md` kuyruğunda toplanır ve `metis proposals approve` ile çökme-güvenli biçimde uygulanır.
- **Ham Bayt SHA-256 Optimistic Locking (`metis/writer.py`):** `metis note edit`, yazmadan önce dosyanın ham bayt SHA-256 özetini doğrular, hedefli değişimlerde CRLF/LF satır sonlarını korur ve bayat yazımları `ConflictError` ile durdurur.
- **Atomik Dosya İşlemleri (`metis/_io.py`):** Yazımlar aynı dizindeki geçici dosya + `os.fsync` + atomik `os.replace` üzerinden ilerler; yeni not oluşturma mevcut dosyaları asla ezmez.
- **Salt-Okunur Garantisi:** `metis doctor`, `metis schedule`, `metis maintain --dry-run`, `metis compact --dry-run` ve `metis init --dry-run` kasa dosyalarına, SQLite veritabanına, OS zamanlayıcılarına veya `~/.hermes/` dizinine dokunmaz. `metis doctor`, Hermes `handler.py` dosyasını kullanıcı kodunu çalıştırmadan yalnızca `ast.parse` ile doğrular.
- **Fail-Open UTF-8 Hook'lar:** Hook uç noktaları bozuk stdin veya config hatalarında çıkış kodu `0` ve `{}` ile fail-open davranır; Windows/POSIX pipe kodlamalarını bozmamak için ASCII-kaçışlı JSON üretir.

## Esinlenmeler / Önceki Çalışmalar (Prior Art)

Metis ilk ilkelerden sıfırdan tasarlanmıştır; şu çalışmalardaki fikirlerden beslenir:

- **Andrej Karpathy — *LLM Wiki*** (ham notların yanında yaşayan, bağlantılı ve derlenmiş kişisel Markdown bilgi tabanı)
- ***Hermes Agent*** (kalıcı kişisel asistan hafızası, prosedürel skill'ler ve çoklu ortam sürekliliği)
- ***AvenoxBeyin*** (erken dönem yerel ikinci beyin iş akışı denemeleri)

## Lisans

MIT — ayrıntılar için [LICENSE](LICENSE). Katkı kuralları için [CONTRIBUTING.md](CONTRIBUTING.md) ve sürüm notları için [CHANGELOG.md](CHANGELOG.md) dosyalarına bakabilirsiniz.

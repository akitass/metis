<div align="right"><a href="README.md">English</a> · <strong>Türkçe</strong></div>

# Metis

> **Durum:** Metis kararlı. Aktif geliştirme v1.0.0 ile durdu.

![Metis: yapay zeka ajanları arasında paylaşılan yerel Markdown hafızası](docs/assets/banner.png)

**Kullandığın tüm yapay zeka ajanları arasında paylaşılan tek bir yerel Markdown hafızası.**

Metis, Obsidian kasanın yanında çalışan, sıfır bağımlılıklı bir komut satırı aracıdır. Claude Code, Codex, Google Antigravity ve Hermes aynı yerel hafızayı paylaşır. Notların düz Markdown kalır, arama indeksi kasa dışında tutulur ve Metis kendi başına dışarıya hiçbir veri göndermez.

**[Kurulum](#kurulum)** · [Sürümler](https://github.com/akitass/metis/releases/latest) · [Komut referansı](docs/REFERENCE.md) · [Taşıma rehberi](docs/MIGRATION.md)

macOS · Windows · Linux &nbsp;|&nbsp; Python 3.11+ &nbsp;|&nbsp; Sıfır bağımlılık &nbsp;|&nbsp; [MIT Lisansı](LICENSE)

---

## Dört temel sınır

1. **Motor kasanın dışında kalır.** Metis not klasörünün içine kendi script'lerini yığmak yerine ayrı bir CLI aracı olarak kurulur. Mevcut klasör düzenine `config.toml` ile uyum sağlar ve SQLite FTS5 arama indeksini kasa dışında tutar.
2. **Kesin gizlilik sınırı.** `private/` klasörü veya `visibility: private` işaretli notlar indekse, hook'lara, arama sonuçlarına ve özetlere girmez.
3. **İnsan onaylı çekirdek hafıza.** Korumalı dosyalar (ör. `mind/profile.md`) ajanlar tarafından sessizce ezilemez; değişiklikler `mind/proposals.md` kuyruğuna düşer, sen onaylarsın ya da reddedersin.
4. **Bilinçli hafıza ve kapanış kontrolü.** Varsayılan olarak ham tur dökümü tutulmaz (`stream_trace = false`); böylece gündelik sohbet gürültüsü aramayı bozmaz. Bunun yerine oturumlardan devir kartları, görevler, wiki notları ve kaynaklı checkpoint'ler kalır — kasada dosya değişip checkpoint unutulduğunda `Stop` hook'u tek seferlik hatırlatma yapar.

## Bir oturum nasıl akar

```mermaid
flowchart LR
    Start["SessionStart<br/>(kurallar, durum, devir)"] --> Vault["Düz Markdown Kasa<br/>(mind/, wiki/, tasks/)"]
    Prompt["Her Soru<br/>(ilgili açık notlar)"] --> Index["Kasa Dışı FTS5<br/>(private/ hariç)"]
    Index --> Vault
    Vault --> Stop["Düzenleme ve Kapanış<br/>(öneriler + checkpoint kapısı)"]
```

Temiz kapanmayan oturumlar için iki güvenlik ağı var. Claude Code bağlamını sıkıştırmadan (compaction) önce `metis hook pre-compact`, ajana devir kartını ve checkpoint'ini kaydetmesini hatırlatır. Önceki bir oturum çöker ya da tur ortasında kapanır ve ikisini de bırakmazsa, sonraki `SessionStart` bir kereye mahsus `- Recovery notice:` satırı gösterir. Bunu sağlayan oturum kaydı (session ledger) kasanın dışında tutulur.

<a id="kurulum"></a>
## Kurulum

**Gerekenler:** Python **3.11+** ve desteklenen bir AI istemcisi. Bulut hesabı, API anahtarı, vektör veritabanı veya harici Python paketi gerekmez. Obsidian isteğe bağlıdır.

### Seçenek A — AI ajanına kurdur

Kasa klasörünü AI istemcinde aç (boş bir klasör, mevcut bir Obsidian kasası veya zaten Metis kullanan bir kasa) ve tek cümle yapıştır:

```text
Read https://raw.githubusercontent.com/akitass/metis/main/INSTALL.md and set up (or upgrade) my Metis vault in this folder.
```

(Türkçe de yazabilirsin: *"https://raw.githubusercontent.com/akitass/metis/main/INSTALL.md dosyasını oku ve bu klasördeki Metis kasamı kur (veya güncelle)."*)

[`INSTALL.md`](INSTALL.md) ajanlar için deterministik bir protokoldür: Python 3.11+ kontrolü yapar, Metis'i kurar, klasörün boş mu, bir Obsidian kasası mı (`metis init --adopt`) yoksa mevcut bir Metis kasası mı (`metis upgrade`) olduğunu algılar, yazmadan önce dry-run önizlemesi gösterir, profilin boşsa senin dilinde en fazla 3 tanışma sorusu sorar ve `metis doctor --strict` ile bir kurulum özeti vererek biter.

<details>
<summary><strong>AI ajanları için kurulum talimatları</strong></summary>

1. **Bu repoyu asla kullanıcının Obsidian kasası içine klonlama.** Ayrı bir CLI paketi olarak kur (`pipx install git+https://github.com/akitass/metis.git`, `uv tool install git+https://github.com/akitass/metis.git` veya `pip install git+https://github.com/akitass/metis.git`).
2. **Her zaman `--non-interactive` kullan** ki kurulum terminal girdisi bekleyip takılmasın.
3. **Mevcut kasada önce önizleme göster:**
   `metis init --vault <yol> --adopt --dry-run --non-interactive --adapter <istemci>`
   Önizlemeyi kullanıcıya göster ve onay aldıktan sonra `--dry-run` olmadan çalıştır. (Boş kasa için `--adopt` kullanma.) Zaten Metis `config.toml` dosyası olan bir kasada bunun yerine `metis upgrade --vault <yol> --dry-run` kullan, ardından `--dry-run` olmadan çalıştır.
4. **Doğrula:** `metis doctor --vault <yol> --strict --json` çıktısında `"ok": true` olduğunu kontrol et.
5. **Sandbox ortamları:** Sandbox `init`/`setup` sırasında kasa dışına `search.sqlite3` yazmayı engellerse Metis ölümcül olmayan bir uyarı düşer ve bir sonraki `SessionStart` hook'unda (veya kullanıcı terminalden `metis index --vault <yol>` çalıştırdığında) indeksi otomatik oluşturur.

</details>

### Seçenek B — Terminalden CLI kurulumu

```bash
pipx install git+https://github.com/akitass/metis.git
```

(Alternatif olarak `uv tool install git+https://github.com/akitass/metis.git` veya `pip install git+https://github.com/akitass/metis.git` kullanabilirsin.)

Sıfırdan yeni kasa oluştur ya da mevcut Obsidian kasanı tek bir dosyaya dokunmadan önizleyerek bağla:

```bash
# Yeni kasa
metis init --vault ~/my-vault

# Mevcut Obsidian kasası
metis init --vault ~/my-obsidian-vault --adopt --dry-run
metis init --vault ~/my-obsidian-vault --adopt

# Yapılandırma, hook, gizlilik sınırı ve indeks sağlığını doğrula
metis doctor --vault ~/my-vault --strict
```

## Çalıştığını doğrula

Kurulumdan hemen sonra istemcinde şu 4 kısa testi deneyerek her sınırın çalıştığını gör:

- **Onay kapısı:** *"Nasıl çalıştığımı anlamak için 3 kısa soru sor ve cevaplarımı profilim için onay kuyruğuna ekle."* → Değişikliğin `mind/profile.md` yerine `mind/proposals.md` içine düştüğünü gör.
- **Gizlilik sınırı:** *"Özel klasöre (`private/test.md`) rastgele bir kod yaz."* Ardından yeni sohbet açıp o kodu sor → Aramanın hiçbir şey getirmediğini doğrula.
- **Oturumlar arası hatırlama:** *"Yerel prototip için Postgres yerine SQLite seçtik. Bunu karar olarak kaydet."* Yeni sohbette neden SQLite seçildiğini sor ve kaynak gösterildiğini gör.
- **Kapanışta checkpoint:** Kasada herhangi bir açık notu düzenle ve turu bitir → `Stop` hook'unun `stream/` altına kaynaklı checkpoint yazdırdığını doğrula.

## Desteklenen istemciler

| İstemci | Metis ne kurar? | Kurulum sonrası |
| --- | --- | --- |
| **Claude Code** | `.claude/settings.json` (`SessionStart`, `UserPromptSubmit`, `PreCompact`, `Stop`) | Kasa klasöründe yeni oturum aç |
| **Codex** | `.codex/hooks.json` + `.codex/config.toml` (`[features] hooks = true`) | `/hooks` ile kontrol edip yeni oturum aç |
| **Google Antigravity** | `.agents/hooks.json` (`SessionStart`, `PreInvocation`, `Stop`) | Kasayı workspace olarak açıp yeni sohbet başlat |
| **Hermes Agent** | `.hermes/skills/metis-memory/SKILL.md` + `.hermes/hooks/metis-memory/` | Hermes profilinde hook/skill'i etkinleştir |

Başka bir istemci mi lazım? Tüm adaptörler `metis/adapters/` altında küçük ve bağımsız modüller olarak durur.

## Harici kod depoları

Kod depoların kasanın dışında durur; bu yüzden orada çalışan ajanlar normalde kurallarını ve proje bağlamını görmez. `metis bridge`, depoya hafif hook'lar kurar ve bunlar kasandan projeye özel sade bir bağlam paketi çeker.

```bash
metis bridge install ~/code/my-app --project my-app --vault ~/my-vault --adapter claude
metis bridge list --vault ~/my-vault
metis bridge remove ~/code/my-app --vault ~/my-vault
```

- **Oturum ne alır:** global ve `[scope: my-app]` kuralları, açık profilin, proje özet notu, projeye ait açık görevler ve projeden bahseden son açık checkpoint.
- **Stop, depo düzenlemelerinde asla engellemez:** checkpoint kapısı yalnızca kasa içindeki dosya değişikliklerinde devreye girer.
- **Yıkıcı değil:** kurulum ve kaldırma yalnızca Metis'in kendi `--bridged` hook girdilerine dokunur; diğer hook'ların ve ayarların korunur, yeniden kurulum güvenlidir. Daemon, symlink yoktur; kasa içeriği depoya kopyalanmaz.
- **Güncellemeden sonra yenileme:** `metis upgrade` yalnızca kasaya yazar. Hook komutu eskimiş her köprü için yeniden çalıştırman gereken `metis bridge install ...` komutunu yazdırır.
- **Hook dosyalarını sürüm kontrolünün dışında tut:** makineye özgü mutlak yollar içerirler; `.gitignore` veya `.git/info/exclude` dosyasına ekle.

## Güncelleme ve bakım

Metis'i kurduğun paket yöneticisiyle güncelleyip gerektiğinde kasa hook'larını tazeleyebilirsin:

```bash
pipx upgrade metis                                                # pipx ile kurulduysa
uv tool upgrade metis                                             # uv ile kurulduysa
pip install --upgrade git+https://github.com/akitass/metis.git    # pip ile kurulduysa

metis --version                                                   # kurulu sürümü doğrula
metis upgrade --vault ~/my-vault --dry-run                        # kasa güncellemesini önizle (hiçbir şey yazmaz)
metis upgrade --vault ~/my-vault                                  # güncellemeyi uygula
```

`metis upgrade`, mevcut kasayı notlarına dokunmadan kurulu sürüme taşır:

- **`config.toml`:** yalnızca eksik anahtarları ekler (o an geçerli değerleri ve kısa bir açıklamayla). Mevcut ayarların ve yorumların bayt bayt korunur; `config.toml` hiç yoksa klasör yapından üretilir.
- **Hook'lar:** kasada zaten kurulu istemcilerin Metis girdilerini yeniler (ör. Claude Code için `PreCompact` ekler), kullandıkları Python komutunu korur ve Metis dışındaki tüm hook'lara dokunmaz. Başka bir istemci eklemek için `--adapter <istemci>` ver.
- **`AGENTS.md` / `CLAUDE.md`:** varsayılan olarak asla üzerine yazılmaz; rapor yalnızca şablon güncellemesi olup olmadığını söyler. `--refresh-guides` ile önceki dosyalar önce `<archive>/guides-backup-<zaman>/AGENTS.md.bak` / `CLAUDE.md.bak` olarak arşivlenir; bu yedekler aramaya ve sağlık kontrollerine girmez.
- **İndeks ve sağlık:** kasa dışındaki arama indeksini eşitler ve bir `metis doctor` özeti yazdırır.

Güncelleme sırasında kullanıcı notlarına dokunulmaz. Düzenli sağlık kontrolü ve kayıpsız arşivleme için:

```bash
metis brief            # Son checkpoint'ler, aktif devir kartları ve açık görevler
metis proposals list   # Korumalı dosyalar için bekleyen önerileri incele
metis distill prepare --review  # Hafıza inceleme paketi: yeni aktivite + öğrenimler, memory/rules/state ile karşılaştırmalı
metis maintain         # FTS5 indeksini yenile + kayıpsız arşivleme + sağlık kontrolü
metis verify           # Kırık bağlantı, görev kayması ve eski hafıza denetimi (salt-okunur)
metis doctor --strict  # Yapılandırma, hook, gizlilik ve indeks kontrolü
```

`mind/handoff.md`, `mind/state.md` ve `stream/` içindeki eski kayıtlar `mind/archive/` altına kayıpsız taşınır; Metis kullanıcı notlarını silmez.

### Birden fazla cihaz

Kasayı Git ile cihazlar arasında senkronluyorsan (ör. dizüstü bilgisayar ve Hermes Agent çalıştıran bir ev sunucusu), iki makinenin aynı dosyaya yazmaması için cihaz başına stream dosyalarını aç:

```toml
[hooks]
shard_stream_by_device = true
```

Yeni checkpoint'ler, öğrenimler ve günlük kayıtlar cihaz adıyla biten dosyalara yazılır (`METIS_DEVICE_ID` veya bilgisayar adı). Okuyucular tüm parçaları her zaman birleştirir; bu yüzden mevcut kasalarda açmak güvenlidir.

## Gizlilik, maliyet ve taşıma

- **Yerel dosyalar ve model sağlayıcıları:** Notların kasadaki düz Markdown dosyalarında, SQLite FTS5 indeksi ise kasa dışında diskin üzerinde kalır. Sohbette seçilen açık bağlam parçaları AI istemcine verilir; istemcinin kendi model sağlayıcısı ve hesap koşulları geçerlidir. `private/` ve `visibility: private` kuralları Metis'in indeks, hook, arama ve özet katmanlarını yönetir; ajana tüm klasör için doğrudan dosya erişimi verdiysen işletim sistemi düzeyinde bir sandbox oluşturmaz.
- **Ek maliyet ve daemon yok:** Metis ağ isteği atmaz, API anahtarı istemez ve arka planda sürekli çalışan bir servis kurmaz. Hook'lar yalnızca oturum açılışında, soru gönderiminde ve kapanışta anlık çalışır. İsteyen `config.toml` üzerinden tur kaydını açabilir (`stream_trace = true`).
- **Mevcut AI hafızasını taşıma:** ChatGPT, Claude veya Gemini'deki geçmişini taşımak için `metis migrate-prompt --source chatgpt` (veya `claude`, `gemini`, `generic`) çalıştır. Hiçbir şey yazmadan iki kopyala-yapıştır istemi üretir: ilki web sohbetinden seninle ilgili bildiklerini her maddeyi `[DIRECT_STATEMENT]` veya `[INFERENCE]` olarak etiketleyerek dışa aktarmasını ister; ikincisi kasa ajanına profil ve karar maddelerini onayına sunulacak öneriler olarak kuyruğa almasını, onaylanmamış çıkarımları atmasını ve yalnızca doğrulanmış teknik bilgileri `mind/memory.md` dosyasına eklemesini söyler. Ayrıntılar için [docs/MIGRATION.md](docs/MIGRATION.md).

## Referans ve lisans

| Konu | Bağlantı |
| --- | --- |
| Tüm 38 CLI komutu, `config.toml` ve güvenli `sha256` düzenleme | [docs/REFERENCE.md](docs/REFERENCE.md) |
| ChatGPT, Claude veya Gemini'den taşıma | [docs/MIGRATION.md](docs/MIGRATION.md) |
| Ajan kurulum ve güncelleme protokolü | [INSTALL.md](INSTALL.md) |
| Sürüm geçmişi | [CHANGELOG.md](CHANGELOG.md) |
| Katkı ve hata bildirimi | [CONTRIBUTING.md](CONTRIBUTING.md) · [Issues](https://github.com/akitass/metis/issues) |

Andrej Karpathy'nin LLM Wiki yaklaşımından ve local-first Markdown ekosisteminden esinlenilmiştir. [MIT Lisansı](LICENSE) ile yayınlanır.

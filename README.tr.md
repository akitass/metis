<div align="right"><a href="README.md">English</a> · <strong>Türkçe</strong></div>

# Metis

[![CI](https://github.com/akitass/metis/actions/workflows/ci.yml/badge.svg)](https://github.com/akitass/metis/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Sıfır Bağımlılık](https://img.shields.io/badge/dependencies-0-brightgreen)
![Lisans: MIT](https://img.shields.io/badge/license-MIT-lightgrey)

**Yapay zekâ ajanların sohbeti kapattığın an her şeyi unutuyor.**

Metis; Claude Code, Codex, Antigravity ve Hermes için düz Markdown tabanlı, tamamen yerel ve ortak bir hafıza kurar — doğrudan kendi Obsidian kasanın üzerinde.

Bulut servisi yok. Vektör veritabanı yok. Platform kilidi yok. Sadece senin notların, kasa dışında tutulan hızlı bir yerel arama indeksi ve ajanların aşamadığı sert gizlilik sınırları.

---

## Neden Metis?

- **Kasan temiz kalır.** Metis ayrı bir CLI aracı olarak çalışır; Obsidian klasörlerinin içine onlarca script doldurmaz. Mevcut klasör düzenine `config.toml` üzerinden uyum sağlar.
- **Tüm AI araçların için tek hafıza.** Claude Code'dan Codex'e, Antigravity'ye veya Hermes'e geçsen de hepsi aynı yerel beyinden beslenir.
- **Gizli gerçekten gizlidir.** `private/` klasöründeki veya `visibility: private` işaretli hiçbir not indekslenmez, aramada çıkmaz ve prompt'a sızmaz.
- **Ajan önerir, kararı sen verirsin.** Ajanlar profilini veya geçmiş kararlarını sessizce değiştiremez; önerileri `proposals.md` kuyruğuna bırakır, sen onaylarsın.
- **Sıfır dış bağımlılık.** Yalnızca Python 3.11+ standart kütüphanesi ve SQLite FTS5. Saniyeler içinde kurulur, tamamen çevrimdışı çalışır.

---

## Ajanınla Tek Cümlede Kur

Claude Code, Codex, Antigravity veya Hermes'e şunu yapıştırman yeterli:

> https://github.com/akitass/metis adresindeki Metis'i Obsidian kasama kur. README'deki ajan kurulum adımlarını izle, önce `--dry-run` önizlemesini göster ve sonunda `metis doctor --strict` ile doğrula.

<details>
<summary>AI ajanları için kurulum adımları</summary>

1. **Bu repoyu asla kullanıcının Obsidian kasasının içine klonlama.** CLI paketi olarak kur (`pipx install git+https://github.com/akitass/metis.git`, `uv tool install git+https://github.com/akitass/metis.git` veya `pip install git+https://github.com/akitass/metis.git`).
2. **Her zaman `--non-interactive` kullan** ki terminalde girdi bekleyip takılma.
3. **Mevcut bir kasa varsa önce önizleme al:**
   `metis init --vault <yol> --adopt --dry-run --non-interactive --adapter <istemci>`
   Önizlemeyi kullanıcıya göster, onay aldıktan sonra `--dry-run` olmadan çalıştır. (Sıfırdan yeni kasa için `--adopt` kullanma.)
4. **`metis doctor --vault <yol> --strict --json`** çalıştırıp `"ok": true` olduğunu doğrula.
5. **Sandbox kurulumları:** Sandbox, `init`/`setup` sırasında kasa dışına `search.db` yazılmasını engellerse Metis ölümcül olmayan bir uyarı yazar; indeks bir sonraki `SessionStart` hook'unda (veya kullanıcı kendi terminalinden `metis index --vault <yol>` çalıştırdığında) otomatik oluşturulur.

</details>

---

## Elle Hızlı Kurulum (60 saniye)

```bash
pipx install git+https://github.com/akitass/metis.git
```

(Alternatif: `uv tool install git+https://github.com/akitass/metis.git` veya `pip install git+https://github.com/akitass/metis.git`.)

Sıfırdan yeni kasa:

```bash
metis init --vault ~/kasam
```

Zaten bir Obsidian kasan varsa önce tek bayt değiştirmeden önizle:

```bash
metis init --vault ~/obsidian-kasam --adopt --dry-run
metis init --vault ~/obsidian-kasam --adopt
```

Her şeyin sağlıklı olduğunu doğrula:

```bash
metis doctor --vault ~/kasam --strict
```

---

## Günlük Akış Nasıl Çalışır?

1. **Oturum açıldığında:** Ajanın, sıkı bir token bütçesi içinde kim olduğunu, aktif konularını ve temel kararlarını otomatik alır.
2. **Her mesajında:** Metis kasa dışındaki SQLite FTS5 indeksinde arama yapıp yalnızca ilgili herkese açık notları bağlama ekler — sorgu gizli bir nota denk gelirse sessizce boş döner.
3. **Oturumlar arasında:** `metis maintain` indeksi tazeler, büyüyen hafıza dosyalarını tek satır silmeden arşive taşır (`compact`) ve onayını bekleyen önerileri özetler.

---

## Desteklenen İstemciler

| İstemci | Metis'in kurduğu köprü |
| --- | --- |
| Claude Code | `.claude/settings.json` hook'ları (`SessionStart`, `UserPromptSubmit`, `Stop`) |
| Codex | `.codex/hooks.json` + `.codex/config.toml` (`[features] hooks = true`) |
| Antigravity | `.agents/hooks.json` (`SessionStart`, `PreInvocation`, `Stop`) |
| Hermes | `.hermes/skills/metis-memory/SKILL.md` + `.hermes/hooks/metis-memory/` |

Başka bir istemci mi eklemek istiyorsun? Tüm adaptörler `metis/adapters/` altında ince, kendi içine kapalı modüller olarak ayrılmıştır.

---

## Temel Komutlar

| Komut | Ne yapar? |
| --- | --- |
| `metis init [--adopt]` | Yeni kasa açar veya mevcut Obsidian kasasını zarar vermeden bağlar |
| `metis setup --adapter <ad>` | `claude`, `codex`, `antigravity`, `hermes` veya `all` hook'larını kurar |
| `metis search "<sorgu>" [--also "<alt>"]` | SQLite FTS5 üzerinden herkese açık notları (`kind: person` `aliases` dahil) ve opsiyonel çapraz dil terimlerini arar |
| `metis proposals add \| list \| approve \| reject` | Korunan dosya güncellemelerini (`--quote` ile) kuyruğa ekler, inceler, onaylar veya kalıcı reddedilmiş izle reddeder |
| `metis learn add \| list \| dismiss` | Henüz `wiki/` notu olmaya hazır olmayan öğrenim adaylarını `stream/learnings.jsonl` defterinde tutar |
| `metis checkpoint` / `metis brief` | Kaynak bağlantılı iş checkpoint'leri kaydeder (`stream/checkpoints.jsonl` + günlük `stream/YYYY-MM-DD.md`; varsayılan `[hooks].require_checkpoint_on_edit = true` ile checkpoint alınmamış düzenlemelerde `Stop` anında bir kez hatırlatılır) ve son işler, handoff ile açık görev özetini verir |
| `metis task create\|update\|list\|show` | `tasks/` altında revizyon kilidi ve opsiyonel sıkı kanıt doğrulamalı Markdown görevleri yönetir |
| `metis verify` | Salt-okunur hafıza doğruluk denetimi (`mind/` & `tasks/` kırık linkleri, kapanmış görev tutarsızlıkları, bayat `handoff.md`/`state.md`) |
| `metis maintain` | İndeks tazeleme + kayıpsız compact + salt-okunur sağlık kontrolü çalıştırır |
| `metis schedule --format hermes\|cron\|windows\|launchd` | Kopyala-yapıştır bakım şablonu üretir (işletim sistemi zamanlayıcısına dokunmaz) |
| `metis doctor --strict` | Config, hook'lar, gizlilik sınırları ve indeks sağlığını salt-okunur denetler |

Tüm 32 komut, `config.toml` ayarları, `sha256` güvenli not düzenleme ve mimari ayrıntılar için [docs/REFERENCE.md](docs/REFERENCE.md) dosyasına bakabilirsin. ChatGPT, Claude veya Gemini'deki mevcut hafızanı taşımak için bkz. [docs/MIGRATION.md](docs/MIGRATION.md).

---

## İlham Kaynakları

Andrej Karpathy'nin LLM Wiki yaklaşımı ve local-first Markdown kültürü üzerine kuruldu — yıllar sonra bile açıp okuyabileceğin kadar sade ve şeffaf kalması için.

## Katkı ve Lisans

Katkılara açıktır — bkz. [CONTRIBUTING.md](CONTRIBUTING.md) ve [CHANGELOG.md](CHANGELOG.md).
[MIT Lisansı](LICENSE) altında yayınlanmıştır.

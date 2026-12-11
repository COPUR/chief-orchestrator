# Product-Roadmap

Durum: ürün yol haritası (analiz ve eksik tamamlama: `ORCH-4`, eski `DEN-113`). Ali 10 Aralık 2026 12:00 Dubai'de bu belgelerin `COPUR/chief-orchestrator` deposuna konmasını seçti. Güncelleme: 10 Aralık 2026, 12:30 Dubai; PLT şefi denetim tamamlaması: 11 Aralık 2026, 10:55 Dubai.

Kaynak: 30 Kasım–10 Aralık 2026 şef iş envanteri (`chief-history-20261130-20261210.md`), 7–10 Aralık `handoff.md`, `handoff-2026-12-10_1152-GST.md`, `handoff-report-20261210.md`, ADRs `015..026`, `intentions/*` ve 10 Aralık ölçümleri. Envanter 48 tamamlanmış, 41 yarım kalmış ve 59 kural/skill maddesi sayar; sohbet kayıtları 4 Aralık'ta başlar.

## Tespit Edilen Eksikler ve Açık Çelişkiler Kaydı (f01ac88 Analizi)

`f01ac88` sürümü geçmiş ve güncel mimari kayıtlarla karşılaştırıldığında aşağıdaki eksikler tamamlandı; çözülmemiş çelişkiler ise **çözülmüş gibi gösterilmeden** açıkça kayda geçirildi:

1. **DDD Bağlam Haritası (Context Map) Eksikliği:** Sınırlı bağlamlar liste halindeydi; bağlamlar arası Upstream/Downstream ilişkileri, Anti-Corruption Layer'lar (Kaneo ACL, Hermes ACL, GitHub/CI ACL), Ortak Dil (`WorkItem`, `HermesOrder`, `DeliveryReceipt`, `FeatureRolledBack`, `VerificationVerdict`) ve Alan Olayları (Domain Events) eksikti.
2. **Kaneo `ORCH` Projesi ve Kart Göçü:** 10 Aralık 12:26–12:29 Dubai kararıyla (`Kaneo-ORCH.md`) orkestratör kartları `DEN` projesinden çıkarılıp yeni `ORCH` projesine (`u1opi2ouhqw9sotunoks4yvy`, `ORCH-1..8`) taşındı.
3. **Çözülmemiş Çelişkiler (Kasıtlı Olarak Açık Tutuldu):**
   - *CVE Tarayıcı Çelişkisi:* `EL-47` özeti lisanssız `cvedetector` yerine `kind + trivy` derken, başka bir karar kaydı `cvedetector` ile `trivy`'nin birlikte kullanıldığını yazar (mevcut `cvedetector-devsecops-gate.md` kuralı ise `127.0.0.1:28090` üzerinde `cvedetector-scan` ister). Bu yol haritası çelişkiyi çözülmüş saymaz; tek arayüz (`VerificationGate`) altında her iki bulgu kaynağını da destekleyip karar bekler.
   - *Başsız (Headless) Kaneo Ajanları vs Antigravity Şefleri:* 9 Aralık 11:57 handoff'u başsız ajanların (`opf-`, `msf-`, `platform-agent`) iş ürettiğini kaydeder; 9 Aralık 19:44 kuralı ise tüm geliştirmeyi yalnızca orkestratör ve Gemini şeflerine bağlar.
   - *Eski `gui_send_hold` Bayrağı:* 10 Aralık 10:56'da Ali GUI yasağını kaldırdığı halde `watch-state.json` içindeki `gui_send_hold` hâlâ bayat değer taşır.
   - *Amazon AI DLC 10-Adımlı Sunum Boşluğu (`orch-as-ai-dlc-cycle-20261210.md`):* 7–8 Aralık'ta gönderildiği belirtilen 10 adımlı sunum yerel diskte/Drive'da/Gmail'de bulunamamıştır. **10 adım adı asla uydurulmaz**; sunum bulunana dek yer tutucu olarak kalır.
   - *Python `src/orchestrator/` vs PR #8 Java 26 / Spring Boot 4.1.2 (`@4069849`):* PR #8 (`feature/ddd-orchestrator-product`), `ORCH-1..4` analiz onayı olmadan ve Faz-0 ADR'si yazılmadan `chief-orch-java:local` eklemiş ve `shift-left-security` kapısında FAIL almıştır. Bu teknoloji seçimi çözülmemiş sayılır; Ali/BDAT yığın kararı gelene kadar PR #8 bekletilir.
4. **Handoff NFR'leri ve Çıkış Kapıları Eksikliği:** Güvenlik, CVE, Verifikasyon ve Sürüm Doğrulama faz çıkış kapıları ile NFR-01..NFR-10 hedefleri eklendi.

## 1. Alan Güdümlü Tasarım: Sınırlı Bağlamlar ve Bağlam Haritası

Şef orkestratörünü ürünleştirirken her bağlam kendi dilini (Ubiquitous Language), değişmezlerini (Invariants) ve sınırını korur.

### Bağlam Haritası (Context Map)

| Yukarı Akış (Upstream) | İlişki / Entegrasyon Deseni | Aşağı Akış (Downstream) | Ortak Dil / Arayüz |
|---|---|---|---|
| **Kaneo / Jira / Figma** | **Anti-Corruption Layer (ACL)** (`intake/adapters/`, `kaneo_assign.py`) | **Intake & Kabul Bağlamı** | `WorkItem`, Gherkin (`gherkin_lint`), KPI şeması, `ORCH-1..8` / `DEN` |
| **Intake & Kabul Bağlamı** | **Domain Events / Temporal Workflow** (`CardWorkflow`, `IntakePollWorkflow`) | **Orkestrasyon Çekirdeği** | `WorkAccepted`, `NeedsRefinement`, `WorkDispatched` |
| **Orkestrasyon Çekirdeği** | **Published Language + Customer/Supplier** (`chiefs/registry.py`, `hermes.py`) | **Şef Yönetimi & Hermes Köprüsü** | `HermesOrder`, `DeliveryReceipt`, `ChiefHeartbeat`, `WorkRequeued` |
| **Şef Çalışma Alanı / PR** | **Conformist / Gatekeeper** (`verify_gate.py`, `releasegate.py`, `diffverify.py`) | **Güvenlik, CVE & Sürüm Doğrulama** | `VerificationVerdict`, `FeatureRolledBack`, `.release/feature.yaml`, `.release/events.jsonl` |
| **Tek Yapılandırma Yükleyici** | **Shared Kernel (Read-Only)** (`src/orchestrator/config.py`) | **Tüm Bağlamlar** | `config/orchestrator.yaml` + `CHIEF_*` env geçersiz kılmaları |

### 1.1 Orkestrasyon Çekirdeği
- Temporal koreografisi. Canlı Temporal `127.0.0.1:7233` **asla** yeniden başlatılmaz; testler `127.0.0.1:7243` ve yalıtılmış kuyruklar (`chief-measure-$$`, `chief-acceptance-$$`) kullanır.
- macOS'tan bağımsız: yalnızca Temporal ile konuşan konteyner servisleri (`deploy/intake/`), tek config loader (`src/orchestrator/config.py`), OS'ye özgü kod yalnızca adaptör arkasında. Onaylı LaunchAgent'lar (`com.copur.chief-orch.den`, `com.copur.chief-orch.security-cve`) dışında yeni `launchd` işi Ali'nin açık evet'i olmadan kurulmaz (ADR-025).
- Engineering Lead uygulama kodu yazmaz; niyet, bellek ve skill-map dosyaları yazar. Uygulama kodu Gemini şeflerindedir.

### 1.2 Şef Yönetimi ve Handoff Sürekliliği
- Aile başına özerk şef (`DEN`, `CON`, `MSF`, `LEND`, `OPF`, `CBDC`, koordinatör `PLT`, `AGAP`; `FBX`/`XBF` tohumları hazır). Şef yalnızca kendi ailesinin kartına, deposuna ve PR'ına dokunur.
- Kayıt + kalp atışı (TTL `900 s`) + `next_work` çekme döngüsü. Mevcut hata: `den-chief` son kalp atışı 10 Aralık 04:32 Dubai olmasına rağmen `chiefs.json` içinde `status: "live"` görünmektedir; `effective_status: "stale"` ve `sweep_stale()` ile otomatik yeniden kuyruklama uygulanır.
- Gereksiz ajan kapatılmadan önce `AgentHandoffGuard` ile SHA-256 mühürlü handoff yazılır; metodoloji, skills, rules, briefs, ADR ve konuşma geçmişi asla silinmez.

### 1.3 Kaneo Entegrasyonu
- Orkestratör kartları artık `ORCH` projesindedir (`u1opi2ouhqw9sotunoks4yvy`, `ORCH-1..8`); `DEN-107` canlı sonda olarak `DEN` projesinde kalır.
- `kaneo_assign.py` yalnızca `GET /api/task/{taskId}` ve `PUT /api/task/assignee/{taskId}` uçlarına izin verir. Canlı `intake-poll-kaneo` 2 dakikada bir `DEN` `to-do` kartlarını okur (`poll.max_items: 500`); `ORCH` projesi için üyelik ve kaynak yapılandırması sıradaki adımdır.

### 1.4 Hermes API ve Sınırlı GUI Köprüsü
- API birincil yoldur (`127.0.0.1:8770`, `POST /api/hermes/dispatch`, `GET /api/hermes/orders`, `POST /api/hermes/receipts`). API çalışmazsa sınırlı GUI yedek olabilir (`Antigravity`, `Antigravity IDE`, `Docker Desktop`, maks 24 saat `86400 s`, asla sınırsız moda geçmez).
- Emir şeması: `work_id`, `chief`, `family`, `command`, `context`, `acceptance` (Gherkin), `kpis`, `allowed_apps`, `allowlist_ttl_s`, `fallback_reason`, `deadline`, `guardrails`. Dönüş durumları: `delivered`, `failed`, `blocked`, `expired`.
- Açık dış engeller: `t_d194d72d` ve `t_f8bcdf42` geçersiz Google AI Studio anahtarı (`HTTP 400`) ve `-q` tek-sorgu onay kilidi yüzünden blokludur; yeni anahtar Ali'den gelir.

### 1.5 Güvenlik, CVE ve Sürüm Doğrulama Bağlamı
- Kimlik doğrulama ve RBAC her projede zorunlu (`auth.py`, `mcp.py`, `web.py`). Keycloak `ELMS #171` (ADR-019) hedef mimaridir ve Ali onayı bekler.
- 4 aşamalı shift-left CVE: `dep-precheck` → pre-push (`gitleaks` + `osv-scanner`) → PR kapısı (`shift-left-cve`: `gitleaks --all`, `osv-scanner`, `0security`, `trivy` + SBOM, `@sha256` sabit imaj) → gece `cve-rescan`.
- Sürüm doğrulama (`diffverify.py`, `releasegate.py`, `verify_gate.py`): altın veri seti SHA-256 doğrulaması, `<ts>`/`<uuid>` normalizasyonu, `.release/feature.yaml` + `.release/events.jsonl` ve özellik bazında `FeatureRolledBack` eşlik kanıtı + kanarya otomatik geri alma (`test_a6_canary_auto_rollback`).

## 2. Ürün Zihniyeti (Spotify & Amazon)

### Spotify Tarafı (Özerk Squad, Guild, Sürekli Keşif)
- **Squad & Şef Özerkliği:** Her ürün ailesi (DEN, CON, MSF, LEND, OPF, CBDC, PLT, AGAP) kendi şefine, deposuna, test paketine ve en fazla 4 canlı alt ajana sahiptir; şef bazında WIP=1 disiplini uygulanır.
- **Chapter & BDAT Guild'leri:** Mimari (Business, Data, Application, Technology) ve Güvenlik (`cicd-devsecops`) standartları tüm ailelere yatay uygulanır; her güvenlik/gate PR'ında 4 BDAT onayı zorunludur.
- **Sürekli Keşif (Raşet Döngüsü):** Ajanlar kilitli vakalar üzerinde `grok-autoresearch-ratchet` tut-veya-geri-al döngüsüyle iyileşir; yalnızca tutulmuş ve heldout'tan geçmiş iyileşmeler (`business-architect` 86.4, `tech-architect` 88.2, `con-chief` 93.9) skill setine girer.

### Amazon Tarafı (Müşteriden Geriye Çalışma, Kapılar, PR/FAQ)
- **Müşteriden Geriye Çalışma (Working Backwards):** Müşteri Ali'dir. Bitiş tanımı "PR birleşti" değil, "servis yerelde Docker Compose ile çalışıyor ve kullanıcının izlediği API/GUI yolculuk testi CI'da ve yerelde yeşil" olmasıdır.
- **Taslak PR/FAQ Özeti (Öneri — Resmi PR/FAQ Yerine Geçmez):**
  - *Basın Özeti:* "COPUR Şef Orkestratörü v1.0, Kaneo kartlarını otomatik olarak Gherkin ve KPI süzgecinden geçirip API üzerinden Hermes ve sağlıklı Gemini şeflerine dağıtarak her sürümü shift-left CVE taraması, %85+ gerçek kapsam ve altın veri seti doğrulamasıyla tek özellik geri alınabilir biçimde yerelde yayına alır."
  - *SSS:* (1) Temporal 7233 kesilir mi? Hayır, testler 7243 ve izole kuyruk kullanır. (2) API düşerse ne olur? Yalnızca 3 izinli uygulamayla maks 24 saatlik sınırlı GUI yedeği devreye girer. (3) Amazon AI DLC 10 adım sunumu bulunursa ne olur? Faz 4'te Temporal iş akışı olarak kodlanır; bulunana kadar adım adları asla uydurulmaz.
- **Girdi vs Çıktı KPI'ları:**
  - *Girdi KPI'ları:* `gherkin_valid_rate == 100%`, `dep_precheck_compliance == 100%`, `single_config_loader_violations == 0`, `mac_guard_ok_before_heavy_job == 100%`.
  - *Çıktı KPI'ları:* `coverage_lines >= 85.0%`, `inherited_missing == 0`, `critical_kev_cve == 0`, `local_ui_api_journey_green == 1`, `feature_rollback_parity == 100%`.
- **İki Yönlü vs Tek Yönlü Kapılar:**
  - *İki Yönlü Kapı (Geri Alınabilir):* API yanına sınırlı GUI yedeği eklemek, yerel AuthN'den Keycloak OIDC'ye geçmek, özellik bazlı `FeatureRolledBack`.
  - *Tek Yönlü Kapı (Ali'nin Açık Onayı Şart):* Yeni `launchd` işi kurmak, metodoloji/konuşma geçmişi silmek, sırları git'e sokmak, `$0` CI sınırını açmak, Temporal `7233` müdahalesi.

## 3. Alt Ürünler ve Yol Haritası Fazları

Önerilen modüller (yapılmadan önce `ORCH-5..7` kapsamındaki çekirdek kapatılır):
- **Kalp Atışı ve Sağlık Panosu:** `ChiefRegistry` üzerinden `effective_status` (`live | stale | deregistered`) ve bayat iş geri kuyruklama.
- **Otomatik Gherkin Tamamlayıcı:** `ORCH-8` (eski `DEN-109`) gibi kartlara eksik Gherkin/KPI ekleme yardımcısı.
- **Shift-Left CVE & Sürüm Kapısı (`VerificationGate`):** `0security`, `osv-scanner`, `trivy`, SBOM, `@sha256` imaj sabitleme, `diffverify` ve `kpi.py` tek doğrulama özeti.
- **Hermes Köprüsü:** API-öncelikli iş emri/alındı akışı (`127.0.0.1:8770`) ve sınırlı 24 saatlik GUI yedeği.
- **Artifact Steward:** Yaşam döngüsü olaylarında temizlik; gece taraması yalnızca güvenlik ağı; metodoloji asla silinmez.

## 4. MVP Yaklaşımı ve Faz Çıkış Kapıları (5–7 Aralık Modeliyle)

- **MVP-1..2:** Altı ailede birleşti (`DEN`, `CON`, `MSF`, `LEND`, `OPF`, `CBDC`).
- **MVP-3:** `DEN` hariç beş ailede birleşti (`DEN #25` 8 Aralık'ta birleşti).
- **MVP-4:** `MSF`, `LEND`, `OPF` birleşti; `CBDC #160`, `CON EV-J4-CAPTURE` ve `DEN` açıkta.

### Orkestratör Ürünü Yol Haritası Fazları

| Faz | Kapsam | Güvenlik / CVE / Verifikasyon / Sürüm Çıkış Kapısı |
|---|---|---|
| **Faz 0 (ORCH-1..4 — Şimdi)** | 4 koruma belgesinin analizi, NFR-01..10 ve DDD/Spotify/Amazon tamamlaması (`docs/guardrails`, PR #7) | `test_docs_architecture.py`, `test_repo_hygiene.py`, `bin/ci-security.sh` (`gitleaks`, `osv`, `trivy fs`), `check-no-build-artifacts.sh` çıkış `0`; analiz bitmeden kod yazılmaz |
| **Faz 1 (ORCH-5..7 — Sıradaki)** | `hermes.py`, `chiefs/registry.py` (`effective_status` + `sweep_stale`), `chiefs/handoff.py`, `verify_gate.py`, kimlik doğrulamalı/RBAC API (`8770` + `8765`), `chief-orch-intake:local` | Önce RED testler; `coverage_lines >= 85.0%`, `inherited_missing == 0`, `critical_cve == 0`, `@sha256` imaj doğrulaması, `diffverify` sürüm doğrulama testi yeşil, yerel `8770` sağlık/RBAC yolculuk testi yeşil, `DELIVERABLE-ORCH.md` ve PR #8 |
| **Faz 2 (ORCH-8 & Aile Dönüşü — Ali Bağımlılığı)** | Yeni Hermes Gemini anahtarı (Ali), `-q` dışı onay, `ORCH` Kaneo RBAC üyeliği, `den-chief` canlı kalp atışı & 6+ aile şefinin (`CON`, `MSF`, `LEND`, `OPF`, `CBDC`, `PLT`, `AGAP`) kayda dönüşü | `den-chief` TTL `<= 900s`, 9 bekleyen brifingin API üzerinden teslimi, `kaneo_assign` `403` hatasının giderilmesi |
| **Faz 3 (Otonom AI DLC & Keycloak)** | Bulunan 10 adımlı Amazon AI DLC Temporal iş akışı, Keycloak OIDC PKCE (`ELMS #171` ADR-019), Artifact Steward yaşam döngüsü temizliği, Chief Arena tam UI | OIDC JWKS doğrulaması, PQC hibrit ML-KEM kapısı (31 Mar 2027 hedefi), 4 BDAT onayıyla otonom şefler arası döngü |

### ORCH-1..8 Kart Bağımlılık ve Çıkış Kapısı Tablosu

| Kart | Faz | Kapsam | Sorumlu | Engel / Bağımlılık | Çıkış Kapısı |
|---|---|---|---|---|---|
| `ORCH-1` | Faz 0 | `PRD-Details.md` + 6 diyagram | PLT Şefi | `ORCH` MCP `403` (raporla) | PR #7 yeşil + `test_guardrails_docs` |
| `ORCH-2` | Faz 0 | `PRD-Implementation.md` + 4 diyagram | PLT Şefi | `ORCH-1` | PR #7 yeşil + kök neden matrisi tam |
| `ORCH-3` | Faz 0 | `RACI-Matrix.md` + `raci-class` | PLT Şefi | `ORCH-2` | PR #7 yeşil + PLT/DEN sınırı net |
| `ORCH-4` | Faz 0 | `Product-Roadmap.md` + `product-roadmap` | PLT Şefi | `ORCH-3` | PR #7 yeşil + fazlar senkron |
| `ORCH-5` | Faz 1 | DDD Implementasyon (`hermes`, `sweep_stale`, `handoff`, `verify_gate`, `8770`) | PLT / Gemini Şefleri | **`ORCH-1..4` zorunlu ön koşul** + PR #8 kararı | RED testler + birim/fonksiyonel yeşil |
| `ORCH-6` | Faz 1 | TDD, `coverage >= 85%`, `manifest`, CVE & `diffverify` testleri | PLT / DevSecOps | `ORCH-5` | `bin/measure.sh` `met` + `ci-security` `0` |
| `ORCH-7` | Faz 1 | Yerel Docker Compose (`8770`, `read_only: true`, kasa tokenı) & UI/API yolculuğu | PLT Şefi | `ORCH-5`, `ORCH-6` | `DELIVERABLE-ORCH.md` + canlı yolculuk yeşil |
| `ORCH-8` | Faz 2 | Eski `DEN-109` orkestratör kartı (`to-do`, Gherkin eklenecek) | PLT / Orkestratör | `ORCH-1..4` + `ORCH` RBAC + Hermes anahtarı | Gherkin tam + sağlıklı şef teslimi |

## 5. Yol haritası diyagramı

![Şef orkestratörü ürün yol haritası](diagrams/product-roadmap.svg)

## Fonksiyonel Olmayan Gereksinimler (Yol Haritası Kabul Hedefleri)

| NFR ID | Alan | Yol Haritası Hedefi | Ölçüt / Kapı |
|---|---|---|---|
| `NFR-01` | Güvenlik & RBAC | Yerelde PBKDF2/Bearer/RBAC/CSRF, hedefte Keycloak OIDC (`ELMS #171`); sırlar kasada, logda maskeli | `auth=401`, `rbac=403`, `gitleaks=0` |
| `NFR-02` | CVE & Tedarik Zinciri | `dep-precheck` + pre-push + `shift-left-cve` PR + gece `cve-rescan` + `@sha256` imaj sabitleme | `critical_kev == 0`, `unpinned_images == 0` |
| `NFR-03` | Verifikasyon & TDD | Önce RED, kümülatif manifesto, kilitli grader (`acceptance.sha256`), gerçek kapsam | `coverage >= 85.0%`, `inherited_missing == 0` |
| `NFR-04` | Sürüm Doğrulama | Altın veri setiyle `diffverify`, `.release/feature.yaml` + `.release/events.jsonl`, `FeatureRolledBack`, kanarya | `dataset_sha_ok == 1`, `unexpected_diffs == 0` |
| `NFR-05` | Mac Kaynak Güvenliği | `mac_guard.sh`, 8 GB Docker sınırı, worker `< 1 GiB`, Temporal `7233` asla yeniden başlatılmaz | `mac_guard ok:true`, `temporal_7233_restarted == 0` |
| `NFR-06` | Konteyner & Tek Config | Tüm değişkenler `config.py`'de; macOS-bağımsız konteyner + Temporal; izinsiz `launchd` yok | `config_violations == 0`, `new_launchd == 0` |
| `NFR-07` | `$0` CI & Prompt Ekonomisi | Yalnızca `self-hosted` koşucular; ADR-024 model yönlendirme; ADR-026 önbellek ön eki & rollover | `hosted_runners == 0`, `subagents_per_chief <= 4` |
| `NFR-08` | Denetim & Zaman | Hash zincirli JSONL (`chiefs`, `intake`, `hermes`, `kaneo-assign`); UTC→GST (`+4h`) | `audit_chain_broken == 0` |
| `NFR-09` | TTL Sağlık & API-Öncelik | `900s` TTL + bayat iş requeue; API birincil + maks 24h 3-uygulama GUI yedek | `allowlist_ttl_s <= 86400` |
| `NFR-10` | Silmeme & Handoff | Metodoloji, skills, rules, briefs, ADR ve konuşma geçmişi (9 Ara 12:08 kuralı) asla silinmez | `protected_deletions == 0` |

## Kabul Kriterleri (Gherkin) ve KPI'lar — ORCH-4

```gherkin
Özellik: ORCH-4 Product-Roadmap fazları, ORCH-1..8 bağımlılıkları ve yol haritası diyagramı uyumludur
  Senaryo: Yol haritası belgesi açık çelişkileri gizlemez ve product-roadmap.puml ile eşleşir
    Diyelim ki docs/guardrails/Product-Roadmap.md ve diagrams/product-roadmap.puml mevcut
    Eğer tests/unit/test_guardrails_docs.py çalıştırılırsa
    O zaman Faz 0..3 belge ve diyagramda birebir eşleşir ve eski Faz 4/5 ile DEN-109 kalmaz
    Ve ORCH-5, ORCH-6, ORCH-7, ORCH-8 kartlarının ORCH-1..4 kapısına bağlı olduğu doğrulanır
```

| KPI | Hedef | Doğrulama |
|---|---|---|
| Belge–diyagram faz uyumu (`Faz 0..3`) | `%100` (eski `Faz 4/5` = `0`) | `tests/unit/test_guardrails_docs.py` |
| `ORCH-1..8` bağımlılık kapsama oranı | `8 / 8` kart | `Product-Roadmap.md` tablosu |
| Açık çelişki şeffaflığı (gizlenen çelişki) | `0` | 5 açık çelişki kaydı |

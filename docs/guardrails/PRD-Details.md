# PRD-Details

Durum: koruma belgesi (analiz ve eksik tamamlama: `ORCH-1`, eski `DEN-110`). Ali 10 Aralık 2026 12:00 Dubai'de bu belgelerin `COPUR/chief-orchestrator` deposuna konmasını seçti. Ölçüm zamanı: 10 Aralık 2026, 11:25 Dubai; ORCH göçü güncellemesi: 10 Aralık 2026, 12:30 Dubai; PLT şefi çapraz denetim tamamlaması: 11 Aralık 2026, 10:55 Dubai.

## Amaç

Bu belge, 30 Kasım–10 Aralık 2026 arasında orkestratör ve Gemini şefleri için yapılan işi, konuşma geçmişi ve handoff kayıtlarından çıkarılan fonksiyonel olmayan gereksinimleri (NFR-01..NFR-10) ve bundan çıkan koruma kurallarını toplar. 30 Kasım'dan beri yapılan işlerin tam envanteri derlenmektedir; bu sürüm `f01ac88` ve `fdd8622` üzerine yapılan çapraz denetimle tespit edilen eksikleri kapatır.

## Tespit Edilen Eksikler (f01ac88 / fdd8622 Analizi)

İlk taslak (`f01ac88`) ile 30 Kasım–10 Aralık arasındaki gerçek depo, Kaneo ve handoff kayıtları karşılaştırıldığında aşağıdaki eksikler tespit edildi ve bu belgede tamamlandı:

1. **Kaneo `ORCH` Projesi ve Kart Göçü Senkronizasyonu:** İlk taslakta "Kaneo'da ayrı bir orkestratör projesi yok" ifadesi vardı; 10 Aralık 12:26–12:29 Dubai kararıyla (`Kaneo-ORCH.md`) `ORCH` projesi (`u1opi2ouhqw9sotunoks4yvy`, çalışma alanı `COPUR Portfolio & EA Observability`) açıldı, `DEN-109` → `ORCH-8`, `DEN-110..114` → `ORCH-1..5` taşındı ve `ORCH-6`/`ORCH-7` eklendi. Ancak `ORCH` projesi için ajan MCP sunucularına (`kaneo-cicd-portfolio`, `kaneo-prt`, `kaneo-eao`) henüz proje üyeliği/RBAC verilmediği için MCP çağrıları `403 FORBIDDEN` dönmektedir.
2. **Güvenlik ve RBAC Derinliği Eksikliği:** PBKDF2-SHA256 yerel kimlik doğrulama (`310000` iterasyon), `HttpOnly; SameSite=Strict` oturum çerezi, `X-CSRF-Token`, ajan bazlı SHA-256 taşıyıcı token'lar (`chief.orch.intake-mcp-tokens`, `chief.orch.chief-tokens`), varsayılan red (`default-deny`) RBAC rolleri (`viewer` < `release-manager`; `intake.read`/`intake.submit`/`intake.admin`; `chief.self`/`orchestrator.admin`), geri döngü (`127.0.0.1`) bağlama zorunluluğu ve ADR-015..020 PQC hibrit ML-KEM yönetişimi eksikti.
3. **CVE ve Tedarik Zinciri Tarama Ayrıntısı Eksikliği:** 4 aşamalı shift-left hattı (`dep-precheck` → pre-push `gitleaks`+`osv-scanner` → PR kapısı `shift-left-cve` → gece `cve-rescan`), güncel açık bulgular (`n8n-mcp` mongodb `GHSA-qmhq-mh7j-xr7c`, `tar` x3, `daily-news-agent` `cross-spawn`/`ws`, PLT runner imajı `41 critical / 569 high`, CON PR #11/#6 `gitleaks` hatası) ve `cvedetector` vs `kind + trivy` çelişkisi belgede ayrı başlık olarak yer almıyordu.
4. **Verifikasyon ve Sürüm Doğrulama (Version Verification) Eksikliği:** `diffverify.py` (SHA-256 korumalı altın veri seti üzerinde eski-yeni paket karşılaştırması ve `<ts>`/`<uuid>` normalizasyonu), `releasegate.py` (`.release/feature.yaml` + hash zincirli `.release/events.jsonl`), `kpi.py` (gerçek dal/satır kapsamı `>= %85`, `inherited_missing == 0`, `id_collisions == 0`), `acceptance.sha256` kilitli grader doğrulaması ve `test_a6_canary_auto_rollback` kanarya geri alma kapısı eksikti.
5. **Ölçülebilir Handoff NFR Kataloğu Eksikliği:** 7–10 Aralık `handoff.md`, `handoff-2026-12-10_1152-GST.md`, `handoff-report-20261210.md`, `RULES-COMMON.md` v2, ADR-015..026 ve `intentions/*` dosyalarındaki tüm NFR'ler ölçülebilir hedef ve doğrulama kanıtıyla (`NFR-01`..`NFR-10`) tablolaştırılmamıştı.
6. **Hermes `-q` Modu Onay Engeli:** `handoff-report-20261210.md` kanıtına göre Hermes yalnızca Gemini anahtarı (`HTTP 400`) yüzünden değil, aynı zamanda tek sorgu (`-q`) modunda `computer_use click` onay reddi yüzünden de Antigravity GUI kontrolünü tamamlayamamıştır.
7. **`config/orchestrator.yaml` Yapılandırma Eksikleri:** `kaneo.expected_owners` (satır 79–85) yalnızca `CON`, `ELMS`, `PLT`, `OPF`, `MSF`, `DEN` projelerini içerir; `ORCH` (`u1opi2ouhqw9sotunoks4yvy`) kayıtlı değildir. `repos:` (satır 68) `plt` ailesini `COPUR/n8n-mcp` olarak eşler ve `COPUR/chief-orchestrator` eksiktir. `profiles.live.intake.sources.kaneo.projects` yalnızca `[DEN]` okur.
8. **Konteyner `read_only: true` Sertleştirme Boşluğu:** `deploy/intake/compose.yaml` şu an `user: "10001:10001"`, `cap_drop: [ALL]`, `no-new-privileges:true`, `tmpfs`, `mem_limit: 512m`, `cpus: 1` ve `/healthz` sağlık denetimi tanımlar; ancak `read_only: true` henüz eklenmemiştir ve `deploy/intake/Dockerfile` içinde `HEALTHCHECK NONE` yazılıdır (`ORCH-7` kapsamına alınmıştır).
9. **11 Aralık Canlı Durum & Erken PR #8 Uyarısı:** `den-chief` son kalp atışı (`2026-12-10T00:32:54Z` / `04:32:54 GST`) artık >30 saat bayatlamış olmasına karşın `chiefs.json` içinde `status: "live"` görünmektedir. Yerel Docker'da 10 Aralık öğleden sonra `chief-orch-intake-intake-http-1` (`7831f44236d2`, `127.0.0.1:8770`, sağlıklı) ve `chief-orch-java-chief-orch-java-1` (`d391d5cd452e`, `127.0.0.1:8780`, sağlıklı) ayağa kaldırılmıştır; ancak `ORCH-1..4` analizleri tamamlanmadan açılan PR #8 (`feature/ddd-orchestrator-product` `@4069849`, `shift-left-security` FAIL — 6 `gitleaks` `generic-api-key` bulgusu ve plansız Java 26 yığını) bekletilmektedir. Chief Arena `127.0.0.1:8765` hâlâ kapalıdır ve `docs/guardrails` / `main` üzerinde `8770` için `/api/hermes/*` uçları henüz yoktur.
10. **Diyagram Senkronizasyonu ve TDD Test Eksikliği:** `91a5485` commit'i yalnızca metni güncellemiş, `docs/guardrails/diagrams/*.puml`/`.svg` dosyalarını ve otomatik doğrulama testini eklememiştir; bu eksiklik `tests/unit/test_guardrails_docs.py` ve yeniden üretilen SVG diyagramlarla kapatılmıştır.

## 30 Kasım – 10 Aralık Kronolojik Envanter Özeti

| Tarih (GST / Asia-Dubai) | Kaynak / Olay | Doğrulanmış Çıktı ve Durum |
|---|---|---|
| 30 Kas 2026 | İlk şef taraması | Ayrı bir şef iş envanteri bulunamadı; sohbet kayıtları 4 Aralık'ta başlar. |
| 5–7 Ara 2026 | MVP-1..4 ve Raşet kurulumu | MVP-1/2 (6 aile), MVP-3 (5 aile, DEN hariç), MVP-4 (MSF, LEND, OPF birleşti; CON/CBDC/DEN açık). 10 ajan için `grok-autoresearch-ratchet` kuruldu. |
| 6 Ara 2026 | Mimari Kararlar (ADR-015..026) & `kaneo-gh` | PQC kapıları (015–020), ücretsiz yerel CI (021), kümülatif regresyon (022), kilitli grader (023), model yönlendirme (024), disk/launchd sınırı (025), Gemini prompt önbellekleme (026) kabul edildi. |
| 8 Ara 2026 | DEN #25 ve `.gitignore` sertleştirmesi | DEN #25 (`edc2206a`, %90.54 kapsam) ve 19 repoda `.gitignore` + kimlik bilgisi temizliği birleşti. |
| 9 Ara 2026 | `chief-orchestrator` PR #1–#5 ve `shift-left` | PR #1 mimari, PR #2 çok kaynaklı intake, PR #3 canlı DEN dağıtımı, PR #4 Kaneo sayfalama, PR #5 poll sınırı (`a94878bd`, 826 test, %96.69 kapsam). `RULES-COMMON.md` v2 shift-left CVE kuralı ve 19:44 "yalnızca orkestratör + Gemini şefleri" kuralı kondu. PR #6 (`feature/family-merge-gate`) açıldı. |
| 10 Ara 2026 (01:20–12:29) | API-to-Hermes, `ORCH` projesi & PR #7 | 10:56 GUI yasağı kalktı (API birincil, sınırlı GUI yedek). 11:18 `[ORCH-IMPL]` açıldı. 12:00 `docs/guardrails` (PR #7) seçildi. 12:26–12:29 `ORCH` projesi (`u1opi2ouhqw9sotunoks4yvy`) açılarak `ORCH-1..8` oluşturuldu/taşındı. |

## Mevcut durum (10 Aralık 2026, 12:30 Dubai)

- **Kaneo `ORCH` Projesi:** Orkestratör kartları `ORCH` projesine taşındı (`ORCH-1..8`, çalışma alanı `COPUR Portfolio & EA Observability`). Canlı intake profili hâlâ yalnızca `DEN` `to-do` kartlarını okur (`profile_by_queue.chief-den`); `ORCH` için intake kaynağı ve MCP proje üyeliği henüz tanımlanmamıştır (`403 FORBIDDEN` beklemede).
- **DEN-107 (Canlı Sonda):** "[orchestrator probe] live DEN dispatch E2E (no code change)" 9 Aralık 17:06'da `den-chief`'e dağıtıldı ve `reported_no_pr` ile tamamlandı; kart hâlâ `to-do` kolonunda.
- **ORCH-8 (eski DEN-109):** Orkestratör implementasyon kartı `to-do` ve atanmamış. Önceki intake denemesinde Gherkin kabul kriteri eksikliği nedeniyle `needs_refinement` ile geri döndü.
- **Servis ve Kasa Durumu:** Dış API `127.0.0.1:8770` kapalı; imaj `chief-orch-intake:local` henüz derlenmemiş; keychain kaydı `chief.orch.intake-mcp-tokens` yok; Chief Arena `127.0.0.1:8765` kapalı.
- **Çekirdek Altyapı:** Temporal `127.0.0.1:7233` (`chief-orch-temporal`) ve test Temporal'ı `127.0.0.1:7243` (`chief-orch-acc-temporal`) ile Kaneo `127.0.0.1:5173` çalışır durumda. Temporal `7233` kesinlikle yeniden başlatılmaz.
- **Şef Kaydı (`chiefs.json`):** Kayıtlı tek şef `den-chief` (aile `DEN`), kayıtta `status: "live"` görünüyor; ancak son kalp atışı 10 Aralık 00:32:54 UTC (04:32:54 Dubai), TTL `900` saniyenin çok üzerinde (~8 saat) olduğu için fiilen sağlıksızdır (`stale`). Sağlıksız şefe iş verilmez.
- **Onaylı LaunchAgent'lar:** `com.copur.chief-orch.den` ve `com.copur.chief-orch.security-cve` onaylıdır (`~/grok-handover/worktrees/chief-orch-runtime`, `bc60152`). Yeni launchd işi Ali'nin açık onayı olmadan kurulmaz.
- **Hermes Durumu:** GUI görevleri `t_d194d72d` ve `t_f8bcdf42` bloklu (Google AI Studio: `HTTP 400, API key not valid`). Ayrıca `-q` tek-sorgu kipinde `computer_use click` onay engeli vardır (`handoff-report-20261210.md`).
- **Diğer Şefler:** 6 Aralık listesindeki `CON`, `MSF`, `LEND`, `OPF`, `CBDC`, `PLT` şefleri canlı orkestratör kaydında yoktur; `AGAP`, `FBX`, `DEC`, `XBF` için yeni şef üretilmemiştir.

## Çalışma modeli

5–7 Aralık modeli: her ürün ailesinin tek şefi vardır; Engineering Lead uygulama kodu yazmaz (yalnızca niyet, bellek ve skill-map dosyaları üretir), işi dağıtır ve takip eder; işi Gemini şefleri yapar. 9 Aralık 19:44'ten beri yazılım geliştirme yalnızca orkestratör ve Gemini şefleri üzerinden yürür.

Raşet döngüleri (`grok-autoresearch-ratchet`): ajanlar kilitli bir ölçüt üzerinde tut-veya-geri-al döngüsüyle iyileşir. Tutulan iyileşme ajanın skill setine girer; döngü yalnızca skill dosyasını değiştirir, test vakalarını ve değerlendiriciyi değiştiremez.

## Güvenlik Mimarisi

- **Kimlik Doğrulama (AuthN):**
  - Chief Arena (`127.0.0.1:8765`, `src/orchestrator/auth.py`, `web.py`): yerel modda macOS Keychain'den (`chief.orch.web-users`) okunan PBKDF2-SHA256 (`310.000` iterasyon, sabit zamanlı `hmac.compare_digest` + bilinmeyen kullanıcıda sahte hash) doğrulama; hedef mimaride Keycloak (`ELMS` realm, Authorization Code + PKCE `S256`, `ELMS #171` / ADR-019 onay bekliyor).
  - Intake HTTP/MCP (`127.0.0.1:8770`, `src/orchestrator/intake/mcp.py`, `server.py`) ve Chief Gateway (`src/orchestrator/chiefs/gateway.py`): istemci/şef başına yalnızca SHA-256 özeti kasada saklanan (`chief.orch.intake-mcp-tokens`, `chief.orch.chief-tokens`) Bearer token doğrulaması (`hmac.compare_digest`).
- **Yetkilendirme (RBAC — Varsayılan Red / Default-Deny):**
  - Web GUI: `viewer` (`read`, `intake.read`) < `release-manager` (`read`, `plan`, `intake.read`, `intake.submit`).
  - Intake MCP/HTTP: `intake.read`, `intake.submit`, `intake.admin`.
  - Chief Gateway: `chief.self` (yalnızca kendi kimliğiyle kayıt/kalp atışı/iş çekme), `orchestrator.admin`.
  - Kaneo istemcisi (`kaneo_assign.py`): izin verilen tek uçlar `GET /api/task/{taskId}` ve `PUT /api/task/assignee/{taskId}`; beklenen proje sahibi dışına atama ve atama kaldırma (`null`) reddedilir.
- **Oturum, Ağ ve Gizlilik:** `HttpOnly; SameSite=Strict` çerezler, mutasyonlarda zorunlu `X-CSRF-Token`, sıkı CSP (`default-src 'self'; frame-ancestors 'none'`), yalnızca loopback (`127.0.0.1`) dinleme ve `Origin` denetimi. Tüm sırlar `src/orchestrator/mask.py` üzerinden maskelenir; git ve loglarda düz metin token/anahtar bulunamaz.
- **Hermes Sınırlı Masaüstü Kısıtı:** Hermes sınırlı modda yalnızca `Antigravity`, `Antigravity IDE` ve `Docker Desktop` uygulamalarına erişebilir; yetki listesi en fazla 24 saat (`86400 s`) geçerlidir ve süresi dolduğunda kesinlikle sınırsız moda geçilmez.
- **Kuantum Sonrası Kriptografi (PQC):** ADR-015..020 uyarınca hibrit `ML-KEM` kabul edilir, eski Kyber taslağı reddedilir; 31 Mart 2027'de genel/iş ortağı girişlerinde engelleyici kapıya dönüşür.

## CVE ve Tedarik Zinciri Güvenliği

Dört aşamalı shift-left ve sürekli tarama zorunludur (`RULES-COMMON.md` v2, `bin/ci-security.sh`):

1. **Bağımlılık Ekleme Öncesi (`bin/dep-precheck`):** Herhangi bir npm/PyPI/Go/Maven/Cargo paketi eklenmeden veya yükseltilmeden önce çalıştırılır; bilinen `HIGH`/`CRITICAL` bulguda çıkış kodu `1` verir ve paket eklenmez.
2. **Push Öncesi Yerel Kanca (`pre-push`):** `gitleaks` + `osv-scanner` çalışır; `--no-verify` kullanımı kesinlikle yasaktır.
3. **PR Kapısı (`shift-left-cve`, `bin/ci-security.sh`):**
   - `gitleaks git --log-opts="--all" --redact`: tüm commit geçmişinde sır taraması.
   - `osv-scanner`: kilit dosyalarında (`requirements.txt`, `requirements-dev.txt`, `package-lock.json`) zafiyet taraması.
   - `0security` fark taraması: yeni eklenen kodda komut enjeksiyonu ve güvenlik açığı engeli.
   - `trivy fs` ve `trivy image` + SBOM: `CRITICAL` ve `CISA KEV` bulguları birleştirmeyi durdurur.
   - **Konteyner Sertleştirme:** Tüm temel imajlar `@sha256:` özetiyle sabitlenir (`:latest` ve sürümsüz etiket yasak), `USER` non-root (`10001`), `cap_drop: [ALL]`, `no-new-privileges:true`, `tmpfs` (ve `ORCH-7` ile hedeflenen `read_only: true` + `Dockerfile` dışı compose `/healthz`), `mem_limit` ve `cpus` sınırları tanımlanır. Not: `deploy/intake/compose.yaml` üzerinde `read_only: true` henüz tanımlı değildir.
4. **Gece Yeniden Tarama (`com.copur.chief-orch.security-cve`):** Temporal `CveRescanWorkflow` ana dal ve çalışan imajları gece yeniden tarar.
5. **Bilinen Açık Bulgular ve Çelişki Notu (10 Aralık 11:52 GST):** `n8n-mcp` (`mongodb` `GHSA-qmhq-mh7j-xr7c` kritik, `tar` x3 yüksek), `daily-news-agent` (`cross-spawn`, `ws` yüksek), PLT runner imajı (`41 critical / 569 high`), `EV_PNC_pilot-analytics` #11 ve `EV_PNC_infra` #6 (`gitleaks` kırmızı). Not: `cvedetector` ve `kind + trivy` konusunda belgeler arası çelişki sürmektedir; geçici kind/trivy kapısı aktif korunur.

## Verifikasyon ve TDD Kapıları

- **TDD Zorunluluğu:** Her özellik ve hata düzeltmesi önce başarısız test (RED kanıtı) ile başlar, ardından en küçük çalışan kod (GREEN) ve refaktör gelir. Hiçbir test silinemez, atlanamaz (`skip`) veya zayıflatılamaz.
- **Gerçek Kapsam (`bin/measure.sh`, `src/orchestrator/kpi.py`):** `.coveragerc` üzerinde `omit` veya `# pragma: no cover` eklenmeden gerçek satır/dal kapsamı **`>= %85.0`** olmak zorundadır.
- **Kümülatif Regresyon Manifestosu (`regression/chief-orch.manifest`, ADR-022):** Yeni test kimlikleri eklenir, mevcut tek bir test kimliği bile çıkarılamaz (`inherited_missing == 0`, `id_collisions == 0`).
- **Kilitli Grader Bütünlüğü (`acceptance.sha256`, ADR-023):** `tests/acceptance/` altındaki kilitli dosyaların SHA-256 özetleri doğrulanır (`locked_tests_unmodified == true`).
- **İzole Temporal ve Çoklu Mimar Onayı:** Kabul testleri canlı `127.0.0.1:7233` yerine `127.0.0.1:7243` ve yalıtılmış kuyruklar (`chief-measure-$$`, `chief-acceptance-$$`) üzerinde koşar. Birleştirme yalnızca güncel `headRefOid` üzerinde 4 BDAT mimar onayı ve tam SHA `--match-head-commit` ile yapılır.
- **Bitiş Tanımı (Amazon Standardı):** Birleştirilmiş PR tek başına bitmiş sayılmaz; servisin yerelde çalışması ve kullanıcının izlediği uçtan uca API/GUI yolculuk testinin yeşil olması şarttır.

## Sürüm Doğrulama (Version Verification) ve Özellik Bazlı Geri Alma

- **Diferansiyel Sürüm Doğrulama (`src/orchestrator/diffverify.py`):**
  - Altın veri setleri (`dataset.yaml` + `inputs.jsonl`) değişmezdir; yükleme sırasında `sha256` doğrulanır (`DatasetError` ile kurcalama engellenir).
  - Eski ve yeni paket sürümleri aynı altın girdiler üzerinde çalıştırılır; zaman damgaları (`<ts>`) ve UUID'ler (`<uuid>`) ile beyan edilen uçucu alanlar (`<volatile>`) normalize edilir.
  - Değişmemiş (`unchanged`) özellikler birebir eşit çıktı vermelidir; yalnızca değişen (`changed`) özellikte beklenen fark dosyasında (`expected-diff`) beyan edilen farklara izin verilir.
- **Yayın Bildirgesi ve Hash Zincirli Olay Günlüğü (`src/orchestrator/releasegate.py`, `export.py`):**
  - Her uygulama PR'ı `.release/feature.yaml` (`{id, change: added|changed|removed, tests, paths}`) ve deterministik dışa aktarılan hash zincirli `.release/events.jsonl` taşımalıdır.
- **Özellik Bazlı Bağımsız Geri Alma (`FeatureRolledBack`) ve Kanarya (`canary.py`):**
  - Bir özellik geri alındığında yalnızca o özellik önceki sürümüne döner; diğer özellikler ve önceki sürüm çıktısı korunur. Kanarya doğrulaması hata yakaladığında otomatik geri alma (`test_a6_canary_auto_rollback`) tetiklenir.
- **Tek Yapılandırma Yükleyici (`src/orchestrator/config.py`):** `tests/unit/test_repo_hygiene.py` testi, `config.py` dışında hiçbir orkestratör modülünün doğrudan `os.environ` / `os.getenv` okumadığını doğrular.

## Kurallar

- Orkestratör işinin Kaneo kartları `ORCH` projesinde açılır, `DEN` projesinde açılmaz (`Kaneo-ORCH.md`). Ali, 10 Aralık 2026 12:26 Dubai.
- API öncelikli dağıtım; API çalışmazsa sınırlı Hermes GUI yedek olabilir (10 Aralık 10:56 kararı).
- Disk temizliği olay bazlıdır; bu iş sırasında disk temizliği yapılmaz.
- Metodoloji dosyaları, skills, rules, briefs, ADR ve konuşma geçmişi asla silinmez.
- Temporal `127.0.0.1:7233` yeniden başlatılmaz; `~/kaneo-pm-work` klasörüne dokunulmaz.
- Yeni `launchd` işi Ali'nin açık onayı olmadan kurulmaz; sırlar git'e girmez.
- Gereksiz ajan kapatılmadan önce SHA-256 doğrulamalı handoff dosyası yazılır.

## Diyagramlar

### API üzerinden dağıtım

![API üzerinden iş dağıtımı](diagrams/prd-details-api.svg)

### Hermes GUI yedeği

![Hermes GUI yedek yolu](diagrams/prd-details-hermes.svg)

### Şefin Kaneo'dan iş alması

![Şefin Kaneo'dan iş alması](diagrams/prd-details-kaneo.svg)

### Ajan handoff ve kapatma

![Ajan handoff ve kapatma](diagrams/prd-details-handoff.svg)

### 8770 API hatası

![8770 API hatası](diagrams/prd-details-8770.svg)

### Sınıf diyagramı

![Orkestratör koruma modeli](diagrams/prd-details-class.svg)

## Fonksiyonel Olmayan Gereksinimler (NFR Kataloğu — Handoff ve Konuşma Geçmişi)

| ID | Kategori | Gereksinim | Ölçülebilir Hedef | Doğrulama Yöntemi | Kaynak |
|---|---|---|---|---|---|
| `NFR-01` | Güvenlik & AuthN/RBAC | Tüm HTTP, MCP ve Web arayüzlerinde kimlik doğrulama + varsayılan red RBAC; sırlar kasada ve logda maskeli | `unauth == 401`, `unauthorized_role == 403`, git'te `0` sır, `100%` loopback/CSRF/SameSite=Strict | `test_auth_units.py`, `test_repo_hygiene.py`, `gitleaks` | `handoff.md`, `RULES-COMMON.md`, `auth.py`, `web.py` |
| `NFR-02` | Shift-Left CVE & Tedarik Zinciri | Bağımlılık öncesi, pre-push, PR kapısı (`osv`, `gitleaks`, `0security`, `trivy`, SBOM) ve gece tarama; `@sha256` sabit imaj | `0` CRITICAL/KEV CVE, `0` `:latest` veya sabitsiz imaj, UID `10001`, `cap_drop: [ALL]` | `bin/ci-security.sh`, `trivy image`, `cvedetector-scan` / `verify_gate.py` | `RULES-COMMON.md` v2, `handoff-2026-12-10_1152-GST.md`, `deploy/intake/Dockerfile` |
| `NFR-03` | Verifikasyon & TDD | Önce başarısız test (RED), test silmeme/zayıflatmama, kilitli grader koruması, gerçek kapsam | `coverage_lines >= 85.0%`, `inherited_missing == 0`, `skipped == 0`, `id_collisions == 0`, `locked_tests_unmodified == true` | `bin/measure.sh`, `orchestrator.kpi`, `acceptance.sha256` | `ADR-022`, `ADR-023`, `handoff.md`, `kpi.py` |
| `NFR-04` | Sürüm Doğrulama & Geri Alma | Altın veri setiyle diferansiyel karşılaştırma, `.release/feature.yaml` + hash zincirli olaylar, özellik bazlı geri alma | Golden SHA-256 eşleşmesi `%100`, beklenmeyen fark `== 0`, kanarya otomatik geri alma yeşil | `diffverify.py`, `releasegate.py`, `test_a6_canary_auto_rollback`, `verify_gate.py` | `orch-memory-rules-20261210.md`, `diffverify.py`, `releasegate.py` |
| `NFR-05` | Kaynak Güvenliği & Host Koruması | Ağır işlerden önce `mac_guard.sh`; Docker 8 GB sınırı; disk/swap koruması; Temporal 7233 korunur | `mac_guard ok:true` (`load1 <= 80`, `free >= 25%`), konteyner `<= 512m / 1 CPU`, worker RSS `< 1 GiB`, `temporal_7233_restarted == 0` | `mac_guard.sh`, `test_a4_rss_under_1gib`, `docker stats` | `ADR-025`, `mac-resource-safety`, `handoff-2026-12-10_1152-GST.md` |
| `NFR-06` | Platform Bağımsızlık & Tek Config | macOS-bağımsız konteyner + Temporal koreografisi; tek yapılandırma yükleyici (`config.py`); izinsiz `launchd` yok | `config_violations == 0`, yeni `launchd` işi `== 0`, OS kodu yalnızca adaptör arkasında | `test_config_units.py`, `test_repo_hygiene.py`, `compose.yaml` | `orch-memory-rules-20261210.md`, `ADR-025` |
| `NFR-07` | Maliyet ($0 CI) & Prompt Ekonomisi | GitHub `$0` harcama sınırı (`self-hosted` koşucular); ADR-024 model seçimi; ADR-026 önbellek ön eki ve devir | Ücretli runner `== 0`, canlı alt ajan `<= 4 / şef`, rollover eşiği `2 MB / 5000 satır` | `test_repo_hygiene.py` (`test_ci_uses_self_hosted_runners_only`), `ADR-024/026` | `ADR-021`, `ADR-024`, `ADR-026`, `handoff.md` |
| `NFR-08` | Gözlemlenebilirlik & Denetim | Değiştirilemez hash zincirli JSONL denetim kayıtları; Kaneo kart protokolü (`START/PROGRESS/DONE`); UTC→GST (`+4h`) doğruluğu | Hash zinciri doğrulaması `%100`, `agent_scorecard` uyumu, log rotasyonu `<= 5 MB x 3` | `export.verify_text`, `chiefs/audit.jsonl`, `hermes/audit.jsonl`, `agent_scorecard.py` | `handoff.md`, `kaneo-card-protocol`, `chief-onboarding.md` |
| `NFR-09` | Güvenilirlik, Sağlık/TTL & Dağıtım | Temporal işçi kesintisinde kaldığı yerden devam; şef TTL (`900 s`) ve bayat iş yeniden kuyruklama; API-öncelikli + 24h sınırlı GUI | `heartbeat_ttl_s == 900`, bayat şefe dağıtım `== 0`, GUI allowlist `<= 3` uygulama ve `<= 86400 s` | `test_a2_resume_after_worker_kill`, `ChiefRegistry.sweep_stale`, `HermesBridge` | `orch-api-hermes-e2e-20261210.yaml`, `handoff-report-20261210.md` |
| `NFR-10` | Silmeme & Handoff Sürekliliği | Metodoloji, skills, rules, briefs, ADR ve konuşma geçmişi asla silinmez; ajan kapanışında SHA-256 handoff zorunlu | Korunan yol silme girişimi `0` (reddedilir), kapanışta handoff oranı `%100` | `AgentHandoffGuard`, olay bazlı Artifact Steward | `orch-memory-rules-20261210.md`, `handoff-2026-12-10_1152-GST.md` |

## Kabul Kriterleri (Gherkin) ve KPI'lar — ORCH-1

```gherkin
Özellik: ORCH-1 PRD-Details koruma belgesi ve NFR kataloğu eksiksizdir
  Senaryo: Denetlenen PRD-Details belgesi canlı kod, config ve diyagramlarla uyumludur
    Diyelim ki docs/guardrails/PRD-Details.md ve diagrams/prd-details-*.puml dosyaları depoda mevcut
    Eğer tests/unit/test_guardrails_docs.py ve bin/ci-security.sh çalıştırılırsa
    O zaman NFR-01..NFR-10 tam tablolaşmış olur ve config/konteyner/durum çelişkisi kalmaz
    Ve bütün prd-details-*.svg diyagramları hatasız derlenir ve düz metin sır bulunmaz
```

| KPI | Hedef | Doğrulama |
|---|---|---|
| NFR kapsama (`NFR-01..NFR-10`) | `10 / 10` (`%100`) | `tests/unit/test_guardrails_docs.py` |
| Diyagram senkronizasyonu (`prd-details-*.puml/.svg`) | `6 / 6` geçerli SVG | `plantuml -tsvg` + test |
| Düz metin sır / anahtar sayısı | `0` | `gitleaks` + `test_guardrails_docs.py` |

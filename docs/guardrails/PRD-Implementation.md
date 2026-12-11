# PRD-Implementation

Durum: koruma belgesi (analiz ve eksik tamamlama: `ORCH-2`, eski `DEN-111`). Ali 10 Aralık 2026 12:00 Dubai'de bu belgelerin `COPUR/chief-orchestrator` deposuna konmasını seçti. Ölçüm zamanı: 10 Aralık 2026, 11:25 Dubai; güncelleme: 10 Aralık 2026, 12:30 Dubai; PLT şefi denetim tamamlaması: 11 Aralık 2026, 10:55 Dubai.

## Tespit Edilen Eksikler ve Kök Neden Matrisi (f01ac88 Analizi)

İlk belgede (`f01ac88`) yalnızca 5 maddelik genel bir "yapılacaklar" listesi vardı; 10 Aralık 12:30 itibarıyla kaynak kod (`src/orchestrator/`), `deploy/intake/`, `handoff-report-20261210.md` ve Kaneo `ORCH` verileri incelendiğinde 8 somut uygulama boşluğu ve kök nedeni belirlendi:

| # | Tespit Edilen Boşluk | Gözlenen Kök Neden (Dosya / Ölçüm) | Hedef Çözüm / Modül |
|---|---|---|---|
| 1 | `ORCH-8` (eski `DEN-109`) Gherkin eksikliği & `ORCH` üyelik bloğu | `DEN-109` Gherkin bloğu olmadan açıldığı için `gherkin_lint.py` → `needs_refinement` verdi; kartlar 12:27–12:29'da `ORCH` (`u1opi2ouhqw9sotunoks4yvy`) projesine taşındı; mevcut MCP ajanlarının `ORCH` üyeliği yok (`403 FORBIDDEN`) | `ORCH-1..7` Gherkin+KPI'lı hazır; `ORCH` RBAC üyeliği Ali/PO onayı için raporlanır; `DELIVERABLE-ORCH.md` içinde kanıt blokları üretilir |
| 2 | `127.0.0.1:8770` kapalı, `chief-orch-intake:local` ve `chief.orch.intake-mcp-tokens` yok | `deploy/intake/Dockerfile` ve `compose.yaml` (`--profile intake`) mevcut ancak imaj yerel Docker'da derlenmemiş ve token kasası hazırlanmamış | `chief-orch-intake:local` (`@sha256` sabit tabanlı) derlenir, `trivy image` ile taranır, `intake-http` 8770'te doğrulanır |
| 3 | `den-chief` bayat kalp atışı (`chiefs.json` içinde `live` görünme hatası) | `src/orchestrator/chiefs/registry.py` `_view()` içinde `healthy: False` hesaplıyor ancak `status` alanını `live` bırakıyor; bayat şefin `outbox` işlerini otomatik yeniden kuyruklayan `sweep_stale()` yok | `_view()` içine açık `effective_status` (`live \| stale \| deregistered`) ve `sweep_stale(requeue_wait_s)` + hash zincirli denetim eklenir |
| 4 | API-to-Hermes köprüsü tamamen eksik | `src/orchestrator/web.py` yalnızca 5 `POST` (`/api/login`, `/api/logout`, `/api/plan`, `/api/intake/chat`, `/api/intake/confirm`) + salt-okunur `GET` + `/auth/oidc/*` uçlarına sahip; `intake/server.py` ise yalnız `/healthz`, `<mcp_path>` ve `/webhooks/<source>` sunar (`hermes` modülü ve `/api/hermes/*`, `/api/chiefs/health`, `/api/verification/summary` yok) | DDD tabanlı `src/orchestrator/hermes.py` + `IntakeHttp` (`/api/hermes/*`, `/api/chiefs/health`, `/api/verification/summary`) + `McpServer` araçları + `web.py` uçları yazılır |
| 5 | Hermes GUI engeli (`HTTP 400` + `-q` onay bloğu) | Google AI Studio anahtarı geçersiz (`HTTP 400`) VE `hermes-gui-handoff/handoff-report-20261210.md` kaydında tek-sorgu (`-q`) kipinde `computer_use click` onay reddi alındı | API birincil yol tamamlanır; GUI yedek için 24h TTL + 3 uygulama allowlist politikası kodlanır; yeni Gemini anahtarı ve `-q` dışı onay Ali'ye eskalasyon olarak bırakılır |
| 6 | Ajan kapatma ve korunan dosya koruyucusu eksik | Handoff ve silmeme kuralı (`RULES-COMMON`, `orch-memory-rules`) yalnızca metin kuralıydı; kod düzeyinde engelleyen sınıf yoktu | `src/orchestrator/chiefs/handoff.py` (`AgentHandoffGuard`) eklenir: SHA-256 mühürlü handoff olmadan kapatmayı ve korunan yolları silmeyi reddeder |
| 7 | Sürüm doğrulama, CVE ve KPI kapılarının birleşik özeti yok | `diffverify.py`, `releasegate.py`, `kpi.py` ayrı modüllerde; Dockerfile `@sha256` sabitleme ve toplu sürüm doğrulama özet servisi yok | `src/orchestrator/verify_gate.py` (`VerificationGate`) ile Dockerfile sabitleme, CVE bloklama, diferansiyel sürüm doğrulama ve KPI kapısı tek doğrulama bağlamında birleştirilir |
| 8 | `cvedetector` vs `kind + trivy` araç çelişkisi & tekrarlayan `[LOCAL-ENV]` kartları | Kurallar arasında `cvedetector` ve `kind + trivy` çelişkisi açık; `DEN-47` her 30 dakikada `needs_refinement` alıyor | Çelişki çözülmüş gibi gösterilmez, `verify_gate.py` bulguları kaynaktan bağımsız tek sözleşmede değerlendirir; `DEN-47` Gherkin eksiği belgelendi |
| 9 | `config/orchestrator.yaml` eksik `ORCH` ve `hermes`/`verification` yapılandırması | `kaneo.expected_owners` `ORCH` (`u1opi2ouhqw9sotunoks4yvy`) içermiyor; `repos:` `plt`'yi `COPUR/n8n-mcp` olarak eşliyor (`chief-orchestrator` yok); canlı kaynak `[DEN]` ile sınırlı | `ORCH-5` kapsamında yalnızca `src/orchestrator/config.py` + `config/orchestrator.yaml` üzerinden tek loader ile `ORCH`, `hermes`, `verification` eklenir |
| 10 | `deploy/intake/compose.yaml` `read_only: true` eksikliği & canlı `8770` durumu | 10 Ara öğleden sonra `chief-orch-intake-intake-http-1` (`8770`) ve `chief-orch-java-1` (`8780`) ayağa kalkmıştır (`8765` kapalı); ancak `compose.yaml` içinde `read_only: true` hâlâ yoktur | `ORCH-7` kapsamında `read_only: true` eklenir, `trivy image` temizlenir, token kasası ve `8770` resmi `ORCH-5` imajıyla doğrulanır |
| 11 | Erken açılan PR #8 (`feature/ddd-orchestrator-product` `@4069849`) yığın ve güvenlik hatası | `ORCH-1..4` analizleri tamamlanmadan Java 26 / Spring Boot 4.1.2 (`chief-orch-java:local`) eklendi ve `shift-left-security` FAIL verdi (`gitleaks` 6 `generic-api-key` bulgusu) | `ORCH-1..4` onayı ve Ali/BDAT yığın kararı gelene kadar PR #8 bekletilir; varsayılan guardrail Python 3.13 tek depo (`src/orchestrator/`) modelidir |

## Uygulama Sıra Kilidi (ORCH-5..8)

1. `ORCH-1` (`PRD-Details.md`), `ORCH-2` (`PRD-Implementation.md`), `ORCH-3` (`RACI-Matrix.md`) ve `ORCH-4` (`Product-Roadmap.md`) analizleri PR #7 üzerinde tamamlanıp onaylanmadan `ORCH-5`, `ORCH-6`, `ORCH-7` ve `ORCH-8` uygulanmaz.
2. Tüm implementasyon yalnızca orkestratör ve Gemini şefleri üzerinden, önce RED test + `regression/chief-orch.manifest` + `coverage_lines >= 85%` kuralıyla yürütülür.

## Şu anki uygulama (10 Aralık 2026, 12:30 Dubai)

Öncelik orkestratör doküman analizini (`ORCH-1..4`) bitirdikten hemen sonra DDD implementasyon (`ORCH-5`), TDD/kapsam/güvenlik testi (`ORCH-6`) ve yerel Docker Compose dağıtımını (`ORCH-7`) tamamlamaktır.

- **İş Dağıtım Modeli:** Ali Kaneo'ya iş ekler (`ORCH` projesi orkestratör için, `DEN` projesi Daily EV News için), şefler API üzerinden otonom alır. API birincil yoldur; API çalışmazsa Hermes sınırlı masaüstü moduyla (`Antigravity`, `Antigravity IDE`, `Docker Desktop`, maks 24 saat) GUI yedek olabilir.
- **5–7 Aralık Modeli:** Her işin bir şefi olur; Engineering Lead uygulama kodu yazmaz, yalnızca niyet/bellek/skill-map dosyalarını hazırlar, işi dağıtır ve takip eder. Geliştirme yalnızca orkestratör ve Gemini şefleri üzerinden yürür.
- **Handoff Kanıtı (`handoff-report-20261210.md`):** Hermes `127.0.0.1:8770` ve `8765`'e bağlanamadı (connection refused); Antigravity pencerelerini (`pid 32123`, `1219`/`1221`) görebildi ama `-q` modu yüzünden tıklayamadı ve `PLT-API-HERMES-20261210.md`, `DEN-MONGODB-RESTART-20261210.md`, `DEN-ORCH-DOCS-20261210.md` emirlerini teslim edemedi.

## DDD Uygulama Mimarisi ve Modül Haritası

Uygulama dört sınırlı bağlam (Bounded Context) ve tek yapılandırma yükleyici ilkesiyle kurulur (`os.environ` / `os.getenv` **yalnızca** `src/orchestrator/config.py` içinde bulunur):

1. **Work Distribution & Hermes Bridge (`src/orchestrator/hermes.py`):**
   - Değer Nesneleri: `HermesOrder` (Gherkin kabul kriteri ve KPI zorunlu), `DeliveryReceipt`, `BoundedDesktopPolicy` (maks 24 saat TTL = `86400 s`, izinli 3 uygulama).
   - Toplam (Aggregate): `HermesBridge` — fcntl kilitli `orders.json`, `append_audit` ile hash zincirli `hermes/audit.jsonl`, `mask.py` gizlilik maskelemesi, API-öncelikli yönlendirme ve kapalı/yetkisiz GUI yedek reddi.
2. **Chief Lifecycle & Handoff Continuity (`src/orchestrator/chiefs/registry.py`, `src/orchestrator/chiefs/handoff.py`):**
   - `ChiefRegistry._view()` içinde `effective_status` (`live | stale | deregistered`) ve `sweep_stale(requeue_wait_s)` ile bayat işlerin güvenli geri kuyruklanması.
   - `AgentHandoffGuard` — SHA-256 mühürlü zorunlu handoff kaydı ve metodoloji/skills/rules/briefs/ADR/konuşma geçmişi silme koruması.
3. **Verification, Security/CVE & Version Verification (`src/orchestrator/verify_gate.py`):**
   - `check_dockerfile_pinning`: `:latest` ve `@sha256:` olmayan temel imajları reddeder.
   - `evaluate_cve_findings`: `CRITICAL` ve `KEV` bulgularını engeller, `HIGH`/`MEDIUM` bulgularını raporlar.
   - `verify_version_parity`: `diffverify.py` (`dataset.yaml` SHA-256 doğrulama, `<ts>`/`<uuid>` normalizasyonu, `FeatureRolledBack` eşlik doğrulaması) üzerinden eski-yeni paket karşılaştırması yapar.
   - `evaluate_release_readiness`: `kpi.py` (`coverage_lines >= 85.0`, `inherited_missing == 0`, `skipped == 0`, `locked_tests_unmodified == true`) + CVE + imaj sabitleme + sürüm doğrulamasını tek kararda birleştirir.
4. **Authenticated API & Arena Yüzeyleri (`intake/server.py`, `intake/mcp.py`, `web.py`, `config.py`):**
   - `IntakeHttp` (`127.0.0.1:8770`): `POST /api/hermes/dispatch` (`intake.submit`), `GET /api/hermes/orders` (`intake.read`), `POST /api/hermes/receipts` (`intake.submit`), `GET /api/chiefs/health` (`intake.read`), `GET /api/verification/summary` (`intake.read`).
   - `McpServer`: `dispatch_to_hermes`, `list_hermes_orders`, `record_hermes_receipt` (tümü Bearer token + RBAC + maskeleme + denetim).
   - Chief Arena `web.py` (`127.0.0.1:8765`): oturum + RBAC + `X-CSRF-Token` korumalı `GET /api/chiefs/health`, `GET /api/hermes/orders`, `GET /api/verification/summary` (`viewer+`) ve `POST /api/hermes/dispatch` (`release-manager`).

## TDD, Güvenlik, CVE ve Sürüm Doğrulama Kontrol Listesi

1. **Sıra Kilidi:** `ORCH-1..4` tamamlanıp `docs/guardrails` (PR #7) güncellenmeden `ORCH-5..7` başlamaz.
2. **TDD Kırmızı-Yeşil:** Önce `test_hermes_bridge_units.py`, `test_chief_health_handoff_units.py`, `test_verify_gate_units.py`, `test_ddd_orchestrator_api_functional.py`, `test_orch_ddd_journey.py` yazılır ve kırmızı çalıştırılır (`var/tdd-red.log`); sonra kod yazılır.
3. **Kapsam & Regresyon:** `bin/measure.sh` / `pytest --cov-branch` + `python -m orchestrator.kpi` çıktısında `status == "met"`, `coverage_lines >= 85.0`, `inherited_missing == 0`, `locked_tests_unmodified == true` sağlanır; yeni test kimlikleri `regression/chief-orch.manifest` dosyasına eklenir.
4. **Güvenlik Kapıları:** `check-no-build-artifacts.sh` (0), `bin/ci-security.sh` (`gitleaks`, `osv-scanner`, `trivy fs` — 0), `test_repo_hygiene.py` (tek config loader & AuthN/RBAC — 0), `trivy image chief-orch-intake:local` temiz olmalıdır.

## Diyagramlar

### Lead, Hermes, şefler ve Kaneo

![Lead, Hermes, şefler ve Kaneo](diagrams/prd-impl-flow.svg)

### Gherkin iyileştirme döngüsü

![Gherkin iyileştirme döngüsü](diagrams/prd-impl-gherkin.svg)

### Kalp atışı izleme

![Kalp atışı izleme](diagrams/prd-impl-heartbeat.svg)

### Sınıf diyagramı

![Uygulama durumu](diagrams/prd-impl-class.svg)

## Fonksiyonel Olmayan Gereksinimler Uygulama Tablosu

| NFR ID | Gereksinim | Uygulamadaki Karşılığı & Kanıt | Hedef / Eşik |
|---|---|---|---|
| `NFR-01` | Kimlik Doğrulama & RBAC | `auth.py` (PBKDF2/OIDC), `mcp.py` (SHA-256 Bearer), `web.py` (CSRF+SameSite), `mask.py` | Yetkisiz = `401`, düşük rol = `403`, git'te `0` sır |
| `NFR-02` | Shift-Left CVE & İmaj Sertleştirme | `verify_gate.py`, `bin/ci-security.sh`, `deploy/intake/Dockerfile` (`@sha256`, UID `10001`, `cap_drop: [ALL]`) | `0` CRITICAL/KEV, `0` `:latest` |
| `NFR-03` | TDD & Gerçek Kapsam | Önce RED testler; `regression/chief-orch.manifest`; `acceptance.sha256` dokunulmaz | `coverage_lines >= 85.0%`, `inherited_missing == 0`, `skipped == 0` |
| `NFR-04` | Sürüm Doğrulama & Geri Alma | `diffverify.py`, `releasegate.py`, `verify_gate.verify_version_parity`, `canary.py` | Golden SHA-256 `%100`, beklenmeyen fark `== 0` |
| `NFR-05` | Mac Kaynak Güvenliği | Ağır işten önce `~/grok-handover/tools/mac_guard.sh`, konteyner `512m / 1 CPU`, Temporal `7233` sabit | `mac_guard ok:true`, `temporal_7233_restarted == 0` |
| `NFR-06` | Platform Bağımsız Tek Config | `src/orchestrator/config.py` (`hermes`, `verification` blokları dahil), `test_repo_hygiene.py` | `config.py` dışı env okuma `== 0`, yeni launchd `== 0` |
| `NFR-07` | Ücretsiz CI & Prompt Ekonomisi | `.github/workflows/*.yml` (`self-hosted, copur-free`), ADR-024/026 | Ücretli runner `== 0` |
| `NFR-08` | Denetim İzi & Zaman Dilimi | Hash zincirli `hermes/audit.jsonl`, `chiefs/audit.jsonl`, `ORCH-1..8` protokol blokları | Zincir bozulması `== 0` |
| `NFR-09` | TTL Sağlık & API-Öncelikli Dağıtım | `ChiefRegistry.sweep_stale`, `HermesBridge` (API birincil, <=24h 3-uygulama yedek) | `ttl_s == 900`, `allowlist_ttl_s <= 86400` |
| `NFR-10` | Silmeme & Handoff Bütünlüğü | `AgentHandoffGuard` (SHA-256 mühürlü handoff + korunan yol reddi) | Korunan yol silme `== 0`, kapatma handoff `%100` |

## Kabul Kriterleri (Gherkin) ve KPI'lar — ORCH-2

```gherkin
Özellik: ORCH-2 PRD-Implementation kök neden matrisi ve sıra kilidi eksiksizdir
  Senaryo: Uygulama boşlukları doğrulanmış kod/config kanıtıyla eşlenir ve ORCH-5..8 kapısı korunur
    Diyelim ki docs/guardrails/PRD-Implementation.md ve diagrams/prd-impl-*.puml mevcut
    Eğer tests/unit/test_guardrails_docs.py çalıştırılırsa
    O zaman 11 uygulama boşluğu, 4 DDD bağlamı ve NFR-01..10 haritası eksiksiz doğrulanır
    Ve diyagramlarda eski DEN-109 yerine ORCH-8 referansı kullanılır
```

| KPI | Hedef | Doğrulama |
|---|---|---|
| Kök neden & boşluk eşlemesi | `11 / 11` kanıtlı satır | `PRD-Implementation.md` incelemesi |
| Diyagramlarda eski `DEN-109` sayısı | `0` (`ORCH-8` zorunlu) | `tests/unit/test_guardrails_docs.py` |
| `ORCH-1..4` öncesi `ORCH-5..8` birleştirme | `0` | Sıra kilidi + PR kapısı |

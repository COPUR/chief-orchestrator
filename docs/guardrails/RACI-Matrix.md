# RACI-Matrix

Durum: koruma belgesi (analiz ve eksik tamamlama: `ORCH-3`, eski `DEN-112`). Ali 10 Aralık 2026 12:00 Dubai'de bu belgelerin `COPUR/chief-orchestrator` deposuna konmasını seçti. Güncelleme: 10 Aralık 2026, 12:30 Dubai.

R = Responsible (işi yapan), A = Accountable (sonuçtan sorumlu), C = Consulted (danışılan), I = Informed (bilgilendirilen).

## Tespit Edilen Rol ve Kanal Eksikleri (f01ac88 Analizi)

`f01ac88` sürümündeki matris yalnızca 7 aktör içeriyordu; 30 Kasım–10 Aralık iş akışı ve `RULES-COMMON.md` v2 incelendiğinde aşağıdaki kritik rollerin ve sorumluluk satırlarının eksik olduğu tespit edildi:

1. **Eksik Roller:**
   - **BDAT Mimarları (`business-architect`, `data-architect`, `application-architect`, `technology-architect`):** Birleştirme kapısında mevcut `headRefOid` üzerinde 4 mimar onayından ve Faz-0 ADR/tehdit modeli tasarımından sorumludur.
   - **CI/CD & DevSecOps Ajanı (`cicd-devsecops`):** PR kapısı (`shift-left-cve`), `gitleaks`, `0security`, `trivy`, SBOM ve Kaneo `Done` geçiş kontrolünden sorumludur (`kaneo-card-protocol` gereği squad ajanları kartı tek başına `Done` yapamaz).
   - **Güvenlik Worker (`security-cve`):** Onaylı `com.copur.chief-orch.security-cve` LaunchAgent'ı üzerinden gece CVE yeniden taramasını yürütür.
   - **Diğer Aile Şefleri (`CON`, `MSF`, `LEND`, `OPF`, `CBDC`, `PLT`, `AGAP`) ve Kai (PO Asistanı):** Kendi aile kartlarından/repolarından (`PLT` ortak orkestratör altyapısından) ve günlük standup/backlog hijyeninden sorumludur.
2. **Eksik Sorumluluk Satırları:** Güvenlik/RBAC/Keycloak onayı, Shift-Left CVE & SBOM kapısı, Sürüm Doğrulama (`diffverify`) & `FeatureRolledBack`, 4-Mimar PR Onayı & Tam SHA Birleştirme, `mac_guard` & Kaynak Koruması, Yeni `ORCH` Projesi & Kart Protokolü, Ajan Handoff & Silmeme Denetimi.
3. **Kaneo `ORCH` Üyelik Notu:** `ORCH` projesi (`u1opi2ouhqw9sotunoks4yvy`) 10 Aralık 12:28'de açılmış olup, mevcut MCP ajan anahtarlarına henüz bu proje üzerinde üyelik/yazma izni verilmediği için MCP çağrıları geçici olarak `403 FORBIDDEN` dönmektedir.

## Genişletilmiş RACI Matrisi

| İş / Sorumluluk Alanı | Ali | Eng. Lead | Orkestratör | den-chief | Diğer Şefler (PLT/vb.) | BDAT Mimarları | CI/CD & DevSecOps | security-cve Worker | Hermes | Kai / Kaneo |
|---|---|---|---|---|---|---|---|---|---|---|
| Orkestratör çekirdeği: intake, kayıt, dağıtım, TTL sağlık kontrolü | A | C | R | I | I | C | I | I | I | I |
| Yeni `ORCH` projesi kartları (`ORCH-1..8`) ve `DEN` aile sınırı koruması | A | R | C | I | I | C | C | I | I | R (Kai) / I (Kaneo) |
| Ortak orkestratör altyapısı (`8770`, Hermes API köprüsü) | A | C | C | R (vekil) | R (PLT) | C | C | I | I | I |
| `den-chief` görev uygulaması (DEN repoları ve PR'ları) | A | I | C | R | I | C | C | I | I | I |
| Şef alt ajanları yönetimi (en fazla 4 canlı alt ajan) | I | I | I | A | A | I | I | I | I | I |
| `8770` imaj (`chief-orch-intake:local`) ve kasa token kurulumu | A | C | I | R | R (PLT) | C | C | I | I | I |
| `den-chief` canlandırma ve bayat (`stale`) iş yeniden kuyruklama | A | C | R | R | I | I | I | I | C | I |
| Hermes Gemini anahtarı yenileme ve `-q` onay kilidi çözümü | A (karar+anahtar) | C | I | R | I | I | I | I | I | I |
| Gereksiz ajanların SHA-256 handoff ile kapatılması & silmeme denetimi | A | R | C | C | C | C | I | I | I | I |
| Onaylı LaunchAgent'lar (`den`, `security-cve`) ve yeni launchd yasağı | A | R | C | I | I | I | I | R | I | I |
| Şeflerin sınırlı GUI takibi (`<= 24h`, 3 izinli uygulama) | A | C | I | I | I | I | I | I | R | I |
| Kimlik doğrulama, RBAC, tek config loader & Keycloak ADR-019 | A | C | R | R | R | A/C | R | I | I | I |
| Shift-left CVE (`dep-precheck`, `gitleaks`, `osv`, `0security`, `trivy`, SBOM) | A | C | C | R | R | C | R | R | I | I |
| TDD, gerçek kapsam `>= %85`, kümülatif regresyon & kilitli grader | A | C | C | R | R | C | R | I | I | I |
| Sürüm doğrulama (`diffverify`), `.release/feature.yaml` & `FeatureRolledBack` | A | C | R | R | R | C | R | I | I | I |
| 4 BDAT mimar onayı ve tam SHA `--match-head-commit` birleştirme | A (istisna) | R (birleştirme) | C | I | I | R (4 onay) | R | I | I | I |
| `mac_guard.sh`, 8 GB Docker sınırı & Temporal `7233` koruması | A | R | R | R | R | I | C | C | I | I |
| Ali'ye ve paydaşlara durum/sürüm raporu | I | R | C | C | C | I | C | I | C | I |

**Fiili Durum Notu (Korunan Uyarı):** `den-chief` son kalp atışı 10 Aralık 04:32 Dubai'de kaldığı (TTL 900 s aşıldığı) için kayıtta `live` görünse de şu an "R" olduğu işleri fiilen yapamamaktadır. Hermes ise geçersiz Gemini anahtarı (`HTTP 400`) ve `-q` tek-sorgu modundaki `computer_use click` onay engeli yüzünden "R" olduğu GUI takibini yapamamaktadır. Yeni geçerli anahtar ve `-q` dışı izin Ali'nin kararıdır. Ayrıca `PLT` şefi canlı kayıtta olmadığı için ortak altyapı kartlarında koordinasyon `ORCH` üzerinden yürütülmektedir.

## Raporlama Kanalları

| Kanal | Kim yazar | Kim okur | Rapor türü | Güvenlik / Format Kuralı |
|---|---|---|---|---|
| Kaneo kartı ve yorum (`ORCH`, `DEN`) | Orkestratör, şefler, CI/CD, Kai | Ali, Engineering Lead, BDAT | `START`, `PROGRESS`, `DONE`, `BLOCKED`, `needs_refinement` | Sır/token yok; ham log yapıştırılmaz (yol/URL verilir) |
| Bu sohbet | Engineering Lead / Yürütücü | Ali | Durum özeti, doğrulanan kanıtlar, karar gerektiren engeller | Sadece doğrulanmış dosya/test/SHA kanıtı |
| Sesli görüşme | Engineering Lead | Ali | Tek cümlelik özet; kapanınca ayrıntı sohbete yazılır | Kararlar metne dökülür |
| Hermes görev kaydı | Hermes | Engineering Lead | `delivered`, `failed`, `blocked` veya `expired` + kanıt | Maskeli çıktı; `handoff-report-YYYYMMDD.md` |
| Handoff dosyası | Kapatan taraf | Sonraki oturum | Kararlar, bitenler, kalanlar, korunan metodoloji, SHA-256 | Korunan dizinler asla silinmez |
| Orkestratör denetim kaydı | Orkestratör (`chiefs/`, `intake/`, `hermes/`, `kaneo-assign/`) | Engineering Lead, BDAT | Hash zincirli JSONL olayları (`dispatch`, `stale_detected`, `verify`) | `mask.py` zorunlu; değiştirilemez (`append-only`) |
| Birleştirme günlüğü (`merge-decisions.jsonl`) | Engineering Lead / Orkestratör | Ali, BDAT, CI/CD | Tam `headRefOid`, 4 mimar onayı, kapsam ve regresyon kanıtı | `--match-head-commit` tam SHA |

## Diyagram

![Sorumluluk modeli](diagrams/raci-class.svg)

## Fonksiyonel Olmayan Gereksinimler — RACI Eşlemesi (NFR-01 .. NFR-10)

| NFR ID | Gereksinim Özeti | Accountable (A) | Responsible (R) | Consulted (C) | Doğrulama Kapısı |
|---|---|---|---|---|---|
| `NFR-01` | Kimlik doğrulama, RBAC, kasa, log maskeleme | Ali | Orkestratör / Şefler / CI-CD | BDAT (Tech/App/Data) | `test_auth_units`, `test_repo_hygiene`, `gitleaks` |
| `NFR-02` | Shift-left CVE (`dep-precheck`, `osv`, `0security`, `trivy`, SBOM, `@sha256`) | Ali | CI/CD & DevSecOps + `security-cve` | BDAT (Tech) | `bin/ci-security.sh`, `trivy image`, `verify_gate.py` |
| `NFR-03` | TDD, test silmeme, gerçek kapsam `>= %85`, kilitli grader | Ali | Şefler + CI/CD & DevSecOps | Eng. Lead / BDAT | `bin/measure.sh`, `orchestrator.kpi`, `acceptance.sha256` |
| `NFR-04` | Sürüm doğrulama (`diffverify`), `.release/feature.yaml`, `FeatureRolledBack` | Ali | Orkestratör + Şefler | BDAT + CI/CD | `diffverify.py`, `releasegate.py`, `canary.py` |
| `NFR-05` | `mac_guard`, 8 GB Docker sınırı, `7233` & `~/kaneo-pm-work` koruması | Ali | Eng. Lead + Tüm Şefler | CI/CD | `mac_guard.sh`, `test_a4_rss_under_1gib` |
| `NFR-06` | Konteyner + Temporal bağımsızlığı, tek config loader, launchd yasağı | Ali | Orkestratör + Şefler | BDAT (Tech/App) | `test_config_units`, `test_repo_hygiene` |
| `NFR-07` | `$0` GitHub CI (`copur-free`), ADR-024/026 prompt ekonomisi | Ali | Eng. Lead + CI/CD | BDAT | `test_ci_uses_self_hosted_runners_only` |
| `NFR-08` | Hash zincirli JSONL denetim, Kaneo protokolü, UTC+4 GST uyumu | Ali | Orkestratör + Şefler | Data Architect + Kai | `export.verify_text`, `agent_scorecard.py` |
| `NFR-09` | Temporal dayanıklılık, `900s` TTL & requeue, API-öncelik + 24h sınırlı GUI | Ali | Orkestratör + Hermes | Eng. Lead | `ChiefRegistry.sweep_stale`, `HermesBridge` |
| `NFR-10` | Metodoloji/skills/rules/ADR/konuşma geçmişi silmeme & handoff | Ali | Eng. Lead + Kapatan Ajan | BDAT | `AgentHandoffGuard`, `Artifact Steward` |

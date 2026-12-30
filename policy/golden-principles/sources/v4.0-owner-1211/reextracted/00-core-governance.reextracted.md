## description: Global v4.0 severity policy, Spec-Driven AI workflow (Spec->Plan->Build->PR), framework security integrity, and PII/secret red lines. globs: alwaysApply: true
# Core Production Governance & Spec-Driven AI Policy (v4.0)
## 1. Öncelik Sınıflandırması (Severity Policy)
Kod üretirken veya PR incelerken her mimari bulguyu [SEVİYE][RULE-ID] etiketiyle raporla:
- [BLOCKER]: Güvenlik zafiyeti, veri/finansal kayıp, sahte idempotency, fatal error çöküşü, bağlantı sızıntısı veya race condition. Çözülmeden birleştirilemez.
- [CRITICAL]: Ölçeklenme dar boğazı, kuyruk açlığı (queue starvation), P99 sapması veya dağıtık tutarlılık riski. Yazılı ADR olmadan istisna yapılamaz.
- [STANDARD]: Kod ergonomisi, LocalDTO önleme, okunabilirlik ve süreç standardizasyonu.
## 2. Evrensel Kırmızı Çizgiler
- [BLOCKER][RULE-GOV-01] Framework Güvenliğini Atlamama: Spring Security filter zinciri, Axum extractor'ları, ORM parametreleştirmesi veya yerleşik CSRF/Session mekanizmalarını atlayıp özel (custom) güvenlik/oturum mantığı yazma.
- [STANDARD][RULE-GOV-02] Spec-Driven Development (Spec -> Plan -> Build -> PR): Belirsiz veya çok adımlı taleplerde doğrudan kod basma; önce net teknik Spec üzerinde mutabakat sağla, ardından görevleri Plan olarak çıkar ve Build aşamasında durumu takip ederek ilerle. Sentaks/yapısal kuralları deterministik linter'lara (Checkstyle, golangci-lint, ruff, clippy) bırak. Korumalı main dalına doğrudan commit atma; her zaman Pull Request aç ve insan onayına (Dev/SecOps/DevOps) sun.
- [BLOCKER][RULE-SEC-01] Sıfır Hardcoded Secret & PII Log Yasağı: Koda/imaja API key, DB şifresi veya Client Secret gömme. Kredi kartı, şifre sıfırlama bağlantısı (reset URL), token ve ham request gövdelerini asla loglama.

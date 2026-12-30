---
id: golden-40-security-oidc-k8s
description: Security hardening, OAuth2/OIDC/PKCE, Keycloak JWKS validation, BFF server-side
  tokens, CSRF/Cookie security, Vault and External Secrets Operator, Lazy Decryption,
  Kubernetes probes, Cosign image signing, OWASP ZAP DAST, OpenTelemetry, and gVisor/microVM
  AI agent sandboxing.
paths:
- '**/*security*.*'
- '**/*auth*.*'
- '**/*oidc*.*'
- '**/*oauth*.*'
- '**/*jwt*.*'
- '**/*crypto*.*'
- '**/Dockerfile*'
- '**/docker-compose*.yml'
- '**/docker-compose*.yaml'
- '**/k8s/**/*.yml'
- '**/k8s/**/*.yaml'
- '**/kubernetes/**/*.yml'
- '**/kubernetes/**/*.yaml'
- '**/helm/**/*.yml'
- '**/helm/**/*.yaml'
- '**/manifests/**/*.yml'
- '**/manifests/**/*.yaml'
- '**/.github/workflows/*.yml'
- '**/.github/workflows/*.yaml'
- '**/vite.config.*'
- '**/nginx*.conf'
always_apply: false
roles:
- chief
- business-architect
- drafter
- gate_a_checker
- gate_b_reviewer
- subagent_worker
severity:
  default: BLOCKER
  RULE-AUTH-01: BLOCKER
  RULE-SEC-01: BLOCKER
  RULE-SEC-02..04: BLOCKER
  RULE-SEC-05: BLOCKER
  RULE-SEC-06: BLOCKER
  RULE-SEC-07: CRITICAL
  RULE-SEC-10: CRITICAL
  RULE-SEC-11: BLOCKER
  RULE-K8S-01: BLOCKER
  RULE-OBS-01: CRITICAL
---

description: v4.0 Keycloak/JWKS, OAuth2 BFF (RFC 9700), anti-enumeration password reset, BFLA/webhook signatures, lazy decryption, Vault/ESO, JRE-only K8s images, OpenTelemetry, and gVisor AI sandboxes. globs:
- "/Security.*"
- "/Auth.*"
- "/Oidc.*"
- "/Jwt.*"
- "/Password.*"
- "/Dockerfile*"
- "/k8s/"
- "/helm/"
- "/manifests/"
- "/.github/workflows/" alwaysApply: false
# Security, IAM/OIDC, Platform Crypto & Kubernetes Rules (40-security-oidc-k8s v4.0)
- [BLOCKER][RULE-AUTH-01] Kurumsal IAM, aud Kontrolü ve 401 vs. 500 Ayrımı: Sıfırdan auth yazmak yerine Keycloak/OIDC kullan. JWKS doğrulamasında iss, exp, sub yanında hedef aud (Audience) eşleşmesini zorunlu tut; tip güvenli extractor (FromRequestParts / @AuthenticationPrincipal) kullan. İstemci token hatalarında 401, sunucunun JWKS çekememesi durumunda 500 dön.
- [BLOCKER][RULE-SEC-01] Vault (Dinamik Secret) & External Secrets Operator (ESO): Sırları HashiCorp Vault (dinamik secret engine + Spring Vault) veya Cloud Secret Manager'da tut; K8s'e ESO ile senkronize et.
- [BLOCKER][RULE-SEC-02..04] OAuth2 BFF (RFC 9700), PKCE, CSRF & Değişmez Kimlik: SPA'da localStorage/sessionStorage içinde token tutma; sunucu taraflı BFF + şifreli dağıtık Redis session + PKCE (S256) + OIDC kullan. Session çerezini HttpOnly, SameSite=Strict, Secure yap; XSRF-TOKEN / X-XSRF-TOKEN doğrula, yetkisiz /api/** isteğinde redirect yerine 401 dön. Kullanıcıyı DB'de token kolonu olmadan (provider, subject_id) ile sakla; SPA ve API'yi aynı origin/proxy arkasına al.
- [BLOCKER][RULE-SEC-05] Zero-Trust Şifre Sıfırlama (Anti-Enumeration): E-posta kayıtlı olmasa dahi 404 dönme; her durumda aynı genel yanıtı dön, CSPRNG tek kullanımlık token üret, yalnızca hash/TTL ile sakla ve reset URL'i asla loglama.
- [BLOCKER][RULE-SEC-06] Açık Admin Yetkisi (BFLA) & Webhook İmzası: Admin ve CSV/rapor export uçlarında global config varsayımına güvenme, metot seviyesinde açık rol kontrolü (@PreAuthorize / middleware) koy. Harici webhook uçlarında HMAC imza ve timestamp replay kontrolü uygula.
- [CRITICAL][RULE-SEC-07] Lazy Decryption, API Key Ömrü & Altyapı İzolasyonu: Listeleme ekranlarında (ör. 50 satır) şifreli alanları topluca çözme; yalnızca tekil "Göster" aksiyonunda lazy decryption uygula. 15–30 dk access_token, ~90 gün rotasyonlu/iptal edilebilir API key, parametreli SQL, private network DB, DAST ve container image signing uygula.
- [BLOCKER][RULE-K8S-01 & OBS-01] JRE-Only / Distroless İmaj, Probes, Sandbox & OTel: Production imajında javac/JDK ve shell bulundurma (JRE/distroless, SHA digest, runAsNonRoot, drop: ["ALL"]). livenessProbe içine harici DB/Redis kontrolü koyma; preStop + graceful shutdown tanımla. Dış/kullanıcı kodu veya otonom AI ajan runner çalıştıran pod'ları gVisor / Firecracker microVM + mTLS + kısa ömürlü setup token + merkezi MCP Gateway ile izole et. JSON loglarda ve mesaj başlıklarında OpenTelemetry trace_id taşı.

## Additions (owner file, 25 Dec 2026 19:03 TSI)
- `[CRITICAL][RULE-SEC-10]` Compliance Audit Trail: Enable PostgreSQL `pgAudit` extension or ORM audit hooks to trace unauthorized access and data changes for GDPR, HIPAA, and SOC 2 compliance.
- `[BLOCKER][RULE-SEC-11]` Fail-Closed Tenant Resolution: Resolve tenant identity from the signed IAM `tenant_id` claim when present; otherwise accept `X-Tenant-Id` only after verifying active membership of `(provider, subject_id)` in that tenant; reject malformed tenant ids and non-members with `403`; keep request tenant context fail-closed when absent and always clear it in `finally` after the request to prevent thread-pool leaks.

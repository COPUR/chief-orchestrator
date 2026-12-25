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
severity: BLOCKER
---

# Security, IAM (OIDC/Keycloak), Kubernetes & Agent Sandbox Rules (`security-oidc-k8s`)

## 1. Secret Yönetimi, PII Gizliliği ve IAM / JWKS
- **`[BLOCKER][RULE-SEC-01]` PII ve Secret Koruması:** Ham request/response gövdelerini, PAN/CVV, TCKN, şifre, şifre sıfırlama linki/token'ı ve oturum çerezlerini loglama; log hattında maskeleme çalıştır. Sırları koda veya imaja gömme (`gitleaks`/`trufflehog` CI kontrolü).
- **`[CRITICAL][RULE-SEC-02]` Vault ve External Secrets Operator (ESO):** Sırları HashiCorp Vault (dinamik DB kimlikleri için Vault / Spring Vault), AWS veya GCP Secret Manager'da sakla. Kubernetes üzerinde statik Secret manifestleri yerine **External Secrets Operator (ESO)** (`ClusterSecretStore` + `ExternalSecret`, düzenli `refreshInterval` ve *key rotation*) kullan.
- **`[BLOCKER][RULE-SEC-03]` Hazır IAM (Keycloak) ve JWKS Doğrulaması:**
  - Sıfırdan kimlik doğrulama, şifre sıfırlama veya token sunucusu yazma; **Keycloak** veya standart OIDC IAM kullan.
  - API katmanında (Rust/Axum extractor, Go middleware, Spring Resource Server) public anahtarları **JWKS** üzerinden önbellekle (`kid` rotasyon destekli). `Bearer` JWT üzerinde asimetrik `alg` (`RS256`/`ES256`, `alg: none` reddi), `iss`, `aud`, `exp`, `nbf`, `sub` ve yetki (`realm_access`/`scope`) *claim*'lerini doğrula. Kimliksiz istekte `401`, yetkisiz erişimde `403` dön; OpenAPI/Swagger (`utoipa` vb.) Bearer şemasını tanımla.

## 2. BFF, OAuth2 + PKCE + OIDC, Cookie ve CSRF
- **`[BLOCKER][RULE-SEC-04]` Sunucu Taraflı Token Mimarisi (BFF — RFC 9700 / Kaynak Notu RFC 1017):**
  - Tarayıcı tabanlı uygulamalarda (React/SPA) `access_token` ve `refresh_token` değerlerini `localStorage`, `sessionStorage` veya JS erişimli cookie'de tutma.
  - **BFF (Backend-for-Frontend)** ile token'ları sunucu tarafında tut; çoklu pod çalışan Kubernetes ortamlarında oturum düşmesini önlemek için tek pod belleği yerine **şifreli dağıtık session store** (Redis + TLS) kullan.
- **`[BLOCKER][RULE-SEC-05]` PKCE (`S256`), Cookie, CSRF ve BOLA Koruması:**
  - Authorization Code Flow'u **PKCE (`S256`)**, `state` ve imzalı `ID Token` doğrulayan **OIDC (`nonce`)** ile çalıştır. Kimliksiz `/api/**` çağrılarında login sayfasına `302` redirect yerine doğrudan **`401 Unauthorized`** dön.
  - Session cookie'sini (`JSESSIONID` / `__Host-SESSION`) `HttpOnly`, HTTPS üzerinde `Secure` ve `SameSite=Strict` (OAuth yönlendirme dönüşü gerektiriyorsa akış korelasyonunu kontrollü `Lax` ile sınırla) olarak yapılandır.
  - SPA yazma isteklerinde `XSRF-TOKEN` cookie + `X-XSRF-TOKEN` header doğrulamasını ve her kaynak erişiminde nesne sahipliği (**BOLA / IDOR**) kontrolünü zorunlu tut.
- **`[CRITICAL][RULE-SEC-06]` Değişmez Kullanıcı Kimliği ve Tek Origin:**
  - Kullanıcıları değişebilen e-posta yerine **`UNIQUE (provider, subject_id)`** ikilisiyle (`OidcUserService` genişletilerek) kaydet.
  - Geliştirmede Vite proxy, canlıda Ingress / Reverse Proxy üzerinden SPA ve `/api`, `/oauth2`, `/login`, `/logout` yollarını **aynı domain (same-origin)** altında sun.

## 3. Kriptografik Performans, SQL, Ağ, K8s ve Tedarik Zinciri
- **`[CRITICAL][RULE-SEC-07]` Lazy (On-Demand) Decryption:** Yüksek CPU maliyeti ve toplu sızıntı riskini önlemek için listeleme uçlarında toplu *decrypt* yapma; maskeli özet dön ve şifreli alanı yalnızca yetkili tekil talepte (*on-demand*) audit log bırakarak çöz. Şifreli alan aramalarında **HMAC Blind Index** kullan.
- **`[CRITICAL][RULE-SEC-08]` API Key Yaşam Döngüsü ve Parametreli SQL:** API key'lere son kullanma süresi (tipik olarak 30–90 gün), çakışmalı *rotation* ve anında *revoke* desteği ver; DB'de hash'lenmiş (SHA-256/Argon2) sakla. Raw SQL string birleştirme yapma; ORM veya parametreli sorgu ve dinamik `ORDER BY` için *allowlist* kullan.
- **`[BLOCKER][RULE-SEC-09]` Ağ İzolasyonu, K8s Probe Ayrımı, DAST ve Image Signing:**
  - DB, Redis ve broker'ları **private subnet** içine izole et (erişim yalnızca kayıtlı bastion veya SSM/IAP ile); dış güvenlik duvarında sadece HTTP/HTTPS aç, WAF (ör. Coraza) ve K8s `NetworkPolicy` uygula.
  - Kubernetes'te `startupProbe`, `readinessProbe` ve `livenessProbe` tanımlarını ayır; **`livenessProbe` içine harici DB/Redis/broker kontrolü koyma** (geçici gecikmede kaskad pod restart fırtınası başlatır). `PodDisruptionBudget`, `requests`/`limits`, distroless `@sha256` digest imaj, `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false` ve `drop: ["ALL"]` zorunludur.
  - CI/CD hattına SCA (Dependabot, Trivy, OWASP Dependency-Check), staging **DAST (OWASP ZAP)** ve **Container Image Signing** (Cosign/Sigstore + Kyverno/Gatekeeper imza doğrulaması) ekle.

## 4. Gözlemlenebilirlik ve Otonom AI Ajan Sandbox Yönetişimi
- **`[CRITICAL][RULE-OPS-01]` JSON Log ve OpenTelemetry:** Yapılandırılmış JSON log (`timestamp`, `level`, `service`, `trace_id`, `span_id`, `correlation_id`) üret; W3C `traceparent` bağlamını HTTP, gRPC, RabbitMQ, Kafka ve Redis Streams boyunca taşı; P50/P95/P99 RED histogramlarını izle.
- **`[BLOCKER][RULE-GOV-02]` Hardened Agent Sandboxing:** Kubernetes üzerindeki otonom ajan iş yüklerini (*agent substrate* / worker pool) **gVisor (`runsc`)** veya **Firecracker microVM** (`SandboxConfig` CRD) içinde çalıştır; varsayılan dış ağ çıkışını (*egress*) kapat, iç iletişimi **mTLS** ile şifrele, statik API anahtarı yerine kısa ömürlü OAuth **`setup token`** ata ve paralel işleri sınırlı kapasiteli worker kuyruğu + token maliyet izlemesiyle yönet.

# PRD-Details

Durum: koruma belgesi. Ali 10 Aralık 2026 12:00 Dubai'de bu belgelerin `COPUR/chief-orchestrator` deposuna konmasını seçti. Ölçüm zamanı: 10 Aralık 2026, 11:25 Dubai.

## Amaç

Bu belge, 30 Kasım–10 Aralık 2026 arasında orkestratör ve Gemini şefleri için yapılan işi ve bundan çıkan koruma kurallarını toplar. 30 Kasım'dan beri yapılan işlerin tam listesi bu yazım sırasında hâlâ derleniyordu; aşağıdaki maddeler görev kayıtlarından, hafızadaki kurallardan ve 10 Aralık ölçümlerinden gelir.

## Mevcut durum (10 Aralık 2026, 11:25 Dubai)

- Kaneo'da ayrı bir orkestratör projesi yok. Orkestratörün Kaneo'dan iş alma turu yalnızca DEN projesindeki `to-do` kartlarını okur.
- DEN-107, "[orchestrator probe] live DEN dispatch E2E (no code change)", durumu `to-do`. 9 Aralık'ta den-chief'e dağıtıldı ve iş akışı `reported_no_pr` ile bitti. Kart hâlâ yapılacaklarda.
- DEN-109, orkestratör implementasyon kartı, durumu `to-do`, atanmamış. Intake kartı `needs_refinement` yaptı, çünkü Gherkin kabul kriteri yok.
- Dış API `127.0.0.1:8770` kapalı. İmaj `chief-orch-intake:local` yok. Keychain kaydı `chief.orch.intake-mcp-tokens` yok. Chief Arena `127.0.0.1:8765` kapalı.
- Temporal `127.0.0.1:7233` açık. Kaneo `127.0.0.1:5173` açık.
- Kayıtlı tek şef `den-chief`, ailesi DEN, durumu kayıtta `live`. Son kalp atışı 04:32 Dubai, yaklaşık 412 dakika önce. Kalp atışı TTL değeri 900 saniye. Sağlıksız şefe iş verilmez.
- Onaylı LaunchAgent'lar çalışıyor: `com.copur.chief-orch.den` ve `com.copur.chief-orch.security-cve`. Çalışma ağacı `~/grok-handover/worktrees/chief-orch-runtime`, sürüm `bc60152`.
- Hermes GUI görevleri `t_d194d72d` ve `t_f8bcdf42` bloklu. Google AI Studio yanıtı: HTTP 400, API key not valid.
- 6 Aralık listesindeki diğer şefler (CON, MSF, LEND, OPF, CBDC, PLT) orkestratör kaydında yok. AGAP, FBX, DEC ve XBF için yeni şef üretilmedi.

## Çalışma modeli

5–7 Aralık modeli: her işin bir şefi vardır. Engineering Lead işi dağıtır ve takip eder. İşi şefler yapar. 9 Aralık 19:44'ten beri yazılım geliştirme yalnızca orkestratör ve Gemini şefleri üzerinden yürür.

Raşet döngüleri: ajanlar kilitli bir ölçüt üzerinde tut-veya-geri-al döngüsüyle iyileşir. Tutulan iyileşme ajanın skill setine girer. Döngü yalnızca skill dosyasını değiştirebilir, vakaları ve değerlendiriciyi değiştiremez.

## Kurallar

- Orkestratör işinin Kaneo kartları ORCH projesinde açılır, DEN projesinde açılmaz. DEN'de duran orkestratör kartları ORCH'a taşınır. Ayrıntı: `Kaneo-ORCH.md`. Ali, 10 Aralık 2026 12:26 Dubai.

- API öncelikli dağıtım. 10 Aralık 01:20 ve 06:04: iş API üzerinden gider, GUI kırılgan olduğu için kullanılmazdı. 10:40: API çalışmazsa GUI yedek olabilir. 10:56: GUI vermeme kuralı kalktı, API üzerinden devam edilir.
- Hermes sınırlı masaüstü modunda yalnızca Antigravity, Antigravity IDE ve Docker Desktop'a erişir. Yetki listesi en fazla 24 saat geçerlidir. Süre dolunca sınırsız moda geçilmez.
- Disk temizliği olay bazlı ve sürekli olur. Her eser, yaşam döngüsü olayıyla silinir. Gece taraması yalnızca güvenlik ağıdır. 10 Aralık'taki talimat: bu iş sırasında disk temizliği yapılmaz.
- Metodoloji dosyaları, skills, rules, briefs, ADR ve konuşma geçmişi asla silinmez.
- Sürüm yönetiminde her özellik, önceki sürümüne tek tek geri alınabilir (`FeatureRolledBack`).
- Keycloak ile kimlik doğrulama ve RBAC her projede zorunludur. Tüm yapılandırma tek yükleme betiğinde durur.
- Güvenlik taraması: bağımlılık öncesi osv-scanner, push öncesi gitleaks ve kilit dosyası CVE taraması, PR kapısında 0security farkı, trivy imaj taraması ve SBOM. Lisanssız cvedetector yerine geçici kind üzerinde trivy kullanılır. Temporal ile ana dal ve çalışan imajlar gece yeniden taranır.
- Orkestrasyon macOS'tan bağımsızdır: yalnızca konteyner servisleri, Temporal koreografisi, tek config loader. İşletim sistemine özel kod yalnızca adaptör arkasında durur. launchd en fazla isteğe bağlı eski adaptördür. Yeni launchd işi Ali'nin açık onayı olmadan kurulmaz. 9 Aralık 09:38'de onaylanan işler `com.copur.chief-orch.den` ve `com.copur.chief-orch.security-cve`'dir.
- TDD zorunludur. Test silinmez. Gerçek kapsam %85'in üstünde olur.
- Sırlar git'e girmez. Yenilenen anahtar kasaya yazılır ve logda maskelenir.
- Temporal `127.0.0.1:7233` yeniden başlatılmaz. `~/kaneo-pm-work` klasörüne dokunulmaz.
- Gereksiz ajan kapatılmadan önce handoff yazılır. Skill setleri, kurallar, metodoloji ve konuşma geçmişi handoff'ta korunur.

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

## Fonksiyonel olmayan gereksinimler

- Güvenlik: kimlik doğrulama ve RBAC zorunlu. Sırlar git dışında, kasada. Loglar anahtarı maskeler.
- CVE taraması: osv-scanner, gitleaks, 0security, trivy ve SBOM kapıları. Kritik bulgu birleştirmeyi durdurur.
- Sürüm doğrulama: paket, önceki paketlerin aynı özellik testleriyle ve örnek veri üzerinde eski-yeni karşılaştırmasıyla doğrulanır. Özellik bazında geri alma önceki çıktıyla eşleşmelidir.
- Silmeme: metodoloji, skills, rules, briefs, ADR ve konuşma geçmişi silinmez.
- Dağıtım: API tercih edilir. GUI yalnızca API çalışmadığında yedektir.
- Konteyner: orkestrasyon konteyner servisleri ve Temporal koreografisiyle, macOS'tan bağımsız çalışır.

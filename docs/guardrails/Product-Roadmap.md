# Product-Roadmap

Durum: ürün yol haritası. Ali 10 Aralık 2026 12:00 Dubai'de bu belgelerin `COPUR/chief-orchestrator` deposuna konmasını seçti.

Kaynak: 30 Kasım–10 Aralık 2026 şef iş envanteri (`chief-history-20261130-20261210.md`) ve 10 Aralık 11:25 Dubai ölçümü. Envanter 48 tamamlanmış, 41 yarım kalmış ve 59 kural/skill maddesi sayıyor. 30 Kasım'a ait ayrı bir şef işi bulunamadı; bu sohbet 4 Aralık'ta başlıyor.

## 1. Alan güdümlü tasarım: sınırlı bağlamlar

Şef orkestratörünü ürünleştirirken her bağlam kendi dilini ve sınırını korur.

### Orkestrasyon çekirdeği
- Temporal koreografisi. Canlı Temporal `127.0.0.1:7233` yeniden başlatılmaz; testler 7243 kullanır.
- 9 Aralık 10:23: macOS'tan bağımsız. Yalnızca Temporal ile konuşan konteyner servisleri. Yapılandırma tek yükleyiciden. İşletim sistemine özgü kod yalnızca `darwin`, `linux` ve `container` adaptörlerinde. launchd en fazla isteğe bağlı eski adaptördür.
- Onaylı LaunchAgent adları `com.copur.chief-orch.<slug>`: çalışanlar `com.copur.chief-orch.den` ve `com.copur.chief-orch.security-cve`. 9 Aralık 09:38 onayı bu worker işlerini kapsar. Ali'nin açık evet'i olmadan yeni launchd işi kurulmaz.
- Çalışma ağacı `~/grok-handover/worktrees/chief-orch-runtime`, sürüm `bc60152`. `var` dizini `~/grok-handover/chief-orchestrator/var` üzerine bağlıdır.
- Engineering Lead uygulama kodu yazmaz; niyet, bellek ve skill-map dosyaları yazar. Kod şeflerdedir (10 Aralık 10:02–10:11).

### Şef yönetimi
- 5–7 Aralık modeli: aile başına bir şef. DEN, CON, MSF, LEND, OPF, CBDC ve koordinatör PLT. Sonra AGAP eklendi. FBX ve XBF için tohum var, şef olarak oluşturulmadılar. DEC için dosya kaydı yok.
- Şef yalnızca kendi ailesinin Kaneo kartına, deposuna ve PR'ına dokunur. Ortak altyapı PLT kartıdır. LEND ve CBDC, ELMS projesini paylaşır.
- 9 Aralık 15:34: şef kendini kaydeder, kalp atışı verir, `next_work` ile kartını çeker. Kart yalnızca kayıtlı ve sağlıklı şefe gider. TTL varsayılanı 900 saniye.
- Bugün kayıtta yalnızca `den-chief` var. Son kalp atışı 10 Aralık 04:32:54. Yaş yaklaşık 412 dakika. Kayıt hâlâ `live` yazıyor ama TTL dışında.
- Şef üretme: yeni konuşma, model seçimi, tohum dosyasının yapıştırılması. 9 Aralık'ta GUI izni yüzünden AGAP, FBX ve XBF şefleri açılamadı.

### Kaneo entegrasyonu
- Canlı profil Kaneo kaynağını yalnızca DEN projesi ve `to-do` durumu için açar. Yoklama `intake-poll-kaneo`, 2 dakikada bir.
- DEN-107: canlı sonda. 9 Aralık 17:06'da `reported_no_pr` ile bitti. Kart hâlâ `to-do`.
- DEN-109: 10 Aralık'ta açılan orkestratör implementasyon kartı. Intake `needs_refinement` dedi: Gherkin kabul kriteri yok. Kart atanmamış.
- 9 Aralık 10:31: orkestratör Kaneo'da yalnızca atama yapabilir, beklenen sahip dışına atayamaz. 15:31: yapılandırılmış projelerde kart oluşturma, yorum ve durum yazma açıldı.
- Gönderilmemiş emirler: `PLT-API-HERMES-20261210` ve `DEN-MONGODB-RESTART-20261210`.

### Hermes GUI köprüsü
- 10 Aralık 01:20: brifingler orkestratör iş kutusuna konur, GUI ile gönderilmez.
- 06:04: dağıtım API ile. Hermes işi alır, karar verir, yaptırır ve izler.
- 10:40: API çalışmazsa GUI yedek olabilir.
- 10:56: GUI vermeme kuralı kalktı. API üzerinden devam edilir.
- Sınırlı mod: yalnızca Antigravity, Antigravity IDE ve Docker Desktop. Yetki en fazla 24 saat.
- Emir alanları: `work_id`, `chief`, `command`, `context`, `acceptance`, `allowed_apps`, `fallback_reason`, `deadline`, `guardrails`. Dönüş: `delivered`, `failed`, `blocked`, `expired`.
- `t_d194d72d` ve `t_f8bcdf42` bloklu. Google AI Studio: HTTP 400, API key not valid.
- Dış API `127.0.0.1:8770` kapalı. İmaj `chief-orch-intake:local` yok. Anahtar `chief.orch.intake-mcp-tokens` yok. Chief Arena 8765 kapalı.

### Güvenlik ve CVE
- 9 Aralık 08:03: her projede kimlik doğrulama ve RBAC. Tüm yapılandırma tek yükleme betiğinde.
- Keycloak: ELMS #171, ADR-019 öneri durumunda. Ali onayı ve 6 karar bekliyor. Düzenlenmiş ortam için cüzdan kimliği, rol ve kaynak yetkisi.
- Ajan kimlikleri ve değiştirilemez denetim kaydı: EL-49.
- Araçlar: `0security` ve `cvedetector`. Kayıtlar çelişiyor: EL-47 özeti lisanssız cvedetector yerine kind + trivy diyor; karar kaydı ikisinin birlikte kullanıldığını yazıyor. Yol haritası bu çelişkiyi çözülmüş saymaz.
- Kritik bulgu birleştirmeyi durdurur. Sırlar git'e girmez.

### Sürüm yönetimi
- 9 Aralık 08:48: bir özellik değişince yalnızca o özellik önceki sürümüne döner. Olay: `FeatureRolledBack`.
- Her sürümde proje adı, anlamsal sürüm, sürüm notları ve paydaş raporu.
- Oyunlaştırılmış pano: Chief Arena ilk sürümü yazıldı, 8765 şu an kapalı.

## 2. Ürün zihniyeti

Spotify tarafı: aile başına özerk şef, kendi ekibi, en fazla 4 canlı alt ajan. Sürekli keşif, Raşet döngüleriyle yapılır: kilitli ölçüt, tut veya geri al, tutulan iyileşme skill setine girer. 10 ajan döngüsü günlük 02:17'de çalışacak şekilde kuruldu; görülmemiş vakalarda kazanç yalnızca business-architect, tech-architect ve CON için görüldü.

Amazon tarafı: müşteriden geriye çalışmak. Müşteri burada Ali'dir. Bitiş tanımı, servisin yerelde çalışması ve bir kullanıcının izlediği yolculuk testinin CI'da yeşil olmasıdır. PR/FAQ henüz yazılmadı; bu yol haritası onun yerine geçmez. İki yönlü kapı: API'nin yanına GUI yedeği eklemek geri alınabilir. Tek yönlü kapı: yeni launchd işi, metodoloji silme, sırların git'e girmesi. Bunlar Ali'nin açık kararı olmadan yapılmaz.

## 3. Alt ürünler ve eklenebilecek özellikler

Bunlar öneridir, yapılmış özellik değildir.

- Kalp atışı panosu: kayıtlı şef, son kalp atışı, TTL. Bugünkü boşluk, `den-chief` kaydının TTL dışında hâlâ `live` görünmesi.
- Skill kaydı: aile kuralları `orders/rules/RULES-*.md` ve Raşet ile tutulan skill'ler.
- Gherkin otomatik üretimi veya en azından eksik Gherkin'i karta yazma. DEN-109 bu yüzden geri döndü.
- CI içinde CVE kapısı: 0security, trivy, SBOM. DEN #34 shift-left kapısı açık.
- Şef pazaryeri: aile şefi ile alt ajan eşlemesi. Bugün kayıtta tek şef olduğu için bu ancak kayıt ve kalp atışı düzelince anlamlıdır.
- Hermes köprüsü: API düşünce sınırlı GUI takibi. Anahtar geçerli olmadan çalışmaz.
- Artifact Steward: yaşam döngüsü olayında silme. PR kapandı veya birleşti, yeni head, CI bitti, paket doğrulandı, tarayıcı veritabanı güncellendi. Bilinmeyen tür işaretlenir. Gece taraması yalnızca güvenlik ağıdır. Metodoloji silinmez.

## 4. MVP yaklaşımı, 5–7 Aralık modeliyle

Her tur aynı modeli izler: aile başına bir şef, yolculuk testi önce, TDD, test silinmez, kapsam %85 üstü, yerel yeşil olmadan tek PR.

- MVP-1 ve MVP-2: altı ürün ailesinde birleşti (DEN, CON, MSF, LEND, OPF, CBDC).
- MVP-3: DEN hariç beş ailede birleşti.
- MVP-4: yalnızca MSF, LEND ve OPF birleşti. CBDC #160 ve CON EV-J4-CAPTURE birleşmedi. DEN MVP-4 hiç brif edilmedi.

Orkestratör ürününün sıradaki turu, yeni özellik eklemek değil, bugünkü kırık yolu kapatmaktır:

1. DEN-109'a Gherkin kabul kriteri.
2. 8770 imajı ve erişim anahtarı.
3. den-chief kalp atışının TTL içine dönmesi, veya handoff ile yeni şef.
4. Hermes Gemini anahtarının yenilenmesi. Yeni anahtar Ali'den gelir.
5. Aile şeflerinin kayda dönmesi. 5–7 Aralık'taki yedi şef bugün kayıtta yok.

## 5. Yol haritası diyagramı

![Şef orkestratörü ürün yol haritası](diagrams/product-roadmap.svg)

## Fonksiyonel olmayan gereksinimler

- Güvenlik: kimlik doğrulama ve RBAC. Keycloak hedef mimaridir, ADR onayı bekliyor. Sırlar kasada, logda maskeli.
- CVE: bağımlılık eklenirken, pre-push ve PR kapısında tarama. Kritik bulgu birleştirmeyi durdurur.
- Sürüm doğrulama: özellik bazında geri alma, önceki çıktıyla karşılaştırma.
- Silmeme: metodoloji, skills, rules, briefs, ADR ve konuşma geçmişi silinmez. Dosyalardaki kayıt bu kuralı 9 Aralık 12:08 olarak gösteriyor.
- Dağıtım: API tercih edilir. GUI yedektir.
- Konteyner: Temporal koreografisi, tek config loader, platformdan bağımsız servisler.

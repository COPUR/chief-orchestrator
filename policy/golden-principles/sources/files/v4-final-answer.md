Notebook içerisindeki ham yayın ve video transkriptleri satır satır incelendiğinde, önceki üst düzey özetlerde yer almayan çok sayıda **canlı PR inceleme hatası**, **kapasite/bant genişliği matematiği**, **sahte idempotency tuzakları**, **bot/kuyruk açlığı (starvation) senaryoları** ve **dil/framework seviyesinde kritik üretim detayları** ortaya çıkmaktadır. 

Biz Sizi Arayacağız: Bölüm 3+ 4

Aşağıdaki kapsamlı doküman; tüm ham scriptlerden çıkarılan bu teknik detayları ve bunlarla genişletilmiş **Production Backend & Platform Ruleset v4.0** standardını tek bir referans yapısında birleştirir.

# Bölüm 1: Ham Transkriptlerin (Script) Satır Arası Teknik Analizi

### 1.1. Biz Sizi Arayacağız — Bölüm 1 & Go/Kubernetes PR Oturumları

Ham mülakat kayıtlarında temel `singleton` ve `@Transactional` kurallarının ötesinde altı kritik üretim vakası incelenmektedir:

- **Kısmi `try/catch` ile Bozulmuş Atomiklik ve Outbox İhtiyacı:** Kayıt metodunda `save()` çağrısını dışarıda bırakıp yalnızca `sendWelcomeEmail()` adımını `try/catch` içine almak veya metottan `IOException` (*checked exception*) fırlatmak atomikliği bozar; e-posta gönderimi DB işleminin dışına çıkarılmalı ve **Outbox Pattern** üzerinden tetiklenmelidir.
- **Backoffice 50 Sipariş + Müşteri Adı Listeleme Yavaşlığı:** Lokalde küçük veriyle çok hızlı çalışan 50 satırlık yönetim ekranı sorgusunun üretimde milyonlarca satırda yavaşlaması; eksik indeksler, `Order` →\rightarrow→ `User` geçişinde oluşan **N+1 sorgusu** veya tüm ilişki ağacını çeken `Cascade` / *over-fetching* davranışından kaynaklanır.
- **Eski (Legacy) Kod Tabanlarında AI Halüsinasyonu:** Mimari bağlam ve şema kuralları açıkça tanımlanmamış eski projelerde AI kodlama ajanları (`Claude` vb.) yanlış tablolara giden hatalı sorgular üretir; kurumsal kural dosyaları bu sapmayı sınırlamak için zorunludur.
- **Go'da "1 Milyon Satır = 1 Milyon Goroutine" Tuzağı:** Goroutine'lerin hafif olmasına güvenerek `SELECT` sorgusundan dönen potansiyel 1 milyon kayıt için döngü içinde sınırsız `go func()` başlatmak bellek, CPU ve alt sistem bağlantılarını tüketir; **Semaphore** veya sabit boyutlu **Worker Pool** ile eşzamanlılık üst sınırı konulmalıdır.
- **Paralel Downstream Çağrılarında Ham `errCh` Yerine `errgroup.WithContext`:** Sipariş akışında 3 bağımsız alt servisi (`inventory` rezervasyonu, `shipping` etiket üretimi, `notification` gönderimi) paralel çağırıp ilk hatada `502 Bad Gateway` dönmek için elle goroutine dizisi ve ham `error channel` kurmak; birden fazla adım hata verdiğinde bloklanan goroutine sızıntısına (*goroutine leak*) ve ilk adım başarısız olduğu halde diğer adımların boşuna çalışmasına yol açar. Bunun yerine paylaşımlı `context` iptali sağlayan **`errgroup.WithContext`** tercih edilmelidir.
- **Kubernetes'te Kullanıcı Kodu Çalıştıran Pod (FaaS / ZIP / Python Runner):** Kullanıcının yüklediği Python betiğini veya ZIP paketini alıp tek kullanımlık bir Kubernetes pod'unda çalıştırıp kapatan mimarilerde yalnızca girdi validasyonuna güvenilemez; pod çekirdek paylaşımı, iç ağ taraması ve kaynak sömürüsü risklerine karşı mutlaka sandbox izolasyonuna alınmalıdır. 

  Biz Sizi Arayacağız: Bölüm 1

### 1.2. Biz Sizi Arayacağız — Bölüm 2 (Spring Boot 3, Webhook PR & 500K Konser Tasarımı)

Oturumun ham kaydında üretim arızalarının semptom-kök neden analizi ve sistem tasarımındaki yanıltıcı çözümler detaylandırılmaktadır:

- **`open-in-view=true` Arızasının Semptom Anatomisi:** `Connection is not available, request timed out after 30000 ms` hatası alındığında **veritabanı CPU'su neredeyse boşta (%0'a yakın)** dururken **uygulama servisinin CPU'su tavan yapar**. Jackson controller katmanında `Order` içindeki lazy koleksiyonları serileştirirken DB bağlantıları iş yapmadan açık tutulur ve havuz kilitlenir.
- **3 Pod'lu `@Scheduled` İşinde "3 İptal Maili" Hatası:** Süresi dolan siparişleri iptal eden zamanlanmış görev 3 pod'da aynı anda tetiklendiğinde, her pod aynı kayıtları çekip durumu günceller ve `mailClient.sendOrderCanceledMail()` üzerinden müşteriye **aynı sipariş için 3 ayrı iptal e-postası** gönderir.
- **Canlı Pod İçinde `javac` (Java Compiler) Bulunmaması:** Canlı ortamdaki bir pod'a `kubectl exec` ile girildiğinde `.java` dosyası derlenememesi bir eksiklik değil, doğru bir güvenlik ve imaj sıkılaştırma pratiğidir; üretim Docker imajında derleyici (JDK) değil yalnızca çalışma zamanı (**JRE**) ve derlenmiş JAR bulunmalıdır.
- **`PaymentWebhookController` PR İncelemesindeki Gizli Hatalar:** Adayın sorunsuz görerek geçtiği ödeme webhook PR'ında `@Transactional` anotasyonu Service yerine doğrudan **Controller** katmanına konulmuştur (DB ile ilgisiz HTTP işleme ve harici `ShipmentClient` çağrısı boyunca DB oturumu açık kalır); ayrıca dışarıya açık webhook ucunda imza doğrulaması ve `traceNumber` bazlı *idempotency* kontrolü eksiktir.
- **Konser Biletleme (20.000 Koltuk / 500.000 Kullanıcı) — "20.000 Bot Blokajı":** Cumartesi 12:00'de açılan satışta koltuğu seçen ilk kişiye doğrudan 10 dakikalık Redis TTL kilidi verilirse, 500.000 istek içindeki **20.000 sahte/bot kullanıcı** tüm koltukları ilk saniyede kilitleyip ödeme yapmaz; gerçek alıcılar 10 dakika boyunca etkinliği *"Tükendi"* sanarak sayfayı terk eder. Doğru ürün/mimari akışı; **Pending List / Sanal Bekleme Odası** (*"Şu an 12. sıradasınız -> 1. sıradasınız"*), koltuk haritası statik varlıklarının **CDN**'den sunulması ve koltuk doluluk değişimlerinin arka planda **WebSocket / SSE** ile haritaya akıtılmasıdır.
- **"Araya Kafka Koyarsak 400 DB Bağlantısı Sorunu Çözülür" Yanılgısı:** 40 API pod'unun açtığı 400 bağlantının AWS RDS varsayılan (~100) bağlantı limitini patlatmasını önlemek için siparişi Kafka'ya atmak sorunu çözmez, yalnızca taşır: kuyruktaki yığını eritmek için bu kez **consumer pod sayısı 40'a çıkar** ve yine DB bağlantı limiti aşılır. Gerçek altyapı çözümü PostgreSQL önüne **PgBouncer** konumlandırmak ve consumer tüketim hızını (*backpressure*) kontrollü tutmaktır. 

  Biz Sizi Arayacağız: Bölüm 2

### 1.3. Biz Sizi Arayacağız — Bölüm 3 (Go `orders/cancel` PR, Port Anatomisi & 2M Kampanya Tasarımı)

Go mikroservis PR incelemesi ve bildirim mimarisi tartışmasında kritik tasarım hataları ele alınmaktadır:

- **`POST /orders/cancel` PR'ında "Sahte Idempotency" ve İstemci Kaynaklı İade Tutarı:** Endpoint aynı request body ile 10 kez çağrıldığında her seferinde hata vermeden `200 OK` (`status: refunded`) döndüğü için yüzeysel olarak *idempotent* görünür; fakat içeride *"bu sipariş daha önce iade edildi mi?"* kontrolü olmadığından arka planda **10 kez gerçek para iadesi (`Refund`)** tetiklenir. Ayrıca iade edilecek `amount` değerinin doğrudan istemci isteğinden okunması ve yerel `store`, harici `payment` ve `inventory` (`Release`) servisleri arasındaki kısmi çökme senaryoları veri tutarsızlığı yaratır.
- **`sql.Rows` Sızıntısının Çift Taraflı Port ve Bellek Maliyeti:** Go uygulaması DB bağlantısı açtığında hem kendi işletim sistemi tarafında bir port ve bellek ayırır hem de veritabanı sunucusunda o bağlantıya özel bir port, RAM ve CPU rezerve edilir. Sorgudan **hiç kayıt dönmese bile** `defer rows.Close()` çağrılmazsa bu kaynaklar havuza iade edilmez.
- **Neden Her Yerde `ConcurrentHashMap` Kullanılmaz?** Thread-safe veri yapıları kilit (*locking*) maliyeti nedeniyle sisteme ek CPU ve gecikme yükü bindirir; eşzamanlı erişim olmayan veya tamamen tek bir thread/goroutine içinde sıralı (*sequential*) ilerleyen akışlarda standart `map` / `HashMap` kullanılmalıdır.
- **Bildirim Sisteminde Kuyruk Açlığı (Queue Starvation) ve Upstream Dayanıklılığı:** Dakikada 3.000 sipariş olayı işleyen bir e-ticaret sisteminde pazarlama ekibinin 1–2 milyon kampanya mesajını aynı *direct work queue* içine basması, o anda sipariş veren kullanıcıların onay/kargo SMS ve e-postalarının saatlerce kampanya yığınının arkasında beklemesine yol açar. İşlem bildirimleri ile pazarlama mesajları **Priority Queue** veya fiziksel olarak ayrılmış kuyruklarla izole edilmeli; ayrıca Sipariş ve Kampanya servisleri ile Bildirim Servisi arasına da *durable* kuyruk konularak servis kesintilerinde olay kaybı önlenmelidir. 

  Biz Sizi Arayacağız: Bölüm 3

### 1.4. Biz Sizi Arayacağız — Bölüm 4 (FastAPI `password-reset` PR, `50 MB/sn` Hesabı & CSV Export PR)

Bu bölümün ham kaydında önceki özetlerde yer almayan iki ayrı PR incelemesi ve canlı kapasite hesabı bulunmaktadır:

- **FastAPI `password-reset` PR'ındaki 4 Kritik Bulgu:**

  - *Log'a Şifre Sıfırlama Linki Basılması:* Kullanıcının gizli `reset URL` / token bilgisinin doğrudan uygulama loguna yazılması ciddi hesap ele geçirme riski doğurur.
  - *User Enumeration (`404 Not Found` Yasağı):* Şifre sıfırlama akışında girilen e-posta sistemde yoksa *"kullanıcı bulunamadı"* dönülmez; saldırganın kayıtlı kullanıcıları taramasını engellemek için kayıtlı olsa da olmasa da *"Eğer e-posta adresiniz sistemimizde kayıtlıysa yakında sıfırlama bağlantısı alacaksınız"* mesajı dönülür.
  - *Zayıf Token Üretimi ve Kısa TTL Yanılgısı:* *"TTL 30 dakika (veya MFA'de 1,5 dakika), sorun olmaz"* yaklaşımı Zero Trust ilkesine aykırıdır; karakter tekrarı yapabilen zayıf rastgele üreticiler yerine kriptografik güvenli token üretimi kullanılmalı, geçici token'lar hash'lenerek veya TTL destekli Redis üzerinde tutulmalıdır.
  - *Modül Seviyesinde Global DB Session:* Bağlantı havuzu yerine `session` nesnesinin modül bazında global açılması, eşzamanlı tüm kullanıcı isteklerini tek bir transaction içine sokar; tek bir isteğin hatası o andaki diğer kullanıcıların işlemlerini de `rollback` eder.
- **İlan Platformu Fotoğraf Yükleme Kapasite Hesabı (`50 MB/sn` RAM Boğulması):** Günde 200.000 yeni ilan, ilan başına ortalama 5 fotoğraf (maks. 10) ve günlük 20 milyon görüntüleme alan sistemde: günde 200.000×5=1.000.000200.000 \times 5 = 1.000.000200.000×5=1.000.000 fotoğraf yüklenir; bu da saniyede ortalama 1.000.000/86.400≈11,51.000.000 / 86.400 \approx 11,51.000.000/86.400≈11,5 fotoğraf ve fotoğraf başına 5 MB üzerinden **saniyede ~50 MB sürekli yükleme trafiği** demektir. Bu dosyaları doğrudan FastAPI pod'larına göndermek, her fotoğrafı API pod'unun RAM'ine yükleyerek diğer `/products` uçlarını hizmet veremez hale getirir. Çözüm; dosyaları doğrudan **S3 / MinIO** nesne depolamaya almak, işleme/yazma adımlarını **RabbitMQ + kuyruk derinliğine göre ölçeklenen K8s worker'lara** devretmek ve 20 milyon okumayı **CDN** üzerinden sunmaktır.
- **Java/Spring Admin CSV Export (`OrderExportService`) PR İncelemesi:**

  - *Eksik Admin Yetki Kontrolü:* Tüm siparişleri dışa aktaran admin ucunda açık yetki kontrolü görülmediğinde *"SecurityConfig'de tanımlanmıştır"* varsayımıyla PR onaylanmamalı, açık yetkilendirme doğrulanmalıdır.
  - *`LocalDate` →\rightarrow→ `Instant` Zaman Dilimi Hatası:* Sunucu saat dilimine duyarlı tarih dönüşümleri bitiş tarihi sınırlarında veri kaymasına neden olur.
  - *`StringBuilder` ile Elle CSV Birleştirme:* `productName` ve tutarları virgülle `StringBuilder` içinde birleştirmek hem ürün adında virgül/özel karakter olduğunda CSV yapısını bozar hem de büyük tarih aralıklarında belleği şişirir.
- **DTO Döngüsel Referans (`Cyclic Dependency`) ve Anket Süre Sınırı:** Entity yerine DTO kullanılsa bile `OrderDTO` ↔\leftrightarrow↔ `OrderItemDTO` arasında çift yönlü referans kurulursa Jackson yine sonsuz döngüye girer; DTO şemaları tek yönlü tasarlanmalıdır. Anket (poll) tasarımında ise süre penceresi (60 sn / 60 dk) dolduktan sonra gelen yazma istekleri kesin olarak reddedilmeli ve yüksek çakışmalı yazmalarda DB tablo/satır kilidi veya **Redis Distributed Lock** kullanılmalıdır. 

  Biz Sizi Arayacağız: Bölüm 4

### 1.5. AI Agents, Agent Substrate & Kurumsal Kod İnceleme Mimarisi

Canlı yayın transkriptinde otonom ajan altyapısının çalışma mekaniği ve AI destekli mühendislik yönetişimi ayrıntılı biçimde açıklanmaktadır:

- **Deterministik Linting vs. "Çok Konuşan (Noisy)" AI Code Review:** Yapay zekânın ürettiği kodda sentaks veya *"bir sınıfta en fazla 3 bağımlılık olsun"* gibi yapısal kuralları insan gözüyle kontrol etmek yerine **Checkstyle / linter** kurallarıyla otomatik doğrulamak gerekir. LLM tabanlı kod inceleyiciler `@Transactional` içindeki `emailService` çağrısı gibi çapraz hataları çok iyi yakalar ancak **çok gürültülüdür (*noisy*)**; mühendisin görevi gürültüyü filtreleyip gerçekten kritik bulguları ayıklamak, PR sürecini ise **SecOps ve DevOps** inceleme kapılarıyla desteklemektir.
- **Çok Kiracılı (Multi-Tenant) Yoğunluk ve `gVisor` Gerekçesi:** Tek büyük sunucu *Single Point of Failure (SPOF)* yaratır, her müşteriye/ajana ayrı fiziksel makine veya tam VM açmak ise yüksek maliyet doğurur. Çoklu sunucuda farklı müşterilerin/ajanların iş yüklerini aynı makine üzerinde güvenle sıkıştırmak için **`gVisor`** / microVM tabanlı sandbox izolasyonu uygulanır.
- **Agent Substrate "Zero-Idle" ve Alt-Saniye Durum Taşıma (*State Teleportation*):** Klasik mimarilerde ya bağlamı korumak için boşta bekleyen pahalı RAM'e para ödenir ya da sıfıra ölçekleyip (*scale-to-zero*) bağlam kaybedilir. **Agent Substrate**, mantıksal oturumu (**`Actor`**) fiziksel işlemciden (**`Worker`**) ayırarak aktif ajan durumunu cluster içinde **1 saniyenin altında** farklı worker'lara taşıyabilir; yönetim tarafında `kubectl` eklentileri için **`krew`** kullanılır.
- **Merkezi MCP Gateway + Knowledge Base + Skills Mimarisi:** `ask claude to implement this issue` etiketiyle (`queued` →\rightarrow→ `working`) tetiklenen geçici K8s `claude-runner` pod'ları ayağa kalktığında normalde yalnızca GitHub Issue veya Jira görevini görür. Lokal kurulumlar yerine merkezi bir **MCP Gateway, Knowledge Base ve Agent Skills** (ör. Addy Osmani review skill) servisi bağlandığında her geçici runner kurumsal hafızaya anında erişir.
- **HashiCorp Vault Dinamik Secret Engine + Spring Vault:** Vault yalnızca statik şifre kasası değildir; AWS Secrets Manager veya veritabanlarıyla konuşan **engine** katmanı sayesinde talep anında **geçici (ephemeral/dynamic) kimlik bilgileri** üretebilir ve uygulamalar çalışma zamanında **Spring Vault** ile bu sırları güvenli şekilde çeker. 

  AI Agents & Kubernetes

### 1.6. Spring Security ile Google Login (React + Vite + Spring Boot)

Uygulamalı kodlama videosunun transkriptinde uçtan uca kurulum ve güvenlik sınırları adım adım gösterilmektedir:

- **Teknoloji Yığını ve BFF Yaklaşımı:** `Create React App` 2025'te emekliye ayrıldığı için önyüzde **Vite + React + TypeScript**, arkayüzde **Spring Boot 4.1.2 (Java 27)**, veri katmanında **PostgreSQL + Flyway** kullanılır. Tarayıcı tabanlı uygulamalarda tüm Google token'larının sunucuda tutulduğu mimari (videoda RFC 1017 / 1117 olarak anılan IETF Browser-Based Apps BFF yaklaşımı) uygulanır.
- **Google Cloud Console ve Vite Tek-Origin İllüzyonu:** Google Auth Platform üzerinde `External` consent screen ve Vite portunu gösteren tek bir Redirect URI (`http://localhost:5173/login/oauth2/code/google`) tanımlanır; uygulama *Testing* modundayken test kullanıcısı açıkça listeye eklenir. Vite proxy `/api`, `/oauth2`, `/login` ve `/logout` yollarını Spring'e aktarır; React uygulaması ne authorization code'u ne PKCE verifier'ı ne de `client_secret`, `access_token` veya `refresh_token`'ı görür.
- **4 Katmanlı `SecurityConfig` ve CSRF Döngüsü:** `/api/**` uçlarına kimlik şartı koşulur, oturumsuz `/api/me` çağrılarında login yönlendirmesi yerine `401` dönülür, `JSESSIONID` (`HttpOnly`, `SameSite=Strict`) ile oturum yönetilir ve JavaScript'in okuyabildiği tek çerez olan `XSRF-TOKEN` her `POST` isteğinde `X-XSRF-TOKEN` header'ı içinde doğrulanır.
- **Token Kolonsuz `users` Tablosu ve 3 Production Adımı:** `AppUserService extends OidcUserService` ile kullanıcı değişebilen e-posta yerine değişmez **`provider + subject_id`** üzerinden kaydedilir, her girişte ad/e-posta/son giriş zamanı güncellenir ve veritabanı tablosunda hiçbir token kolonu tutulmaz. Canlıya çıkarken: (1) Google Redirect URI gerçek domain'e çekilir, (2) React ve API aynı domain/reverse proxy arkasına alınır, (3) HTTPS üzerinde çerezlere `Secure` bayrağı eklenir. 

  Spring Security ile Google Login, React + Spring Boot

### 1.7. 10 Dakikada RabbitMQ Öğren (Kubernetes Operator & Kaos Testi)

Uygulamalı cluster kurulumu ve lider pod silme deneyinin ham detayları şunlardır:

- **Altyapı ve Operatör Kurulumu:** 4 node'lu (`1 control-plane + 3 worker`) `kind` kümesinde webhook sertifikaları için önce **`cert-manager`**, ardından **RabbitMQ Cluster Operator `2.23.3`** kurulur; `shop` adlı CRD ile 3 replikalı **RabbitMQ `4.4.1`** her worker node'a birer pod düşecek şekilde ayağa kaldırılır ve **Spring Boot `4.2.0`** uygulamasına Secret üzerinden bağlanır.
- **Topoloji Kanıtları ve Çoklu Eşleşme:** *Work Queue* boş isimli (`""`) default exchange ile `1001..1006` siparişlerini tek/çift olarak iki worker'a böler (çoklu producer yazımı = *fan-in*). *Fanout* (`order.placed`) tek mesajı `email`, `stock`, `invoice` kuyruklarına kopyalar. *Direct* (`payment`) `3001`'i (`success`) kargoya, `3002`'yi (`failed`) desteğe yollar. *Topic* (`order.events`) üzerinde `turkey` (`order.tr.*`), `cancellations` (`order.*.cancelled`) ve `audit` (`#`) bağlıyken gönderilen **`order.tr.cancelled` mesajı iki kuralı ve `#` jokerini sağladığı için 3 kuyruğa birden düşer**, `order.de.created` ise yalnızca `audit` kuyruğuna gider.
- **Yönetim Arayüzü Kısaltmaları ve Quorum Queue Lider Silme Deneyi:** Kuyruk argümanları `D` (*durable*), `TTL` (`60.000 ms`), `Lim` (`1000` mesaj sınırı), `DLX` (*Dead Letter Exchange*), `Pri` (maksimum öncelik `10`) ve `Unacked` (teslim edilmiş ama onayı dönmemiş mesaj) olarak izlenir. **Quorum Queue** (`orders`) lideri `shop-server-0` üzerinde 20 sipariş işlenirken lider pod silindiğinde liderlik `shop-server-2`'ye geçer, operatör silinen pod'u yeniden kurar ve **20 siparişin tamamı kayıpsız tamamlanır**; ancak bağlantı koptuğu sırada onayı yolda olan **`1009` ve `1010` numaralı siparişler ikinci kez işlenir** (*at-least-once* teslimatın canlı kanıtı). 

  10 Dakikada RabbitMQ Öğren

### 1.8. 10 Dakikada Kafka Öğren (Kafka 4 KRaft, Rebalance & DLQ)

Kafka 4 kümesi üzerindeki canlı yük ve kesinti testinin satır arası bulguları şunlardır:

- **ZooKeeper'sız Kafka 4 (Strimzi + KRaft):** 4 node'lu K8s kümesinde Helm ile kurulan Strimzi operatörü, her biri hem *controller* hem *broker* rolü üstlenen 3 node'lu **Kafka 4** kümesini **KRaft** konsensüsüyle yönetir.
- **45 Saniye Heartbeat / OOM Kesintisi ve Cooperative Sticky Rebalance:** Saniyede 40 tıklama (`clicks` topic, 4 partition: `P0..P3`) akan sistemde `analytics` grubundaki 3 pod'dan (`A`: 2 partition, `B`: 1, `C`: 1) `C` pod'u bellek yetersizliğinden (OOM) kapandığında *heartbeat* kesilir; **45 saniyelik `session.timeout`** süresince mesajlar `P3` içinde güvenle birikir. Süre dolunca koordinatör `C`'yi gruptan çıkarır; **Cooperative Sticky** protokolü sayesinde `A` ve `B` ellerindeki partition'ları okumayı hiç durdurmaz, yalnızca sahipsiz kalan `P3` `B`'ye devredilir ve son commit edilen offset'ten okumaya devam edilir.
- **Bloklamayan Retry Topic ve DLQ Akışı:** Örneğin `12,50` gibi hatalı formatlı bir ödeme mesajı ana partition üzerinde bekletilirse arkasındaki tüm mesajları kilitler; `@RetryableTopic` (`attempts=3`, backoff) ile mesaj `payments-retry` ve ardından hata başlıklarıyla `payments-dlq` topic'ine taşınır, `@DltHandler` ile izlenir ve `enable-auto-commit=false` + `manual_immediate` ile çift taraflı idempotency korunur. 

  10 Dakikada Kafka Öğren

### 1.9. 5 Dakikada Redis Pub/Sub vs. Stream (Stripe Webhook Vakası)

Gerçek bir gece deployment kazası üzerinden mesaj kalıcılığı ve kurtarma mekanizması kanıtlanmaktadır:

- **"Loglarda Tek Hata Yok Ama Ödeme Kayboldu" Vakası:** Gece yapılan dağıtımda worker 30 saniye kapalı kalır; bu sırada ödeme yapan müşterinin Stripe webhook'u Go sunucusuna ulaşır, sunucu `rdb.Publish("payments", ...)` çağırıp Stripe'a `200 OK` döner. O an dinleyici olmadığı için `PUBLISH` komutu `0` döner ve mesaj hiçbir yere yazılmadan kaybolur; müşterinin kartından para çekilir ama hesabı ücretsiz planda kalır.
- **Redis Stream, Çift Consumer Group ve `XAUTOCLAIM` Zamanlaması:** `XADD` (`milisaniye-sıra_no` ID yapısı ve `MAXLEN ~ 10000` yaklaşık kırpma) ile mesajlar disk/RAM logunda saklanır. Aynı stream üzerinde hem **abonelik aktivasyonu** hem **fatura gönderimi** için iki ayrı Consumer Group açılır (`XREADGROUP ... >` yeni mesajları çeker, `XACK` onaylar). İşlem ortasında `kill` edilen `worker-2`'nin mesajı `XPENDING` listesinde kalır; `worker-1` **5 saniyede bir** pending listesini tarayıp **15 saniyedir onaylanmamış** mesajları **`XAUTOCLAIM`** ile devralarak işler ve `stripe events resend` tekrarlarına karşı event ID ile mükerrer çalışmayı önler.
- **Tek Soruluk Mimari Seçim Kuralı:** Açık tarayıcı sekmesine *"Ödemen alındı"* bildirimi basmak için Pub/Sub hâlâ en pratik yoldur (sekme kapalıysa kullanıcı sayfayı yenilediğinde güncel durumu DB'den görür). Seçim şu tek soruyla yapılır: **"Bu mesaj kaybolursa biri zarar görür mü?"** Cevap evet ise **Stream**, hayır ise **Pub/Sub** kullanılır. 

  5 Dakikada Redis Pub/Sub ve Stream Öğren

### 1.10. 30 Dakikada Redis Öğren (Önbellek Performansı ve 4 Klasik Hata)

Temel veri yapıları ve önbellekleme pratiğinin script detayları şunlardır:

- **Disk Taramasından RAM Hızına:** Veritabanı sorgularıyla **300 ms** süren REST API yanıtları Redis sonrasında **20 ms**'ye, sıcak önbellek okumalarında (`GET photos` örneği) **1–2 ms**'ye iner; kurulum sonrası sağlık kontrolü `redis-cli ping` →\rightarrow→ `PONG` ile doğrulanır.
- **Veri Yapıları ve Önbellek Tuzakları:** String (`SET`/`GET`, `SETEX`), görev kuyruğu mantığında List (`LPUSH tasks deploy`, `POP`), nesne alanları için Hash (`HSET`/`HGETALL`) ve anlık kanal yayını için `SUBSCRIBE`/`PUBLISH` kullanılır. Üretimde kaçınılması gereken 4 hata: (1) TTL vermeyip veriyi sonsuza dek RAM'de unutmak, (2) yanlış/kısa TTL ile erken veri silinmesi, (3) `userID` gibi ayırt edici anahtar kullanmayıp farklı kullanıcının verisinin üzerine yazmak (*key collision*) ve (4) **Cache Invalidation** adımını atlamaktır. 

  ⚡ 30 Dakikada Redis Öğren! | Gerçek Kodlarla Cache, Veri Yapıları ve Performans

### 1.11. REST API Kullanıcı Yönetimi (Rust + Axum + Keycloak + Swagger)

Rust ekosisteminde sıfırdan kimlik doğrulama yazmak yerine kurumsal IAM entegrasyonunun kod seviyesindeki ayrıntıları şunlardır:

- **Keycloak Realm ve Audience (`aud`) Mapper:** Ortamları veya kiracıları (`dev`, `staging`, `prod`) ayırmak için Keycloak **Realm** yapısı kullanılır. `product-api` istemcisi için özel bir **Audience (`aud`) Protocol Mapper** tanımlanarak JWT içine hedef API bilgisi gömülür ve farklı istemci token'larının kabul edilmesi önlenir.
- **Rust Crate Mimarisi ve `401` vs. `500` Hata Ayrımı:** `jsonwebtoken`, `reqwest`, `once_cell` (JWKS public sertifikalarını bellekte önbellekleme), `thiserror` ve `utoipa` kullanılır. `AuthError` enum'u `IntoResponse` (Java'daki `@ControllerAdvice` karşılığı) ile HTTP yanıtına çevrilirken: eksik/hatalı `Authorization: Bearer <token>` veya geçersiz imza/süre durumları **`401 Unauthorized`** döner; ancak sunucunun Keycloak'tan JWKS sertifikalarını çekememesi (`JwksError`) istemcinin suçu olmadığı için **`500 Internal Server Error`** döner.
- **Derleme Zamanı Güvenli `FromRequestParts` Extractor ve OpenAPI Kilidi:** `AuthenticatedUser` (`user_id`, `username`, `email`, `roles`) Axum `FromRequestParts` trait'ini uygular; handler imzasına ilk parametre olarak eklendiğinde doğrulama derleme zamanında zorunlu hale gelir. `utoipa` `SecurityAddon` ile Swagger UI üzerine `Bearer JWT` (`Authorize` kilidi) eklenir. 

  REST API Tamam da... Kullanıcıları Ne Yapacağız?

### 1.12. Java 25 — JEP 511 (`Module Import Declarations`)

`java.base` modülü içindeki `java.util`, `java.nio.file` (`Files`, `Path`), `java.time` ve `java.net` dahil **54 paketin** tamamına, yıldızlı (`*`) olsa dahi 10–15 ayrı satır tutan paket import'ları yerine tek satırlık `import module java.base;` bildirimiyle erişilir; özellikle küçük *utility* sınıfları ve script tarzı dosyalarda okunabilirliği artırır. 

Java 25 İle Gelen Özellikler - Module Import Declaration #java #softwaredevelopment

### 1.13. Güvenli Uygulama ve Platform Geliştirme (15 Kritik Güvenlik Prensibi)

Şifreleme maliyeti, token yaşam döngüsü ve altyapı izolasyonuna dair script vurguları şunlardır:

- **Listeleme Ekranında "50 Kayıt Decrypt Etme" Anti-Paterni:** Şifreleme ve şifre çözme yüksek CPU tüketen işlemlerdir; ürünleri veya kayıtları listeleyen bir uçta 50 satırdaki gizli alanı tek tek decrypt edip dönmek servis performansını çökertir. Gizli alanlar listede maskeli tutulmalı, yalnızca kullanıcı örneğin API anahtarının yanındaki **"Show (Göster)"** butonuna bastığında tekil olarak decrypt edilmelidir (*lazy decryption*).
- **Token ve API Key Ömür Politikası:** Stateless JWT mimarisinde kısa ömürlü `access_token` (**15–30 dakika**) ile kullanıcıyı kesintiye uğratmadan arka planda yenileme yapan uzun ömürlü `refresh_token` birlikte kullanılır. Kullanıcı API anahtarları süresiz verilmemeli; örneğin **90 günlük** geçerlilik süresi, düzenli **rotation** ve sızıntı anında anlık **revocation** uygulanmalıdır.
- **Platform Katmanı:** Kubernetes'te **External Secrets Operator (ESO)**, SQL Injection'a karşı ORM (`GORM` vb.) ve parametreli sorgular, CI/CD'de otomatik zafiyet/DAST taraması, bastion/session manager arkasında özel ağa (*private network*) izole veritabanları, SSO ve **container image signing** birlikte işletilmelidir. 

  🔐 Güvenli Uygulama ve Platform Geliştirme - 15 Kritik Güvenlik Prensibi

# Bölüm 2: Genişletilmiş Üretim Mühendisliği Kuralları Seti (Ruleset v4.0)

YAML

```
name: production-backend-platform-architect
version: 4.0
scope: Spring Boot (3/4, Java 21-27), Go, Python (FastAPI), Rust (Axum), PostgreSQL/PgBouncer, RabbitMQ, Kafka 4 (KRaft), Redis (Cache & Streams), OAuth2/OIDC (Keycloak/Google BFF), Kubernetes, AI Agent Governance
quality_framework: CMMI Level 4 (Quantitatively Managed)
```

### Öncelik Seviyeleri (Severity Policy)

- **`[BLOCKER]`**: Veri kaybı, finansal/stok tutarsızlığı, kimlik/yetki zafiyeti, *race condition* veya pod çökmesine yol açan ihlal. Çözülmeden birleştirilemez.
- **`[CRITICAL]`**: Bağlantı sızıntısı, kuyruk açlığı, ölçeklenme dar boğazı veya P99 gecikme sapması yaratan tasarım hatası. Yazılı **ADR** olmadan istisna tanınmaz.
- **`[STANDARD]`**: Kod ergonomisi, bakım maliyeti ve modüler temizlik kuralları.

### 2.1. Veritabanı, Sınır Bazlı DTO İzolasyonu, Export ve Havuz Kuralları

- **`[BLOCKER]` `RULE-DB-01` — Transaction Giriş Noktası:** `@Transactional` yalnızca başka bir sınıftan çağrılan **ilk servis giriş metoduna** konulur. Aynı sınıf içi (*self-invocation*) çağrılarda Spring AOP proxy devreye girmez (`checkout` →\rightarrow→ `createOrder` vakasında stokların kısmi düşüp rollback olmaması). `@Transactional` asla **Controller** katmanına konulmaz.
- **`[CRITICAL]` `RULE-DB-02` — Atomiklik ve Exception Rollback:** Transaction içinde kısmi `try/catch` ile atomikliği bozma ve rollback beklenen sınırda `IOException` gibi *checked exception* fırlatma (veya `rollbackFor = Exception.class` tanımla). Salt okunur akışları `@Transactional(readOnly = true)` olarak işaretle.
- **`[BLOCKER]` `RULE-DB-03` — Harici Çağrı İzolasyonu:** Transaction açıkken `emailService`, `ShipmentClient` veya harici HTTP/gRPC çağrısı yapma.
- **`[CRITICAL]` `RULE-DB-04` — `AFTER_COMMIT` vs. Transactional Outbox:** Süreç içi yan etkilerde `@TransactionalEventListener(phase = TransactionPhase.AFTER_COMMIT)`, mesaj aracılarına (Kafka/RabbitMQ) kesintisiz aktarılması gereken kritik domain olaylarında **Transactional Outbox Pattern** kullan.
- **`[BLOCKER]` `RULE-DB-05` — `open-in-view=false`, Sınır Bazlı DTO ve Projection:**

  - `spring.jpa.open-in-view=false` zorunludur (30 sn HikariCP timeout ve yüksek uygulama CPU yükünü önler).
  - Harici API ve mesaj kuyruğu sınırlarında `@Entity` doğrudan kabul edilemez ve dönülemez; **Write** yolunda immutable DTO + allowlist, **Read** yolunda ise Entity çekip map'lemek yerine doğrudan SQL/JPQL **DTO Projection** kullanılır.
  - DTO şemalarında da `OrderDTO` ↔\leftrightarrow↔ `OrderItemDTO` gibi çift yönlü (*cyclic*) referans kurma; aynı servis içi katmanlarda gereksiz `LocalDTO` üretme.
- **`[BLOCKER]` `RULE-DB-06` — İstek Bazlı ORM Session:** Uygulamada yalnızca *connection pool* global olabilir; modül bazında global DB `session` tanımlanması eşzamanlı isteklerin birbirini `rollback` etmesine yol açtığı için yasaktır.
- **`[BLOCKER]` `RULE-DB-07` — Go Cursor Kapatma ve `PgBouncer`:** Go'da sıfır satır dönse dahi çift taraflı port/RAM sızıntısını önlemek için `defer rows.Close()` ve `rows.Err()` zorunludur (`go vet` / `golangci-lint`). Çoklu pod autoscaling (ör. 40 API veya 40 Kafka consumer pod'u) ve serverless yapılarda PostgreSQL önünde **PgBouncer** konumlandırılır.
- **`[CRITICAL]` `RULE-DB-08` — Güvenli Veri Export, Timezone ve Sayfalama:** Büyük veri/CSV export uçlarında tüm kayıtları bellekte `StringBuilder` ile birleştirme; RFC uyumlu CSV kütüphanesi (CSV injection ve virgül kaçış korumalı) ve *streaming/cursor* okuma kullan. Tarih aralığı filtrelerinde sunucu saat dilimine bağımlı `LocalDate` dönüşümleri yerine açık UTC / `Instant` sınırları kullan; `JOIN FETCH` ile bellek içi sayfalama (`HHH90003004`) yapma. 

  Biz Sizi Arayacağız: Bölüm 3+ 3

### 2.2. Eşzamanlılık, Sınırlı Paralellik ve Yaşam Döngüsü Kuralları

- **`[BLOCKER]` `RULE-CONC-01` — Paylaşılan Durumda Thread-Safety, Lokal Akışta Yalınlık:** Spring `singleton` bean'lerde ve Go HTTP goroutine'lerinde paylaşılan state için `ConcurrentHashMap`, `sync.Mutex`/`sync.Map` veya çoklu replikada **Redis** kullan (Go'da korumasız `map` yazımı `panic handler`'ın yakalayamadığı `fatal error` ile pod'u çökertir). Eşzamanlı erişim olmayan sıralı (*sequential*) lokal değişkenlerde ise gereksiz kilit maliyeti yaratmamak için standart veri yapılarını tercih et; Go testlerini `-race` ile koştur.
- **`[BLOCKER]` `RULE-CONC-02` — Zorunlu HTTP Client Timeout:** `http.Get` gibi `timeout=0` varsayılan istemcileri kullanma (40.000 birikmiş goroutine ve *context switch* kilitlenmesi riski); istemciye açık timeout ve `context.WithTimeout` tanımla.
- **`[BLOCKER]` `RULE-CONC-03` — FastAPI Event Loop Koruması:** `async def` uçlarında bloklayıcı senkron I/O çağırma; asenkron istemci + `await` kullan veya senkron kütüphane zorunluysa ucu `def` olarak tanımla.
- **`[CRITICAL]` `RULE-CONC-04` — Graceful Shutdown ve Kalıcı Kuyruk:** Kubernetes `SIGTERM` →\rightarrow→ `SIGKILL` geçişinde yarıda kesilmemesi gereken arka plan işlerini framework içi `BackgroundTasks` yerine harici mesaj kuyruğuna devret.
- **`[CRITICAL]` `RULE-CONC-05` — Dağıtık `@Scheduled` Kilitleri:** Çoklu pod ortamında mükerrer işlem ve çoklu e-posta gönderimini önlemek için **ShedLock** veya K8s `CronJob` (`concurrencyPolicy: Forbid`) kullan ve izleme/alarm ekle.
- **`[BLOCKER]` `RULE-CONC-06` — Sınırlı Goroutine (Semaphore) ve `errgroup`:** DB veya kuyruktan gelen dinamik sayıda kayıt (ör. 1 milyon satır) için sınırsız goroutine açma; **Semaphore** veya sabit **Worker Pool** ile eşzamanlılığı sınırla. Paralel downstream servis çağrılarında ham `error channel` yerine iptal yayılımı sağlayan **`errgroup.WithContext`** kullan. 

  Biz Sizi Arayacağız: Bölüm 3+ 2

### 2.3. Dağıtık Sistemler, Yüksek Trafik, Mesajlaşma ve Önbellek Kuralları

- **`[CRITICAL]` `RULE-DIST-01` — Merkezi Redis Rate Limiting:** Çoklu replika tutarlılığı için hız sınırlarını TTL'li merkezi **Redis** anahtarlarında (`userID + endpoint` veya güvenilir `X-Forwarded-For`) atomik olarak tut.
- **`[CRITICAL]` `RULE-DIST-02` — Doğrudan Nesne Depolama (S3/MinIO) ve CDN:** Yüksek hacimli medya/fotoğraf yüklemelerini (ör. 50 MB/sn yük) API pod'larının RAM'inden geçirme; **Pre-signed URL** ile doğrudan **S3 / MinIO** katmanına yükle, işleme adımlarını kuyruk + autoscaled K8s worker'lara devret, yoğun okumaları **CDN** + **WebSocket/SSE** ile sun.
- **`[CRITICAL]` `RULE-DIST-03` — Sanal Bekleme Odası (Anti-Bot Hold) ve Süre Penceresi:** Yüksek talepli biletleme/rezervasyon sistemlerinde botların tüm stoğu TTL kilidiyle bloke etmesini önlemek için **Pending List / Sanal Bekleme Odası** uygula. Süreli oylama/anket akışlarında bitiş zamanı geçmiş yazma isteklerini sunucu saatine göre reddet ve yüksek çakışmalı yazmalarda DB kilidi veya **Redis Distributed Lock** kullan.
- **`[BLOCKER]` `RULE-DIST-04` — Gerçek Idempotency (Durum Kontrollü):** Aynı isteğe yalnızca `200 OK` dönüp arka planda işlemi tekrarlamak (*sahte idempotency*) finansal kayıp yaratır; tüm ödeme, iade (`orders/cancel`), webhook ve consumer uçlarında işlem durumu veya benzersiz `event_id` / `Idempotency-Key` veritabanında atomik olarak doğrulanmalıdır. İade tutarı gibi kritik finansal değerleri istemci payload'ından körü körüne alma, sunucu kaydından doğrula.
- **`[CRITICAL]` `RULE-DIST-05` — RabbitMQ Topolojisi ve Kuyruk İzolasyonu:** Producer doğrudan kuyruğa değil **Exchange**'e (`Work`, `Fanout`, `Direct`, `Topic`) yazar. Kuyruklarda `durable`, `TTL`, `x-max-length`, `DLX` ve yüksek erişilebilirlik için **Quorum Queue** kullanılır. Milyonluk pazarlama kampanyalarının anlık işlem/sipariş bildirimlerini aç bırakmasını (*queue starvation*) önlemek için **izole kuyruklar** veya **Priority Queue** ve çoklu SMS/bildirim sağlayıcı *fallback* yapısı zorunludur.
- **`[BLOCKER]` `RULE-KAFKA-01..04` — Kafka 4 (KRaft) Üretim Kuralları:** Kubernetes'te ZooKeeper'sız **KRaft + Strimzi**, sıralama gerektiren olaylarda tutarlı **partition key**, kesintisiz yeniden dengelemede **Cooperative Sticky** assignor, veri kaybına karşı `min.insync.replicas >= 2`, `enable-auto-commit=false` + `manual_immediate`, bloklamayan `@RetryableTopic` ve `@DltHandler` (**DLQ**) ile çift taraflı idempotency uygulanır.
- **`[BLOCKER]` `RULE-REDIS-01..02` — Redis Streams vs. Pub/Sub ve Cache Hijyeni:** *"Mesaj kaybolursa biri zarar görür mü?"* sorusunun yanıtı evet ise Pub/Sub yerine **Redis Streams** (`XADD`, `MAXLEN ~`, `XREADGROUP >`, `XACK` ve çöken worker mesajlarını kurtarmak için periyodik **`XAUTOCLAIM`**) kullanılır. Her cache kaydında uygun **TTL** (`SETEX`), kullanıcı/kiracı bazlı çakışmasız anahtar isimlendirmesi ve güncelleme anında **Cache Invalidation** zorunludur. 

  Biz Sizi Arayacağız: Bölüm 3+ 4

### 2.4. Güvenlik, IAM (Keycloak / OAuth2 BFF), Şifreleme ve Platform Kuralları

- **`[BLOCKER]` `RULE-AUTH-01` — Kurumsal IAM, Audience (`aud`) ve `401` vs. `500` Ayrımı:** Sıfırdan kimlik doğrulama yazmak yerine **Keycloak** veya standart OIDC sağlayıcısı kullan. JWT doğrulamasında `iss`, `exp`, `sub` yanında hedef servis **`aud` (Audience)** eşleşmesini zorunlu tut; derleme zamanı güvenli extractor (`FromRequestParts` / `@AuthenticationPrincipal`) kullan. İstemci token hatalarında `401 Unauthorized`, sunucunun JWKS sertifikasına erişememesi gibi altyapı hatalarında `500 Internal Server Error` dön ve JWKS önbelleğinde anahtar rotasyonunu destekle.
- **`[BLOCKER]` `RULE-SEC-01` — Hassas Veri Loglama Yasağı ve Vault / ESO:** Kredi kartı, şifre sıfırlama bağlantısı (`reset URL`), oturum/API token'ı ve ham *request* gövdelerini loglara yazma. Sırları koda gömme; **HashiCorp Vault** (mümkünse dinamik secret engine + Spring Vault), bulut Secret Manager ve Kubernetes'te **External Secrets Operator (ESO)** üzerinden yönet.
- **`[BLOCKER]` `RULE-SEC-02..04` — Sunucu Taraflı Token (BFF), PKCE, CSRF ve Değişmez Kimlik:** SPA uygulamalarında `localStorage`/`sessionStorage` içinde token tutma; sunucu taraflı **OAuth 2.0 + PKCE + OIDC** mimarisi (çoklu pod ortamında şifreli dağıtık session store ile) kullan. `JSESSIONID` çerezini `HttpOnly`, `SameSite=Strict` ve HTTPS'te `Secure` yap; `XSRF-TOKEN` / `X-XSRF-TOKEN` CSRF doğrulamasını uygula, oturumsuz `/api/**` çağrılarında `401` dön. Kullanıcıları veritabanında token kolonu olmadan **`(provider, subject_id)`** ikilisiyle sakla.
- **`[BLOCKER]` `RULE-SEC-05` — Zero-Trust Şifre Sıfırlama ve Anti-Enumeration:** Şifre sıfırlama uçlarında e-posta sistemde kayıtlı olmasa dahi `404` / *"hesap yok"* dönme; kullanıcı taramasını (*user enumeration*) önlemek için her durumda aynı genel yanıtı dön, kriptografik güvenli (CSPRNG) tek kullanımlık kısa ömürlü token üret ve veritabanında yalnızca özetini (hash) veya TTL'li güvenli depoyu tut.
- **`[BLOCKER]` `RULE-SEC-06` — Fonksiyon/Admin Yetkilendirmesi (BFLA) ve Webhook İmzası:** Admin, raporlama ve CSV export uçlarında güvenlik duvarına veya global ayarlara körü körüne güvenme; metot/route seviyesinde açık rol doğrulaması (`@PreAuthorize` / middleware) ekle. Harici ödeme/üçüncü parti webhook uçlarında kriptografik imza doğrulaması uygula.
- **`[CRITICAL]` `RULE-SEC-07` — Lazy Decryption, API Key Ömrü ve Altyapı Sıkılaştırma:** Listeleme ekranlarında (ör. 50 kayıtlık liste) şifreli alanları topluca decrypt etme; CPU dar boğazını önlemek için yalnızca tekil *"Göster"* aksiyonunda **lazy decryption** uygula. Kısa ömürlü `access_token` (15–30 dk) + `refresh_token` rotasyonu kullan; API anahtarlarına son kullanma tarihi (ör. 90 gün), rotasyon ve anlık iptal (*revoke*) tanımla. ORM/parametreli sorgu, private network DB izolasyonu, otomatik DAST/zafiyet taraması ve **container image signing** uygula. 

  Spring Security ile Google Login, React + Spring Boot+ 4

### 2.5. Kubernetes İmaj Sıkılaştırma, Modern Java ve AI Ajan Yönetişimi

- **`[BLOCKER]` `RULE-K8S-01` — Derleyicisiz (JRE-Only / Distroless) Üretim İmajı ve Kod Sandbox'ı:** Üretim container imajlarında derleyici (`javac`), build araçları ve gereksiz kabuk (shell) bulundurma; multi-stage build ile yalnızca minimal runtime (JRE / distroless) paketle. Kullanıcı veya dış kaynaklı kod/betik çalıştıran iş yüklerini standart pod yerine **`gVisor` / Firecracker microVM** ve sıkı ağ/kimlik kısıtlarıyla izole et.
- **`[STANDARD]` `RULE-JAVA-01` — Java 25 Modül İmport Sadelik Kuralı:** Küçük *utility* ve script tarzı Java 25+ dosyalarında `java.base` altındaki 54 pakete tek satırda erişmek için `import module java.base;` (JEP 511) kullan.
- **`[BLOCKER]` `RULE-GOV-01..02` — AI Ajan Yönetişimi, Gürültü Kontrolü ve Merkezi Bağlam:**

  - Yapay zekâ ajanları Spring Security, ORM veya yerleşik doğrulama katmanlarını atlayıp özel (*custom*) güvenlik kodu yazamaz.
  - Sentaks ve yapısal sınırları (ör. sınıf başına maksimum bağımlılık sayısı) deterministik **Checkstyle / linter** kapılarına devret; AI kod inceleyicilerini gürültüyü (*noise*) azaltacak şekilde yalnızca `[BLOCKER]` ve `[CRITICAL]` mimari hatalara odakla.
  - Otonom ajan runner'larını **gVisor / microVM** (`Actor` / `Worker` ayrımı), **mTLS**, kısa ömürlü `setup token` ve merkezi **MCP Gateway + Knowledge Base + Skills** katmanıyla çalıştır; doğrudan canlıya kod basmayı kapatıp **Pull Request + insan (Dev / SecOps / DevOps) onayı** zorunlu tut. 

    Java 25 İle Gelen Özellikler - Module Import Declaration #java #softwaredevelopment+ 3

# Bölüm 3: Master Kural Matrisi ve CMMI Seviye 4 Nicel Kontrol Tablosu

Aşağıdaki tablolarda yer alan eşik değerleri, süreler ve kontrol sınırları tipik üretim referansları olup servis kritikliğine, iş yükü profiline ve regülasyon kapsamına göre uyarlanmalıdır.

### 3.1. Genişletilmiş Resmi Kural Özeti (38 Temel Kural Kodu)

| Kural ID | Seviye | Alan | Kural Tanımı |
| --- | --- | --- | --- |
| **RULE-DB-01** | `[BLOCKER]` | Spring TX | `@Transactional` yalnızca harici çağrılan ilk servis metoduna eklenir; Controller'a konulmaz ve *self-invocation* yapılmaz. |
| **RULE-DB-02** | `[CRITICAL]` | TX Atomiklik | Kısmi `try/catch` ve *checked exception* (`IOException`) ile rollback/atomiklik bozulmaz; okumalarda `readOnly = true` kullanılır. |
| **RULE-DB-03** | `[BLOCKER]` | TX İzolasyon | Transaction açıkken e-posta, kargo veya harici HTTP/gRPC çağrısı yapılmaz. |
| **RULE-DB-04** | `[CRITICAL]` | Domain Event | İç yan etkilerde `AFTER_COMMIT`, mesaj aracısına giden kritik olaylarda **Transactional Outbox** uygulanır. |
| **RULE-DB-05** | `[BLOCKER]` | DTO / Projection | `open-in-view=false` ayarlanır; dış sınırda DTO, okuma yolunda **DTO Projection** kullanılır, DTO'da döngüsel referans ve iç katmanda `LocalDTO` kurulmaz. |
| **RULE-DB-06** | `[BLOCKER]` | ORM Session | Yalnızca bağlantı havuzu global olabilir; DB `session` nesnesi istek bazlı açılıp kapatılır. |
| **RULE-DB-07** | `[BLOCKER]` | Leak / Pooler | Go'da `defer rows.Close()` + `rows.Err()` zorunludur; çoklu pod/consumer ölçeklenmesinde PostgreSQL önünde **PgBouncer** kullanılır. |
| **RULE-DB-08** | `[CRITICAL]` | Export / Zaman | CSV/veri exportlarında `StringBuilder` yerine streaming + güvenli CSV yazıcı, tarih filtrelerinde UTC/`Instant` kullanılır. |
| **RULE-CONC-01** | `[BLOCKER]` | Thread-Safety | Paylaşılan bellekte thread-safe yapılar (`ConcurrentHashMap`, `sync.Mutex`) veya Redis, sıralı lokal akışta standart yapılar kullanılır (`go test -race`). |
| **RULE-CONC-02** | `[BLOCKER]` | HTTP Timeout | `timeout=0` varsayılan HTTP istemcileri yasaktır; açık timeout ve `context.WithTimeout` tanımlanır. |
| **RULE-CONC-03** | `[BLOCKER]` | Event Loop | FastAPI `async def` içinde bloklayıcı senkron çağrı yapılmaz (`await` veya `def` kullanılır). |
| **RULE-CONC-04** | `[CRITICAL]` | K8s Shutdown | `SIGTERM`/`SIGKILL` sürecinde kaybolmaması gereken işler `BackgroundTasks` yerine kalıcı kuyruğa devredilir. |
| **RULE-CONC-05** | `[CRITICAL]` | Scheduled İşler | Çoklu pod `@Scheduled` görevlerinde mükerrer çalışmayı ve çoklu bildirimi önlemek için **ShedLock** / K8s `CronJob` kullanılır. |
| **RULE-CONC-06** | `[BLOCKER]` | Bounded Go | Dinamik kayıt sayılarında goroutine eşzamanlılığı **Semaphore** ile sınırlanır; paralel alt çağrılarda `errgroup.WithContext` kullanılır. |
| **RULE-DIST-01** | `[CRITICAL]` | Rate Limit | Hız sınırlama sayaçları TTL'li merkezi **Redis** anahtarlarında atomik olarak tutulur. |
| **RULE-DIST-02** | `[CRITICAL]` | Medya & CDN | Ağır dosya yüklemeleri API RAM'i yerine doğrudan **S3/MinIO**'ya alınır, worker'larla işlenir ve okumalar **CDN + WebSocket/SSE** ile sunulur. |
| **RULE-DIST-03** | `[CRITICAL]` | Bekleme Odası | Yüksek talepli satışlarda bot blokajına karşı **Pending List / Bekleme Odası**, süreli anketlerde pencere doğrulaması ve dağıtık kilit uygulanır. |
| **RULE-DIST-04** | `[BLOCKER]` | Idempotency | İade, ödeme, webhook ve consumer uçlarında gerçek durum/ID tabanlı idempotency ve sunucu taraflı tutar doğrulaması uygulanır. |
| **RULE-DIST-05** | `[CRITICAL]` | RabbitMQ | Yayınlar **Exchange** üzerinden yapılır; **Quorum Queue**, `DLX`, sağlayıcı *fallback* ve kampanya/işlem ayrımı için **Priority/İzole Kuyruk** kullanılır. |
| **RULE-KAFKA-01** | `[CRITICAL]` | Kafka KRaft | Kafka 4+ kurulumlarında ZooKeeper yerine **Strimzi + KRaft** mimarisi kullanılır. |
| **RULE-KAFKA-02** | `[CRITICAL]` | Rebalance | Sıralama için tutarlı **partition key**, kesintisiz ölçeklenme için **Cooperative Sticky** rebalance kullanılır. |
| **RULE-KAFKA-03** | `[BLOCKER]` | ISR & Kayıp | `min.insync.replicas >= 2`, idempotent producer ve DB benzersiz anahtarlı consumer idempotency uygulanır. |
| **RULE-KAFKA-04** | `[CRITICAL]` | Retry & DLQ | Manuel ack (`manual_immediate`) kullanılır; hatalı mesajlar ana akışı tıkamadan `@RetryableTopic` ile **DLQ**'ya aktarılır. |
| **RULE-REDIS-01** | `[BLOCKER]` | Redis Stream | Kaybı zarar doğuracak olaylarda Pub/Sub yerine **Redis Streams** (`XADD`, `MAXLEN ~`, `XREADGROUP`, `XACK`, `XAUTOCLAIM`) kullanılır. |
| **RULE-REDIS-02** | `[CRITICAL]` | Cache Hijyeni | Her önbellek anahtarına uygun **TTL**, kullanıcı/alan bazlı benzersiz adlandırma ve **Cache Invalidation** uygulanır. |
| **RULE-AUTH-01** | `[BLOCKER]` | IAM & JWKS | **Keycloak**/OIDC kullanılır; `aud` doğrulaması, tip güvenli extractor ve token hatası (`401`) ile JWKS sunucu hatası (`500`) ayrımı uygulanır. |
| **RULE-SEC-01** | `[BLOCKER]` | Log & Secret | Kart, `reset URL` ve token loglanmaz; sırlar **Vault** (dinamik secret) / **External Secrets Operator** ile yönetilir. |
| **RULE-SEC-02** | `[BLOCKER]` | OAuth2 BFF | Tarayıcı deposunda token tutulmaz; sunucu taraflı **OAuth2 + PKCE + OIDC** uygulanır. |
| **RULE-SEC-03** | `[BLOCKER]` | Cookie & CSRF | Oturum çerezi `HttpOnly`, `SameSite=Strict`, `Secure` yapılır; `XSRF-TOKEN` doğrulanır ve yetkisiz API'de `401` dönülür. |
| **RULE-SEC-04** | `[CRITICAL]` | Kullanıcı ID | Kullanıcılar token kolonu olmaksızın değişmez **`provider + subject_id`** ile saklanır; SPA ve API tek origin arkasında çalışır. |
| **RULE-SEC-05** | `[BLOCKER]` | Password Reset | Şifre sıfırlamada `404` yerine genel yanıt dönülür (*anti-enumeration*), CSPRNG token üretilir ve özet/TTL ile korunur. |
| **RULE-SEC-06** | `[BLOCKER]` | BFLA & Webhook | Admin/export uçlarında açık metot yetkisi, harici webhook uçlarında imza doğrulaması zorunludur. |
| **RULE-SEC-07** | `[CRITICAL]` | Lazy Decrypt | Listelemede toplu şifre çözme yerine tekil **lazy decryption**, 15–30 dk access token, ~90 gün rotasyonlu API key, private DB ve image signing uygulanır. |
| **RULE-K8S-01** | `[BLOCKER]` | Runtime & Pod | Üretim imajında derleyici (`javac`) bulunmaz (JRE/distroless); dış kaynaklı kod çalıştıran pod'lar sandbox içine alınır. |
| **RULE-JAVA-01** | `[STANDARD]` | Java 25 | Küçük *utility*/script dosyalarında `import module java.base;` (JEP 511) tercih edilir. |
| **RULE-GOV-01** | `[BLOCKER]` | AI Sandbox | Ajanlar framework güvenliğini atlayamaz; **gVisor/microVM**, **mTLS**, kısa ömürlü `setup token` ve PR + insan onayı ile çalışır. |
| **RULE-GOV-02** | `[STANDARD]` | AI Bağlam | Yapısal kurallar Checkstyle/linter'a bırakılır, AI review gürültüsü filtrelenir ve runner'lar merkezi **MCP + Knowledge Base** ile beslenir.  Biz Sizi Arayacağız: Bölüm 3+ 4 |

### 3.2. CMMI Seviye 4 Nicel Süreç ve Kalite Kontrol Eşleşmesi

| Süreç / Risk Alanı | İzlenen Nicel Metrik | Tipik Kontrol Hedefi | Doğrulama Aracı (CI / Runtime) |
| --- | --- | --- | --- |
| **Sınır İzolasyonu & Yetki (`RULE-DB-05`, `SEC-06`)** | OWASP API3 (BOPLA) & API5 (BFLA) bulgu sayısı | Kritik/yüksek zafiyet bulunmaması | ArchUnit, Semgrep, DAST, SecOps PR kapısı |
| **ORM & Havuz Sağlığı (`RULE-DB-05`, `DB-07`)** | HikariCP / PgBouncer bekleme süresi & uç başına SQL adedi | Havuz doygunluğu < %70; `HHH90003004 = 0` | Hibernate Stats testleri, Prometheus / OpenTelemetry |
| **Go & Eşzamanlılık (`RULE-DB-07`, `CONC-01..06`)** | Veri yarışı, açık cursor ve goroutine sızıntı sayısı | `-race` ve linter ihlali bulunmaması; kararlı goroutine grafiği | `go test -race`, `golangci-lint` (`sqlclosecheck`, `rowserrcheck`), `pprof` |
| **Mesajlaşma Dayanıklılığı (`RULE-DIST-05`, `KAFKA`, `REDIS-01`)** | Kayıp olay oranı, `XPENDING` yaşı ve kuyruk gecikmesi (*lag*) | Onaylanmış olay kaybının önlenmesi; işlem kuyruğu P99 < hedef SLA | RabbitMQ/Kafka lag alarmları, `XAUTOCLAIM` & DLQ sayaçları |
| **Medya & Kriptografi Yükü (`RULE-DIST-02`, `SEC-07`)** | Pod başına RAM/CPU pik varyansı | Dosya yükleme ve liste uçlarında doğrusal olmayan CPU/RAM sıçraması olmaması | K8s HPA metrikleri, APM CPU flamegraph |
| **AI Ajan Yönetişimi (`RULE-GOV-01..02`)** | PR başına linter geri dönüşü & üretim hata kaçış oranı | Doğrudan `main` commit bulunmaması; deterministik CI kapılarından geçiş | Checkstyle, GitHub Branch Protection, Sandbox denetim izleri  Biz Sizi Arayacağız: Bölüm 3+ 4 |

# Bölüm 4: PR Gate & Self-Review Kontrol Listesi (Script Vakalarından Damıtılmış)

Her kod değişikliği veya AI ajan PR'ı birleştirilmeden önce aşağıdaki maddeler doğrulanır:

1. **Transaction & Session:** `@Transactional` Controller yerine harici çağrılan ilk Service metodunda mı, içinde harici ağ/e-posta çağrısı yok mu ve DB `session` modül seviyesinde global tanımlanmaktan kaçınılmış mı?
2. **DTO, Projection & Export:** `open-in-view=false` ayarlı mı, okuma uçlarında DTO Projection kullanılmış mı, DTO'larda döngüsel referans yok mu ve CSV/rapor uçlarında açık Admin yetkisi + UTC tarih + streaming yazıcı mevcut mu?
3. **Go & FastAPI Güvenliği:** Go'da `defer rows.Close()`, `rows.Err()`, HTTP timeout, dinamik döngülerde Semaphore ve paralel çağrılarda `errgroup.WithContext` kullanılmış mı; FastAPI `async def` içinde bloklayıcı I/O yok mu?
4. **Gerçek Idempotency & Kuyruk İzolasyonu:** İade/ödeme/webhook/consumer uçları yalnızca `200` dönmekle kalmayıp mükerrer yan etkiyi DB/event ID ile engelliyor mu; pazarlama yükü işlem bildirimlerinden ayrılmış mı ve kaybı zarar doğuracak akışlarda Pub/Sub yerine Stream/Quorum Queue/Kafka seçilmiş mi?
5. **Medya, Bekleme Odası & Havuzlama:** Ağır dosya yüklemeleri API pod RAM'i yerine S3/MinIO'ya yönlendirilmiş mi, yüksek çakışmalı satışlarda bot blokajına karşı bekleme listesi düşünülmüş mü ve autoscaling önünde `PgBouncer` var mı?
6. **Zero-Trust Auth & Kriptografi:** Şifre sıfırlamada `404` *user enumeration* ve log'a `reset URL`/kart/token basılması engellenmiş mi; tarayıcıda token tutulmaması (BFF + CSRF), JWKS `aud` kontrolü (`401` vs `500`) ve listeleme uçlarında *lazy decryption* uygulanmış mı?
7. **K8s Runtime & AI Teslimatı:** Production Docker imajı derleyicisiz (JRE/distroless) mi, dış kod çalıştıran pod'lar `gVisor`/microVM içinde mi ve AI değişiklikleri Checkstyle/CI + insan onayından geçti mi? 

   Biz Sizi Arayacağız: Bölüm 3+ 4

Bu v4.0 setini doğrudan tek parça `.md` dosyası olarak indirebileceğin şekilde dışa aktarmamı veya teknoloji bazlı (`.cursor/rules/` altında `spring.mdc`, `go.mdc`, `fastapi.mdc`, `messaging-k8s.mdc`) modüler ajan kurallarına bölmemi ister misin?

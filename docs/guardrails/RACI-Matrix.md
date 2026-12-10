# RACI-Matrix

Durum: koruma belgesi. Ali 10 Aralık 2026 12:00 Dubai'de bu belgelerin `COPUR/chief-orchestrator` deposuna konmasını seçti.

R = Responsible (işi yapan), A = Accountable (sonuçtan sorumlu), C = Consulted (danışılan), I = Informed (bilgilendirilen).

## Matris

| İş | Ali | Engineering Lead | Orkestratör | den-chief | Şef alt ajanları | Hermes | Kaneo |
|---|---|---|---|---|---|---|---|
| Orkestratörün kendi görevleri: intake, kayıt, dağıtım, sağlık kontrolü | A | C | R | I | I | I | I |
| Sorumlu projeler: DEN kartları ve aile sınırları | A | C | R | R | I | I | I |
| Sorumlu şef: den-chief işi uygular | A | I | C | R | C | I | I |
| Şeflerin altındaki alt ajanlar | I | I | I | A | R | I | I |
| Kaneo'ya iş ekleme ve kart takibi | A | R | C | R | I | I | I |
| 8770 API onarımı | A | C | I | R | C | I | I |
| den-chief canlandırma | A | C | I | R | I | C | I |
| Hermes Gemini anahtarının yenilenmesi | A | C | I | R | I | I | I |
| Gereksiz ajanların handoff ile kapatılması | A | R | C | C | I | I | I |
| Onaylı LaunchAgent'ların çalışır tutulması | A | R | C | I | I | I | I |
| Şeflerin GUI takibi | A | C | I | I | I | R | I |
| Ali'ye ve paydaşlara rapor | I | R | I | C | I | C | I |

Not: den-chief şu an sağlıksız olduğu için "R" olduğu işleri fiilen yapamıyor. Hermes "R" olduğu GUI takibini, geçersiz Gemini anahtarı yüzünden yapamıyor. Yeni geçerli anahtar Ali'nin kararıdır.

## Raporlama kanalları

| Kanal | Kim yazar | Kim okur | Rapor türü |
|---|---|---|---|
| Kaneo kartı ve yorum | Orkestratör ve şefler | Ali, Engineering Lead | Kart durumu, START / PROGRESS / DONE, needs_refinement |
| Bu sohbet | Engineering Lead | Ali | Durum kartı: ne yapıldı, ne takıldı, karar gerekenler |
| Sesli görüşme | Engineering Lead | Ali | Tek cümlelik özet. Görüşme kapanınca ayrıntı sohbete yazılır |
| Hermes görev kaydı | Hermes | Engineering Lead | delivered, failed, blocked veya expired, kanıt ile |
| Handoff dosyası | Kapatan taraf | Sonraki oturum | Kararlar, bitenler, kalanlar, silinmeyen metodoloji |
| Orkestratör denetim kaydı | Orkestratör | Engineering Lead | Dağıtım, atama ve intake sonucu |

## Diyagram

![Sorumluluk modeli](diagrams/raci-class.svg)

## Fonksiyonel olmayan gereksinimler

- Güvenlik: kimlik doğrulama ve RBAC zorunlu. Sırlar git dışında. Raporlarda anahtar yazılmaz.
- CVE taraması: osv-scanner, gitleaks, 0security, trivy ve SBOM kapıları.
- Sürüm doğrulama: özellik bazında geri alma ve sürüm karşılaştırması.
- Silmeme: metodoloji, skills, rules, briefs, ADR ve konuşma geçmişi silinmez.
- Dağıtım: API tercih edilir. GUI yedektir.
- Konteyner: orkestrasyon konteyner servisleri ve Temporal koreografisiyle macOS'tan bağımsızdır.

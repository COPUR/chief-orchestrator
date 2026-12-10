# PRD-Implementation

Durum: koruma belgesi. Ali 10 Aralık 2026 12:00 Dubai'de bu belgelerin `COPUR/chief-orchestrator` deposuna konmasını seçti. Ölçüm zamanı: 10 Aralık 2026, 11:25 Dubai.

## Şu anki uygulama

Öncelik orkestratör implementasyonunu bitirmektir. İş dağıtım modeli: Ali Kaneo'ya iş ekler, şefler oradan otonom alır. API birincil yoldur. API çalışmazsa GUI yedek olabilir.

DEN-109 açıldı. Kartın kapsamı: 8770 API onarımı, den-chief canlandırma, Hermes Gemini anahtarını yenileme, gereksiz ajanların handoff ile kapatılması, onaylı LaunchAgent'ların başlatılması.

Orkestratör DEN-109'u gördü ve `needs_refinement` olarak geri çevirdi. Gerekçe: kabul kriteri boş, Gherkin feature gerekli. Kart yapılacaklarda ve atanmamış.

5–7 Aralık modeline dönüş: her işin bir şefi olur, Engineering Lead yalnızca dağıtır ve takip eder, işi şefler yapar.

Ali'nin düzeltmesi: Hermes'e şeflerin GUI takibi verilir. Ali işi Hermes'e verir, Hermes şeflerin GUI ekranlarını okur ve ilerlemeyi bildirir. Bu görev `t_f8bcdf42` olarak açıldı, başladı ve Gemini anahtarı HTTP 400 ile reddedildiği için `blocked` oldu. Önceki GUI görevi `t_d194d72d` de aynı nedenle bloklu. Hermes henüz şef ekranı okuyup rapor vermedi.

İlerleme Kaneo kartlarından izlenir. Şu an DEN-109 üzerinde şef ilerlemesi yok. den-chief'in son kalp atışı 04:32 Dubai.

30 Kasım'dan beri şefler için yapılan işlerin listesi derleniyor. Bu belge o listenin tamamlandığını iddia etmez.

## Yapılacaklar, henüz şefler tarafından yapılmadı

1. DEN-109'a Gherkin kabul kriteri eklenmeden intake kartı şefe vermez.
2. 8770 için `chief-orch-intake:local` imajı ve `chief.orch.intake-mcp-tokens` anahtarı eksik.
3. den-chief kalp atışı TTL dışında. Yeniden başlatma veya handoff ile yeni şef yapılmadı.
4. Hermes Gemini anahtarı geçersiz. Yeni geçerli anahtar Ali'den gelmeden yenilenemez.
5. Gereksiz olduğu kanıtlanmayan ajan kapatılmadı.

## Diyagramlar

### Lead, Hermes, şefler ve Kaneo

![Lead, Hermes, şefler ve Kaneo](diagrams/prd-impl-flow.svg)

### Gherkin iyileştirme döngüsü

![Gherkin iyileştirme döngüsü](diagrams/prd-impl-gherkin.svg)

### Kalp atışı izleme

![Kalp atışı izleme](diagrams/prd-impl-heartbeat.svg)

### Sınıf diyagramı

![Uygulama durumu](diagrams/prd-impl-class.svg)

## Fonksiyonel olmayan gereksinimler

- Güvenlik: kimlik doğrulama ve RBAC zorunlu. Sırlar git'e yazılmaz, kasada tutulur, logda maskelenir.
- CVE taraması: osv-scanner, gitleaks, 0security, trivy ve SBOM. Kritik bulgu geçmez.
- Sürüm doğrulama: özellik bazında geri alma ve eski-yeni çıktı karşılaştırması.
- Silmeme: metodoloji, skills, rules, briefs, ADR ve konuşma geçmişi silinmez.
- Dağıtım: API tercih edilir. GUI yedektir.
- Konteyner: yalnızca konteyner servisleri ve Temporal koreografisi. macOS'a bağlanılmaz.

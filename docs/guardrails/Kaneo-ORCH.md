# Kaneo-ORCH

Tarih: 10 Aralık 2026, 12:27 Dubai.

## Kural

Orkestratör işinin Kaneo kartları yeni Kaneo **ORCH** projesinde açılır. DEN projesinde, yani Daily EV News'te, açılmaz.

Ali, 10 Aralık 2026 12:25 Dubai: "Bu projenin DEN ile ne alakası var?"
Ali, 10 Aralık 2026 12:26 Dubai: "Kaneo kartlarını Yeni kaneo ORCH projesinde aç. Böyle bir şey olamaz."
Ali, 10 Aralık 2026 12:27 Dubai: "bunu guard rail yaz varsa kartlar migrate et."

## Kapsam

Bu kural belge analizi, eksik tamamlama, implementasyon, test ve deploy kartlarının hepsini kapsar. Her kartta Gherkin kabul kriteri ve KPI bulunur.

Orkestratör işinin deposu `COPUR/chief-orchestrator` olur. Daily EV News bu işin ürünü değildir. Canlı intake'in yalnızca DEN `to-do` kartlarını okuması, orkestratör kartını DEN'e koyma gerekçesi değildir.

## Mevcut kartlar

DEN-110, DEN-111, DEN-112, DEN-113 ve DEN-114, 10 Aralık 2026 12:27 Dubai'de ORCH projesine taşındı. ORCH numaraları sırasıyla 1, 2, 3, 4 ve 5 oldu.

DEN-109, orkestratör implementasyon kartı, 12:29 Dubai'de ORCH-8 olarak taşındı. DEN'de bu orkestratör kartları kalmadı.

DEN-107 `[orchestrator probe] live DEN dispatch E2E` DEN'de bırakıldı. Bu kart Daily EV News canlı dağıtımını sınar ve DEN şefine atanmıştır.

Test kartı ORCH-6 ve deploy kartı ORCH-7 aynı projede açıldı. İkisi de `to-do` durumundadır.

ORCH projesi, COPUR Portfolio & EA Observability çalışma alanındadır. Proje kimliği `u1opi2ouhqw9sotunoks4yvy`.

## Uygulama

Yeni orkestratör kartı DEN'e yazılırsa kural ihlalidir. Kart ORCH projesine taşınır. DEN kartı kopyalanarak çoğaltılmaz.

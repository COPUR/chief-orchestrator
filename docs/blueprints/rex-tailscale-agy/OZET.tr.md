# Türkçe Özet: Orkestratör İçin Rex + Tailscale + `agy` Oturum Yığını Taslağı (`ORCH-79`)

> **PROJE TİPİ: PLATFORM / ALTYAPI TASARIMI (YALNIZCA DOKÜMAN VE ŞABLON — KURULUM YAPILMADI)**
> **Aşama 6 Kurulum ve Doğrulama Döngüsü Durumu:** `not_started` (Sahip onayı olmadan hiçbir kurulum, servis yeniden başlatma veya port açma işlemi yapılmaz).

---

## 1. Salt-Okunur Mevcut Durum Doğrulaması (`Rex`, `agy`, `Tailscale`)

Sunucu üzerinde hiçbir yapılandırma değiştirilmeden salt-okunur (`read-only`) kontroller tamamlanmıştır:
- **Rex**: CLI mevcut (`new`, `ls`, `run`, `split`, `do` Lua betik desteği, `send`, `capture`, `kill`).
- **agy**: `1.6.7` sürümü mevcut; `PreToolUse` / `Stop` kancaları (hooks), beceriler (skills) ve izole Git çalışma ağaçları destekleniyor.
- **Tailscale**: `1.106.6` WireGuard istemcisi mevcut; yalnızca sahip (`autogroup:owner`) erişimli ACL ve Tailscale SSH destekleniyor.

---

## 2. Mimari ve Sıfır Açık Firewall Portu Sertleştirmesi

- **Sıfır Açık Genel Port (`Zero Open Firewall Ports`)**: Sunucu güvenlik duvarında dış ağa (WAN) açık hiçbir TCP/UDP portu bulunmaz; tüm genel arayüz dinlemeleri yasaktır.
- **Yalnızca Loopback ve Tailnet Bağlama**: Temporal, Kaneo MCP ve PostgreSQL yalnızca `127.0.0.1` üzerinde çalışır; Rex yalnızca `127.0.0.1` ve özel `tailscale0` arayüzü üzerinden sahip telefonuna/bilgisayarına hizmet verir.
- **Gizli Bilgi İzolasyonu**: Anahtar ve parolalar hiçbir zaman Git deposuna veya `--env` argümanlarına yazılmaz; yalnızca kasa referansları (`CHIEF_GATEWAY_TOKEN_SECRET`) kullanılır.

---

## 3. Hazırlanan Şablonlar (`templates/`)

1. **`templates/init.lua`**: 7 aile şefi (`chief-plt`, `chief-den`, `chief-con`, `chief-opf`, `chief-msf`, `chief-lend`, `chief-cbdc`) için Rex oturum düzeni, son 8 sekme saklama sınırı, `working` / `blocked` / `done` durum çubuğu ve gizli ortam değişkeni temizliği.
2. **`templates/agy-hooks.json`**: Komut ve dosya yazma öncesi `gate-guard.py` (`PreToolUse`) ve tur bitişinde durum bildirimi (`Stop`) kancaları.
3. **`templates/chief-status-SKILL.md`**: Kaneo ve Temporal'a kanıtlı `working`, `blocked` ve `done` bildirimi yapan `agy` beceri şablonu (kendi PR'ını birleştirme ve doğrudan `Done` sütununa taşıma yasaktır).
4. **`templates/gate-guard.py`**: Güvenlik duvarı port açma komutlarını, tüm arayüzlere bağlanmayı, test atlamayı ve onaysız kurulum komutlarını engelleyen `fail-closed` koruyucu betik.

---

## 4. `Chatlon` Doğrulama Dilimi (Go Yerine Java 25 + Spring Boot + PostgreSQL + BIAN)

Onay sonrasında uçtan uca doğrulama, Go yerine bankacılık standartlarındaki **`Chatlon`** dilimi ile yapılacaktır:
- **Yığın**: **Java 25 LTS** (Java 26 yasak), Spring Boot, PostgreSQL 18, Flyway, Twelve-Factor yapılandırma.
- **BIAN Kuralları**: Tekil BIAN Servis Alanı (`ChatlonDialogue`) ve Kontrol Kaydı (`InteractiveDialogueSession`); açık durum geçişleri (`Initiated` -> `Booked` -> `Settled` ve telafi edici `Reversed`); tek alan içi `@Transactional(rollbackFor = ...)`, `READ_COMMITTED` + `@Version` iyimser kilitleme, `REQUIRES_NEW` denetim günlüğü, `readOnly = true` sorgular, `Transactional Outbox` + tekil `idempotency_key` ve Temporal Saga telafileri.
- **Kalite Kapıları**: Gherkin-öncelikli RED -> GREEN TDD, paket ve modül bazında **`>= %85` kapsama**, Gate A ve Gate B bağımsız denetçi onayı.

---

## 5. Sahip Kararları (`D1`–`D5`) — Kurulum Öncesi Zorunlu Onay Kapısı

- **D1**: Rex için Tailscale bağlama sınırı (Önerilen: doğrudan `127.0.0.1` + `tailscale0` ve `autogroup:owner` ACL).
- **D2**: Telefondan onay kanalı (Önerilen: maskelenmiş Telegram imzalı onay + Rex mobil terminal erişimi).
- **D3**: Rex sekme saklama politikası (Önerilen: aile başına son 8 tamamlanan sekmenin inceleme için tutulması).
- **D4**: `agy` kanca ve `gate-guard` uygulama modu (Önerilen: `fail-closed` zorunlu engelleme).
- **D5**: `Chatlon` Java 25 + PostgreSQL + BIAN doğrulama diliminin çalıştırılacağı hedef ortam (Önerilen: izole doğrulama çalışma ağacı).

> **Durum**: `D1`–`D5` sahip tarafından onaylanana kadar Aşama 6 (`install and validation loop`) **`not_started`** durumunda kilitlidir.

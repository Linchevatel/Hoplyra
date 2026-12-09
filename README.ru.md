<div align="center">

![Hoplyra banner](backend/assets/banner.png)

[English](README.md) | **Русский**

[![Release](https://img.shields.io/github/v/release/Linchevatel/Hoplyra?style=flat-square&color=d97706)](https://github.com/Linchevatel/Hoplyra/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-amber.svg?style=flat-square&color=f59e0b)](LICENSE)
[![Stack](https://img.shields.io/badge/FastAPI_%2B_React-Podman_%2F_Docker-0ea5e9?style=flat-square)](https://github.com/Linchevatel/Hoplyra)
[![Stars](https://img.shields.io/github/stars/Linchevatel/Hoplyra?style=flat-square&color=eab308)](https://github.com/Linchevatel/Hoplyra/stargazers)

**Self-hosted оркестратор мультихоп-VPN и прокси.** Ваши VPS, ваши правила — без облачных провайдеров и привязки к платформе.

[Быстрый старт](#-быстрый-старт) · [Почему Hoplyra](#-почему-hoplyra) · [Скриншоты](#-скриншоты) · [Протоколы](#-протоколы) · [Мультихоп-цепочки](#-мультихоп-цепочки) · [Hysteria Realms](#-hysteria-realms)

</div>

---

**Hoplyra** объединяет парк обычных Linux VPS (по SSH, без установки агентов) в единую изолированную инфраструктуру обхода DPI. Собирайте кросс-протокольные **мультихоп-цепочки** (`AmneziaWG 3.1 → Tor → Xray REALITY`), поднимайте QUIC-ретрансляторы **Hysteria Realms** и отдельные прокси (**MTProto Fake-TLS**, **SOCKS5**, **HTTPS**, **Shadowsocks**), проверяйте серверы через **Censor Check из РФ** до деплоя и выдавайте клиентские конфиги с QR-кодами и **Bypass RU** из одной веб-панели.

---

## ⚡ Быстрый старт

Установка на управляющий сервер (**Debian / Ubuntu**) **одной командой**:

```bash
curl -fsSL https://raw.githubusercontent.com/Linchevatel/Hoplyra/main/scripts/install.sh | sudo bash
```

<details>
<summary>Ручная установка и переменные окружения</summary>

Установите системные зависимости (`git`, `make`, `curl`, `openssl`, `python3` с `venv`, а также `podman` или `docker`):

```bash
git clone https://github.com/Linchevatel/Hoplyra.git /root/Hoplyra
cd /root/Hoplyra
make install
```

Переменные окружения для `scripts/install.sh`:
- `HOPLYRA_DIR` — каталог установки (по умолчанию `/root/Hoplyra` для root или `~/Hoplyra` для обычного пользователя; путь `/root/Hoplyra` совместим с автообновлением из UI через `scripts/self_update.sh`)
- `HOPLYRA_BRANCH` — ветка для клонирования (по умолчанию `main`)
- `HOPLYRA_SKIP_RUNTIME=1` — не ставить `podman` на управляющий хост, если контейнеры собираются и запускаются только на удалённых VPS

</details>

Откройте **`https://IP_ВАШЕГО_СЕРВЕРА:8787`** (локально — `https://127.0.0.1:8787`), войдите с логином **`admin` / `admin`**, затем сразу **смените пароль** и включите **2FA (TOTP)** в разделе **Настройки**.

---

## 💡 Почему Hoplyra?

Большинство self-hosted панелей управляют одним протоколом на одном сервере. Hoplyra оркестрирует **весь парк VPS** по SSH с полной контейнерной изоляцией:

| Возможность | Hoplyra | Обычные панели (`3x-ui` / `Marzban` / `WG-Easy`) |
|---|---|---|
| **Кросс-протокольные цепочки** | ✅ `AWG → Tor → Xray`, `ShadowQUIC → Tor`, `Hysteria 2 → Tor`, `OpenVPN → AWG` между разными VPS | ❌ Один хоп или ручная склейка маршрутов |
| **Современный anti-DPI стек** | ✅ **AmneziaWG 3.1 Stealth** (`I1–I5` CPS + `HPK`), **Xray VLESS + REALITY**, **Hysteria 2**, **ShadowQUIC (0-RTT + JLS)** | ⚠️ Обычно только Xray или только WireGuard |
| **Censor Check (проверка из РФ)** | ✅ Проверка по базам блокировок и живой пробив с российских узлов до деплоя | ❌ Нужно проверять вручную сторонними сервисами |
| **Split-tunneling (Bypass RU)** | ✅ Точная 32-битная инверсия российских подсетей в `AllowedIPs` для каждого конфига/пира | ⚠️ Часто отсутствует для WG/AWG или настраивается руками |
| **Контейнерная изоляция** | ✅ Отдельный контейнер, интерфейс, порт и подсеть на каждый деплой — без конфликтов на одном VPS | ⚠️ Общий демон на хосте и конфликты портов |
| **Realms и прокси-сайдкары** | ✅ Брокер/агенты **Hysteria Realms** + переключаемый `SOCKS5` на VPN/цепь + **MTProto Fake-TLS / HTTPS / Shadowsocks** | ❌ Требуются отдельные инструменты |
| **Без агентов на VPS** | ✅ Управление по обычному SSH (`Podman` / `Docker`), шифрованное хранение ключей и бэкапы | ⚠️ Установка панелей/агентов на каждую ноду |

---

## 📸 Скриншоты

<div align="center">

| Конструктор цепочек (`AmneziaWG 3.1 → Tor`) | Живая телеметрия нод (`Control Host + VPS`) |
| :---: | :---: |
| ![Конструктор цепочек](docs/screenshots/chains.png) | ![Телеметрия серверов](docs/screenshots/status-telemetry.png) |

| Клиентские конфиги и мульти-пиры | Модальное окно клиента VLESS + REALITY и QR |
| :---: | :---: |
| ![Клиентские конфиги](docs/screenshots/configs.png) | ![QR-код и клиенты VLESS](docs/screenshots/config-modal.png) |

| Серверы VPS и Censor Check (РФ) | Прокси-серверы (SOCKS5 / HTTPS / MTProto / SS) |
| :---: | :---: |
| ![Серверы и Censor Check](docs/screenshots/servers.png) | ![Прокси-серверы](docs/screenshots/proxy.png) |

</div>

<details>
<summary>Ещё скриншоты: Обзор (Overview)</summary>

![Обзор панели](docs/screenshots/overview.png)

</details>

---

## 🛡 Протоколы

| | ID | Протокол | Транспорт / Порт | Особенности |
|:-:|---|----------|------------------|-------------|
| <img src="frontend/src/assets/icons/amneziawg.png" width="64" alt="AmneziaWG"> | `awg` | **AmneziaWG 3.1** | `55424/udp` | В контейнере; режимы **Default** и **Stealth**, CPS-мимикрия (`I1–I5`), `HPK` |
| <img src="frontend/src/assets/icons/wireguard.png" width="64" alt="WireGuard"> | `wg` | **WireGuard** | `51820/udp` | Быстрый туннель в контейнере, мульти-пиры, экспорт с QR-кодом |
| <img src="frontend/src/assets/icons/openvpn.png" width="64" alt="OpenVPN"> | `openvpn` | **OpenVPN** | `1194/udp` или `tcp` | Встроенный PKI, UDP/TCP профили, выгрузка `.ovpn` для нескольких клиентов |
| <img src="frontend/src/assets/icons/xray.png" width="64" alt="Xray"> | `xray` | **Xray VLESS** | `443/tcp` | TLS / **REALITY**, фрагментация ClientHello, Chrome fingerprint, мульти-пиры `vless://` |
| <img src="frontend/src/assets/icons/hysteria2.png" width="64" alt="Hysteria 2"> | `hysteria2` | **Hysteria 2** | `443/udp` | QUIC congestion control, port hopping, cert pinning, мульти-пиры и QR |
| <img src="frontend/src/assets/icons/shadowquic.png" width="64" alt="ShadowQUIC"> | `shadowquic` | **ShadowQUIC** | `443/udp` | **0-RTT** QUIC-прокси с маскировкой **JLS** TLS SNI без возни с сертификатами |
| <img src="frontend/src/assets/icons/tor.png" width="64" alt="Tor"> | `tor` | **Tor (SOCKS)** | `9050/tcp` | Промежуточный хоп или выходной узел со сменой IP внутри цепочек |

### 🧅 AmneziaWG 3.1 — Default и Stealth

Hoplyra поддерживает **AmneziaWG 3.1** в изолированном контейнере (`hoplyra-awg:1`) с двумя режимами в один клик:

- **Default** — чистый AWG 3.1 без обфускации для сетей, где WireGuard не режется
- **Stealth** — автоматический профиль обфускации: мусорные пакеты (`Jc/Jmin/Jmax`), сдвиги размеров (`S1–S4`), магические заголовки (`H1–H4`) и цепочки CPS-мимикрии (`I1–I5`) с пресетами **QUIC / TLS / DNS / SIP / STUN**, а также `HeaderProtectionKey`, `ContentPaddingAddition`, `RandomTrailers` и `DisableCookies`

---

## 🔗 Мультихоп-цепочки

<div align="center">

![Пример цепочки AWG → Tor → Xray](backend/assets/chain.png)

</div>

| | Возможность | Как устроено |
|:-:|-------------|--------------|
| <img src="frontend/src/assets/icons/chain.png" width="64" alt="Мультихоп-цепочки"> | **Кросс-протокольная маршрутизация** | Объединяйте **AWG, WireGuard, OpenVPN, Xray, Hysteria 2, ShadowQUIC и Tor** на разных VPS в один маршрут |
| <img src="frontend/src/assets/icons/servers.png" width="64" alt="Изоляция конфигов"> | **Изоляция без конфликтов** | У каждого деплоя свой **контейнер, сетевой интерфейс, порт и подсеть** — на одном сервере могут работать десятки конфигов |
| <img src="frontend/src/assets/icons/global.png" width="64" alt="Bypass RU"> | **Split-tunneling Bypass RU** | Точная 32-битная инверсия российских подсетей в клиентском `AllowedIPs`: трафик в РФ идёт напрямую, всё остальное — через туннель |
| <img src="frontend/src/assets/icons/activity2.png" width="64" alt="Надёжный деплой"> | **Надёжный live-деплой** | Фоновые **SQLite-лизы с heartbeat**, восстановление после сбоев и **SSE-лог деплоя в реальном времени** с автоскрытием секретов |

**Готовые шаблоны:** `AWG → Tor → Xray`, `Xray → Tor → Xray`, `Hysteria 2 → Tor`, `ShadowQUIC → Tor`, `AWG → Tor`, `Xray → Tor`, `WG → Tor`, `OpenVPN → Tor`, `OpenVPN → AWG`, `Xray → OpenVPN`. Клиент получает **один входной конфиг** (с управлением пирами и статистикой трафика на вкладке **Конфиги**).

---

## 🌐 Hysteria Realms

<div align="center">

![Архитектура Hysteria Realms](backend/assets/realms.png)

</div>

Вкладка **Hysteria Realms** разворачивает быстрые QUIC-ретрансляторы по архитектуре «брокер + агенты» (`hoplyra-realm-server:1`):

| | Компонент | Назначение |
|:-:|-----------|------------|
| <img src="frontend/src/assets/icons/realms.png" width="64" alt="Realm Broker"> | **Realm Broker** | Центральный брокер, координирующий входные и выходные узлы ретрансляции на ваших VPS |
| <img src="frontend/src/assets/icons/hysteria2.png" width="64" alt="QUIC-транспорт"> | **Высокоскоростной QUIC** | Низкая задержка и устойчивость к потерям пакетов на мобильных и трансграничных каналах |
| <img src="frontend/src/assets/icons/chain.png" width="64" alt="Цепочки и туннели"> | **Прямые и цепочечные туннели** | Подключение локальных SOCKS5/VPN-входов или связывание серверов в цепочку с контролем состояния |

---

## 🧦 Прокси (привязанные к VPN и отдельные)

<div align="center">

![Схемы работы прокси](backend/assets/proxy.png)

</div>

Вкладка **Прокси** объединяет **SOCKS5-сайдкары поверх активных VPN/цепочек** и **отдельные контейнерные прокси**, разворачиваемые на любой VPS с Podman или Docker:

| | Тип | Движок | Особенности |
|:-:|-----|--------|-------------|
| <img src="frontend/src/assets/icons/socks2.png" width="64" alt="Attached SOCKS5"> | **Attached SOCKS5** | `hoplyra-socks:1` (`3proxy`) | Включается и выключается **без передеплоя** на любом активном VPN или цепочке (`вход → … → выход`) |
| <img src="frontend/src/assets/icons/socks.png" width="64" alt="Standalone SOCKS5"> | **Standalone SOCKS5** | `hoplyra-gost:1` (`gost`) | Автоподбор порта (`1080` по умолчанию), авторизация, QR и ссылка `socks5://` |
| <img src="backend/assets/protocols/badges/https.png" width="64" alt="Secure HTTPS Proxy"> | **Secure HTTPS** | `hoplyra-gost:1` (`gost`) | HTTP/HTTPS `CONNECT`-прокси поверх TLS (`8443` по умолчанию), генерация сертификатов, ссылка `https://` |
| <img src="backend/assets/protocols/badges/mtproto.png" width="64" alt="MTProto Fake-TLS"> | **MTProto Fake-TLS** | `hoplyra-mtg:2` (`mtg`) | Прокси для Telegram (`8443`) с `ee…` **Fake-TLS** маскировкой под SNI и ссылками `tg://proxy` / `t.me/proxy` |
| <img src="backend/assets/protocols/badges/shadowsocks.png" width="64" alt="Shadowsocks"> | **Shadowsocks** | `hoplyra-gost:1` (`gost`) | AEAD-шифры (`AEAD_CHACHA20_POLY1305`, `AEAD_AES_256_GCM`, `AEAD_AES_128_GCM`), `ss://` SIP002 URI и QR |

---

## 📊 Статус и Censor Check

<div align="center">

![Мониторинг статуса](backend/assets/status.png)

</div>

| | Инструмент | Возможности |
|:-:|------------|-------------|
| <img src="frontend/src/assets/icons/activity2.png" width="64" alt="Телеметрия нод"> | **Мониторинг в реальном времени** | Ежесекундный сбор метрик по SSH: **CPU, RAM, диск, Load Average, аптайм, сетевой трафик, задержка** и число контейнеров без блокировки очереди |
| <img src="backend/assets/protocols/badges/censor.png" width="64" alt="Censor Check"> | **Censor Check** | Проверка доступности и DPI/блокировок с российских точек наблюдения до развёртывания VPN на сервере |
| <img src="frontend/src/assets/icons/servers.png" width="64" alt="SSH-хранилище"> | **Гибкая SSH-авторизация** | Подключение VPS по **приватным SSH-ключам, системному ssh-agent или зашифрованным паролям** в SQLite |

---

## 🔐 Безопасность, бэкапы и обновления

<div align="center">

![Безопасность, бэкапы и обновления](backend/assets/security.png)

</div>

| | Функция | Детали |
|:-:|---------|--------|
| <img src="frontend/src/assets/icons/lock.png" width="64" alt="Безопасность панели"> | **Авторизация и Auto-HTTPS** | **HTTP-only** session cookies, защита от брутфорса (`Retry-After`), шифрование учётных данных VPS и автогенерация TLS (`backend/scripts/generate-ssl.sh`) |
| <img src="frontend/src/assets/icons/two-factor.png" width="64" alt="2FA TOTP"> | **Защищённая 2FA (TOTP)** | Встроенный RFC 6238 **TOTP-аутентификатор** с офлайн-генерацией QR-кода и одноразовыми кодами восстановления |
| <img src="frontend/src/assets/icons/backup.png" width="64" alt="Бэкапы"> | **Портативные бэкапы** | Экспорт и восстановление всего состояния Hoplyra (серверы, конфиги, цепочки, ключи, прокси) из раздела **Настройки** |
| <img src="backend/assets/protocols/badges/update.png" width="64" alt="Обновление в 1 клик"> | **Обновление в 1 клик** | Проверка релизов на GitHub и обновление прямо из веб-панели с **автоматическим откатом** при сбое |

---

## 📦 Контейнерные образы

Все образы автоматически собираются и кэшируются при `make install` (или собираются на управляемых VPS по мере необходимости):

| Образ | Назначение |
|-------|------------|
| `hoplyra-gateway:1` | Шлюз Xray + Tor + iptables для цепочек поверх AWG/WG/OpenVPN |
| `hoplyra-tor:1` | Промежуточный и выходной Tor-сайдкар |
| `hoplyra-xray:1` | Сервер и ретранслятор Xray VLESS + TLS / REALITY |
| `hoplyra-wg:2` | Контейнер WireGuard |
| `hoplyra-awg:1` | Контейнер AmneziaWG 3.1 |
| `hoplyra-openvpn:5` | Сервер OpenVPN + PKI |
| `hoplyra-hysteria2:1` | Сервер Hysteria 2 (QUIC) |
| `hoplyra-shadowquic:1` | Сервер ShadowQUIC 0-RTT QUIC + JLS |
| `hoplyra-realm-server:1` | Брокер и агент туннелей Hysteria Realms |
| `hoplyra-socks:1` | Сайдкар `3proxy` для SOCKS5 поверх активного VPN/цепочки |
| `hoplyra-gost:1` | Сервер `gost` для отдельных SOCKS5, Secure HTTPS и Shadowsocks |
| `hoplyra-mtg:2` | Сервер `mtg` v2 для прокси MTProto Fake-TLS |

---

## 💛 Поддержать проект

Если Hoplyra оказался полезен — поставьте ⭐ репозиторию на GitHub или поддержите разработку:

| | Сеть | Адрес |
|:-:|------|-------|
| <img src="backend/assets/crypto/btc.png" width="40" alt="BTC"> | **Bitcoin** | `bc1q0u4pwuqxg7kt5y4p84lc8zzcawhzr3auzw005z` |
| <img src="backend/assets/crypto/eth.png" width="40" alt="ETH"> | **Ethereum** | `0xD3002c0967a8D28FDF67c2Df8488006e965B9a6A` |
| <img src="backend/assets/crypto/usdt.png" width="40" alt="USDT"> | **TRON (TRC-20)** | `TYUkmupkzCGzkio77Db7PKEDu4JN8JD1eb` |
| <img src="backend/assets/crypto/trx.png" width="40" alt="TRX"> | **TRON** | `TX7yRGo5xT2Mj5NBVhu7bdv58jmStHFuGZ` |

---

## 📄 Лицензия

[MIT](LICENSE)

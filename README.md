<div align="center">

![Hoplyra banner](backend/assets/banner.png)

**English** | [Русский](README.ru.md)

[![Release](https://img.shields.io/github/v/release/Linchevatel/Hoplyra?style=flat-square&color=d97706)](https://github.com/Linchevatel/Hoplyra/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-amber.svg?style=flat-square&color=f59e0b)](LICENSE)
[![Stack](https://img.shields.io/badge/FastAPI_%2B_React-Podman_%2F_Docker-0ea5e9?style=flat-square)](https://github.com/Linchevatel/Hoplyra)
[![Stars](https://img.shields.io/github/stars/Linchevatel/Hoplyra?style=flat-square&color=eab308)](https://github.com/Linchevatel/Hoplyra/stargazers)

**Self-hosted multi-hop VPN & proxy orchestrator.** Your VPS nodes, your rules — no cloud provider, no vendor lock-in.

[Quick Start](#-quick-start) · [Why Hoplyra](#-why-hoplyra) · [Screenshots](#-screenshots) · [Protocols](#-protocols) · [Multi-Chains](#-multi-chains) · [Hysteria Realms](#-hysteria-realms)

</div>

---

**Hoplyra** turns any fleet of Linux VPS nodes (over plain SSH) into an isolated, anti-DPI VPN and proxy fabric. Build cross-protocol **multi-hop chains** (`AmneziaWG 3.1 → Tor → Xray REALITY`), deploy **Hysteria Realms** QUIC relays or standalone proxies (**MTProto Fake-TLS**, **SOCKS5**, **HTTPS**, **Shadowsocks**), run **Censor Check from Russia** before deploying, and manage multi-peer client configs with QR codes from a single **Ink Amber** web dashboard.

---

## ⚡ Quick Start

Deploy Hoplyra on your control host (**Debian / Ubuntu**) in **one command**:

```bash
curl -fsSL https://raw.githubusercontent.com/Linchevatel/Hoplyra/main/scripts/install.sh | sudo bash
```

<details>
<summary>Manual installation & environment variables</summary>

Install dependencies (`git`, `make`, `curl`, `openssl`, `python3` with `venv`, and `podman` or `docker`):

```bash
git clone https://github.com/Linchevatel/Hoplyra.git /root/Hoplyra
cd /root/Hoplyra
make install
```

Installer environment overrides:
- `HOPLYRA_DIR` — target directory (default `/root/Hoplyra` for root, `~/Hoplyra` for non-root; `/root/Hoplyra` matches one-click updates via `scripts/self_update.sh`)
- `HOPLYRA_BRANCH` — branch to clone (default `main`)
- `HOPLYRA_SKIP_RUNTIME=1` — skip installing `podman` locally if containers are built/run only on remote VPS nodes

</details>

Open **`https://YOUR_SERVER_IP:8787`** (or `https://127.0.0.1:8787` locally), sign in with **`admin` / `admin`**, then immediately **change your password** and enable **TOTP 2FA** in **Settings**.

---

## 💡 Why Hoplyra?

Most self-hosted panels focus on a single protocol on a single server. Hoplyra orchestrates your **entire VPS fleet** over SSH with containerized isolation:

| Capability | Hoplyra | Typical single-node panels (`3x-ui` / `Marzban` / `WG-Easy`) |
|---|---|---|
| **Cross-protocol multi-hop chains** | ✅ `AWG → Tor → Xray`, `ShadowQUIC → Tor`, `Hysteria 2 → Tor`, `OpenVPN → AWG` across multiple VPS | ❌ Single-hop or manual config stitching |
| **Modern anti-DPI stack** | ✅ **AmneziaWG 3.1 Stealth** (`I1–I5` CPS + `HPK`), **Xray VLESS + REALITY**, **Hysteria 2**, **ShadowQUIC (0-RTT + JLS)** | ⚠️ Usually Xray-only or WireGuard-only |
| **Censor Check (RU reachability)** | ✅ Built-in RKN blocklist & live probe from Russian vantage points before deploy | ❌ Manual external checks |
| **Bypass RU split tunneling** | ✅ Exact 32-bit inverted IPv4 `AllowedIPs` routing toggle per config/peer | ⚠️ Often manual or missing for WG/AWG |
| **Containerized isolation** | ✅ Dedicated container, interface, port & subnet per config — run multiple VPNs side-by-side on one VPS | ⚠️ Shared host daemon / port conflicts |
| **Realms & sidecar proxies** | ✅ **Hysteria Realms** relay brokers + toggleable attached `SOCKS5` + standalone **MTProto Fake-TLS / HTTPS / Shadowsocks** | ❌ Separate tools required |
| **Zero agent on VPS** | ✅ Agentless SSH orchestration (`Podman` / `Docker`), encrypted credentials & backups | ⚠️ Requires installing agents or panels on every node |

---

## 📸 Screenshots

<div align="center">

| Chain Builder (`AmneziaWG 3.1 → Tor`) | Live Node Telemetry (`Control Host + VPS`) |
| :---: | :---: |
| ![Chain builder](docs/screenshots/chains.png) | ![Live node telemetry](docs/screenshots/status-telemetry.png) |

| Client Configs & Multi-Peer List | VLESS + REALITY QR & Client Modal |
| :---: | :---: |
| ![Client configs](docs/screenshots/configs.png) | ![Client config modal](docs/screenshots/config-modal.png) |

| VPS Fleet & Censor Check (RU) | Standalone & Attached Proxies |
| :---: | :---: |
| ![VPS servers and censor check](docs/screenshots/servers.png) | ![Proxy servers](docs/screenshots/proxy.png) |

</div>

<details>
<summary>More screenshots: Dashboard Overview</summary>

![Dashboard overview](docs/screenshots/overview.png)

</details>

---

## 🛡 Protocols

| | ID | Protocol | Transport / Port | Highlights |
|:-:|---|----------|------------------|------------|
| <img src="frontend/src/assets/icons/amneziawg.png" width="64" alt="AmneziaWG"> | `awg` | **AmneziaWG 3.1** | `55424/udp` | Containerized; **Default** & **Stealth** modes, CPS mimicry (`I1–I5`), `HPK` |
| <img src="frontend/src/assets/icons/wireguard.png" width="64" alt="WireGuard"> | `wg` | **WireGuard** | `51820/udp` | Containerized fast kernel/userspace tunnel, multi-peer, QR configs |
| <img src="frontend/src/assets/icons/openvpn.png" width="64" alt="OpenVPN"> | `openvpn` | **OpenVPN** | `1194/udp` or `tcp` | Managed PKI, UDP/TCP profiles, multi-client `.ovpn` exports |
| <img src="frontend/src/assets/icons/xray.png" width="64" alt="Xray"> | `xray` | **Xray VLESS** | `443/tcp` | TLS / **REALITY**, ClientHello fragmentation, Chrome fingerprint, multi-peer URIs |
| <img src="frontend/src/assets/icons/hysteria2.png" width="64" alt="Hysteria 2"> | `hysteria2` | **Hysteria 2** | `443/udp` | QUIC congestion control, port hopping, cert pinning, multi-peer & QR |
| <img src="frontend/src/assets/icons/shadowquic.png" width="64" alt="ShadowQUIC"> | `shadowquic` | **ShadowQUIC** | `443/udp` | **0-RTT** QUIC proxy with **JLS** TLS SNI camouflage and zero cert overhead |
| <img src="frontend/src/assets/icons/tor.png" width="64" alt="Tor"> | `tor` | **Tor (SOCKS)** | `9050/tcp` | Relay hop or rotating-IP exit inside multi-hop chains |

### 🧅 AmneziaWG 3.1 — Default and Stealth

Hoplyra runs full **AmneziaWG 3.1** inside an isolated container (`hoplyra-awg:1`) with two one-click modes:

- **Default** — standard AWG 3.1 without obfuscation when WireGuard is unfiltered
- **Stealth** — automatic obfuscation profile: junk packets (`Jc/Jmin/Jmax`), packet-size shifts (`S1–S4`), magic headers (`H1–H4`), and CPS mimicry chains (`I1–I5`) with **QUIC / TLS / DNS / SIP / STUN** presets plus `HeaderProtectionKey`, `ContentPaddingAddition`, `RandomTrailers`, and `DisableCookies`

---

## 🔗 Multi-Chains

<div align="center">

![Example chain AWG → Tor → Xray](backend/assets/chain.png)

</div>

| | Capability | How it works |
|:-:|------------|--------------|
| <img src="frontend/src/assets/icons/chain.png" width="64" alt="Multi-hop chains"> | **Cross-protocol routing** | Combine **AWG, WireGuard, OpenVPN, Xray, Hysteria 2, ShadowQUIC, and Tor** across separate VPS nodes into a single route |
| <img src="frontend/src/assets/icons/servers.png" width="64" alt="Per-config isolation"> | **Side-by-side isolation** | Every deployment gets its own **container, interface, port, and subnet** — multiple configs coexist on the same server |
| <img src="frontend/src/assets/icons/global.png" width="64" alt="Bypass RU split tunneling"> | **Bypass RU split tunneling** | Client-side exact 32-bit inverted IPv4 `AllowedIPs` routing so Russian domestic subnets go direct while everything else uses the tunnel |
| <img src="frontend/src/assets/icons/activity2.png" width="64" alt="Live deploy leases and logs"> | **Resilient live deploy** | Background **multi-process SQLite leases** with heartbeats, crash recovery, and **real-time SSE deploy log drawer** with automatic secret redaction |

**Built-in templates:** `AWG → Tor → Xray`, `Xray → Tor → Xray`, `Hysteria 2 → Tor`, `ShadowQUIC → Tor`, `AWG → Tor`, `Xray → Tor`, `WG → Tor`, `OpenVPN → Tor`, `OpenVPN → AWG`, `Xray → OpenVPN` — clients receive **one entry config** (with multi-peer management and live per-config traffic stats on the **Configs** page).

---

## 🌐 Hysteria Realms

<div align="center">

![Hysteria Realms relay architecture](backend/assets/realms.png)

</div>

The **Hysteria Realms** tab orchestrates high-speed QUIC tunnel relays via a broker + agent architecture (`hoplyra-realm-server:1`):

| | Feature | Purpose |
|:-:|---------|---------|
| <img src="frontend/src/assets/icons/realms.png" width="64" alt="Realm Broker"> | **Realm Broker** | Central control broker coordinating authenticated entry/exit relay nodes on your VPS fleet |
| <img src="frontend/src/assets/icons/hysteria2.png" width="64" alt="QUIC Tunneling"> | **High-speed QUIC transport** | Low-latency UDP/QUIC forwarding resilient to packet loss on mobile and cross-border links |
| <img src="frontend/src/assets/icons/chain.png" width="64" alt="Peer & Chain Tunnels"> | **Direct peer & chain tunnels** | Attach local SOCKS5/VPN entrypoints or chain downstream servers with health tracking and automatic teardown |

---

## 🧦 Proxies (VPN-Attached & Standalone)

<div align="center">

![Proxy flows](backend/assets/proxy.png)

</div>

The **Proxy** tab covers both **VPN/chain-attached SOCKS5** sidecars and **standalone containerized proxies** deployable directly onto any VPS with Docker or Podman:

| | Type | Engine | Highlights |
|:-:|------|--------|------------|
| <img src="frontend/src/assets/icons/socks2.png" width="64" alt="Attached SOCKS5"> | **Attached SOCKS5** | `hoplyra-socks:1` (`3proxy`) | Toggle on/off **without redeploy** on any active VPN or multi-hop chain (`entry → … → exit`) |
| <img src="frontend/src/assets/icons/socks.png" width="64" alt="Standalone SOCKS5"> | **Standalone SOCKS5** | `hoplyra-gost:1` (`gost`) | Auto-allocated port (`1080` default), optional auth, QR & `socks5://` share URI |
| <img src="backend/assets/protocols/badges/https.png" width="64" alt="Secure HTTPS Proxy"> | **Secure HTTPS** | `hoplyra-gost:1` (`gost`) | HTTP/HTTPS `CONNECT` proxy over TLS (`8443` default), self-signed cert bundle, `https://` client URI |
| <img src="backend/assets/protocols/badges/mtproto.png" width="64" alt="MTProto Fake-TLS"> | **MTProto Fake-TLS** | `hoplyra-mtg:2` (`mtg`) | Telegram proxy (`8443` default) with `ee…` **Fake-TLS** SNI camouflage and `tg://proxy` / `t.me/proxy` QR & links |
| <img src="backend/assets/protocols/badges/shadowsocks.png" width="64" alt="Shadowsocks"> | **Shadowsocks** | `hoplyra-gost:1` (`gost`) | AEAD ciphers (`AEAD_CHACHA20_POLY1305`, `AEAD_AES_256_GCM`, `AEAD_AES_128_GCM`), `ss://` SIP002 URI & QR |

---

## 📊 Status & Censor Check

<div align="center">

![Status monitoring](backend/assets/status.png)

</div>

| | Tool | Capabilities |
|:-:|------|--------------|
| <img src="frontend/src/assets/icons/activity2.png" width="64" alt="Node telemetry"> | **Live Server Status** | Real-time SSH polling (~1s) for **CPU, RAM, disk, load average, uptime, network throughput, latency**, and running containers without head-of-line blocking |
| <img src="backend/assets/protocols/badges/censor.png" width="64" alt="Censor Check"> | **Censor Check** | Active reachability & DPI/blocking probe from Russian network vantage points before you deploy configs onto a node |
| <img src="frontend/src/assets/icons/servers.png" width="64" alt="SSH Vault"> | **Flexible SSH Auth** | Connect VPS nodes via **SSH private keys, system ssh-agent, or encrypted passwords** stored safely in SQLite |

---

## 🔐 Security, Backups & Updates

<div align="center">

![Security, backups and updates](backend/assets/security.png)

</div>

| | Feature | Details |
|:-:|---------|---------|
| <img src="frontend/src/assets/icons/lock.png" width="64" alt="Panel security"> | **Panel Auth & Auto-HTTPS** | Local admin auth with **HTTP-only** secure session cookies, brute-force rate limiting (`Retry-After`), encrypted VPS credentials, and automatic TLS certs (`backend/scripts/generate-ssl.sh`) |
| <img src="frontend/src/assets/icons/two-factor.png" width="64" alt="TOTP 2FA"> | **Hardened 2FA (TOTP)** | Built-in RFC 6238 **TOTP authenticator** with offline QR code generation and single-use backup recovery codes |
| <img src="frontend/src/assets/icons/backup.png" width="64" alt="Encrypted Backups"> | **Encrypted Backups** | Export and restore full Hoplyra state (servers, configs, chains, keys, proxies) from **Settings** |
| <img src="backend/assets/protocols/badges/update.png" width="64" alt="1-Click Update"> | **1-Click System Update** | Check GitHub releases and upgrade Hoplyra in place from the **Settings** tab with **hardened automatic rollback** on failure |

---

## 📦 Container Images

Hoplyra builds and caches all runtime images automatically during `make install` (or on demand on managed VPS nodes):

| Image | Purpose |
|-------|---------|
| `hoplyra-gateway:1` | Xray + Tor + iptables gateway for AWG/WG/OpenVPN chains |
| `hoplyra-tor:1` | Tor relay & rotating-exit sidecar |
| `hoplyra-xray:1` | Xray VLESS + TLS / REALITY relay & exit |
| `hoplyra-wg:2` | WireGuard containerized server |
| `hoplyra-awg:1` | AmneziaWG 3.1 containerized server |
| `hoplyra-openvpn:5` | OpenVPN + PKI server |
| `hoplyra-hysteria2:1` | Hysteria 2 QUIC server |
| `hoplyra-shadowquic:1` | ShadowQUIC 0-RTT QUIC + JLS server |
| `hoplyra-realm-server:1` | Hysteria Realms broker & tunnel agent |
| `hoplyra-socks:1` | `3proxy` sidecar for VPN/chain-attached SOCKS5 |
| `hoplyra-gost:1` | `gost` server for standalone SOCKS5, Secure HTTPS, and Shadowsocks |
| `hoplyra-mtg:2` | `mtg` v2 server for MTProto Fake-TLS proxies |

---

## 💛 Support the Project

If Hoplyra is useful to you, consider giving it a ⭐ on GitHub or supporting development:

| | Network | Address |
|:-:|---------|---------|
| <img src="backend/assets/crypto/btc.png" width="40" alt="BTC"> | **Bitcoin** | `bc1q0u4pwuqxg7kt5y4p84lc8zzcawhzr3auzw005z` |
| <img src="backend/assets/crypto/eth.png" width="40" alt="ETH"> | **Ethereum** | `0xD3002c0967a8D28FDF67c2Df8488006e965B9a6A` |
| <img src="backend/assets/crypto/usdt.png" width="40" alt="USDT"> | **TRON (TRC-20)** | `TYUkmupkzCGzkio77Db7PKEDu4JN8JD1eb` |
| <img src="backend/assets/crypto/trx.png" width="40" alt="TRX"> | **TRON** | `TX7yRGo5xT2Mj5NBVhu7bdv58jmStHFuGZ` |

---

## 📄 License

[MIT](LICENSE)

# 📊 madbench

**Reproducible end-to-end benchmarking, full-stack telemetry, and capacity/cost modeling for [Madmail](https://github.com/themadorg/madmail) vs [Chatmail Relay](https://github.com/chatmail/relay).**

`madbench` provisions isolated Linode targets on a private Cloud VLAN, deploys both mail stacks cleanly, drives real OpenPGP/MIME SMTP/IMAP IDLE traffic via Go `relay-ping`, collects 1 Hz host & service telemetry plus Section 11 hygiene audits, models VPS user capacity and unit economics, packages an offline 5-tab interactive WebXDC report, and automatically tears down every cloud server and DNS record when done.

[Live Benchmark Report](https://omidz4t.github.io/madbench/) · [100-Member Large Group](https://omidz4t.github.io/madbench/large-group.html) · [20 MB File Transfers](https://omidz4t.github.io/madbench/large-file.html) · [Benchmarking Plan](docs/benchmarking-plan.md) · [CLI Reference](cmd.txt) · [Report an issue](https://github.com/omidz4t/madbench/issues)

---

## Latest Benchmark Results (`g6-dedicated-2`)

Measured sequentially on identical Linode Dedicated 4 GB instances (`2 Dedicated vCPU`, `4 GB RAM`, `$36/mo`) over a private Cloud VLAN with fair multi-client sender rotation (`≤ 8 msgs/sender`, `0` rate limits on both servers).

👉 **[Explore the full interactive 5-tab report on GitHub Pages](https://omidz4t.github.io/madbench/)** (includes live VPS plan selector, natural-chat workload sliders, SVG latency whisker plots, concurrency scaling curves, and 1 Hz resource timelines).

### Capacity & Unit Economics Summary

| Question / Metric | Madmail (Optimized) | Chatmail Relay (`cmdeploy`) | Advantage |
| --- | ---: | ---: | ---: |
| **Q1 · Peak Fair E2E Throughput** (`0 RL`) | **824.9 msg/s** (p95 `59.8 ms`) | 84.7 msg/s (p95 `1,442.4 ms`) | **9.7× faster** |
| **Q1 · SLO Max (`p95 ≤ 500 ms`, `0 RL`)** | **824.9 msg/s** (`75w`: `809.4/s`) | 85.0 msg/s (`75w`: `37.2/s`) | **9.7× SLO / 21.8× @ 75w** |
| **Q1 · 1k Fan-In (`125 → 1 INBOX`)** | **1,238/s** send · **4,149/s** fetch · `0` left | 51/s send (`384/1k`) · 3,551/s fetch | **24.4× send** |
| **Q2 · Max Concurrent Natural Users** (`19.2 deliv/hr/user`) | **24,065 users** (RAM-bound) | 2,106 users (RAM/CPU-bound) | **11.4× more users / VPS** |
| **Q3 · Cost / 1,000 Concurrent Users / Month** | **$1.50** | $17.09 | **11.4× cheaper** |
| **Q3 · Cost / 1,000,000 Delivered Messages** | **$0.1082** | $1.2365 | **11.4× cheaper** |
| **Q3 · 10,000 Concurrent Users Fleet** | **1 VPS ($36/mo · $432/yr)** | 5 VPS ($180/mo · $2,160/yr) | **Saves $1,728/yr** |
| **Full-Stack Footprint (Peak)** | **1 proc · 89.6 MB RSS · 659 FDs · 53 CPU-s** | 560 procs · 1,329 MB sys mem · 10,017 FDs · 315 CPU-s | **5.9× less CPU (7× more msgs)** |

### Head-to-Head 15-Scenario Highlights

| Scenario | Madmail (Optimized) | Chatmail Relay (`cmdeploy`) | Speedup |
| --- | --- | --- | ---: |
| `provision-bench` (60 accs) | **2.75 ms** p50 (`214.3/s`) | 77.11 ms p50 (`12.7/s`) | **28.0×** |
| `ping` (Protocol E2E) | **3.74 / 4.74 ms** (p50/p95) | 69.70 / 73.94 ms | **18.6×** |
| `idle-scale` (500 TLS IDLE) | **47.6 / 107.2 ms** handshake | 658.0 / 5,719.8 ms | **13.8× p50 / 53× p95** |
| `realistic-chat` (20u mixed 1:1 + media + groups) | **9.1 / 10.8 ms** (skew `0.35 ms`) | 108.8 / 144.2 ms (skew `10.7 ms`) | **11.9× p50 / 30× skew** |
| `group-reply-cascade` (6 simultaneous senders, 20u) | **68.9 ms** p50 (`114/114`, skew `18.8 ms`) | 441.3 ms p50 (skew `364.0 ms`) | **6.4× p50 / 19× skew** |
| `group-media-storm` (256 KB media + 1:1 bg) | **127.9 ms** p50 (skew `20.9 ms`) | 354.4 ms p50 (skew `569.1 ms`) | **2.8× p50 / 27× skew** |
| `ramp-load` (5 → 25 rps open-loop, 30u) | **26.2 rps** (`6.8 ms` p50, `0 err`) | 25.3 rps (`108.0 ms` p50, `0 err`) | **15.9× p50** |
| `soak` (30s steady stream) | **4.0 / 6.3 ms** (`60/60`) | 54.6 / 70.8 ms (`60/60`) | **13.6× p50** |
| `large-group-chat` (100u active group + 8-sender burst, `2,376` deliv) | **48.4 / 173.9 ms** (skew `26.9 / 96.4 ms`, `48.4 MB` diskW, `58 MB` RSS, `17.4%` peak CPU) | 6,921 / 15,246 ms (skew `9,763 / 13,839 ms`, `261.7 MB` diskW, `1,725 MB` RSS, `100%` CPU) | **143× p50 / 88× p95 / 363× skew** |
| `large-file-transfer` (6× 1:1 20 MB + 25u 20 MB group drop + bg text, `971 MB` TLS) | **191.8 MB/s** (`5.06 s`, 1:1 `677 ms`, grp25 `978 ms`, bgTxt `19 ms`, **`46 MB` peak RAM**, `3.1 CPU-s`, `190 MB` diskW) | 12.7 MB/s (`76.7 s`, 1:1 `25.1 s`, grp25 `48.0 s`, bgTxt `3.4 s`, `1,117 MB` RAM, `112 CPU-s`, `944 MB` diskW) | **15.2× MB/s / 49× grp25 / 24× RAM** |

👉 **[100-member `large-group-chat` interactive report](https://omidz4t.github.io/madbench/large-group.html)** · **[20 MB `large-file-transfer` interactive report](https://omidz4t.github.io/madbench/large-file.html)** (per-stage SMTP, steady vs burst & 20 MB group drops, and 1 Hz CPU/RAM/disk telemetry).

---

## Features

- **Zero-dependency Python 3.11+ CLI:** Pure stdlib orchestration (`urllib`, `subprocess`, `sqlite3`, `zipfile`) — no virtualenv bloat.
- **Real OpenPGP/MIME Go Engine (`tools/relay-ping`):** Drives authentic TLS SMTP submission and IMAP `IDLE` + `FETCH` + `STORE \Deleted` + `EXPUNGE` with per-recipient Curve25519 keys, multi-account fair rotation, and Cloud VLAN AnyIP (`10.100.128.0/17`) source-IP pooling.
- **Strictly Sequential Fair Harness:** Runs all stages on Target A, cools down, then runs on Target B — with identical hardware, VLAN, and optional `tc netem` WAN emulation (`--profile wan`).
- **Full-Stack Telemetry & Hygiene Audit:** Walks all service cgroups and `/proc` processes at 1 Hz (Postfix + Dovecot + filtermail + doveauth + nginx + opendkim + turnserver + iroh-relay vs single-binary Madmail), tracking CPU, physical memory, swap, FDs, disk writes, orphan CAS blobs, and journal errors.
- **Physical-RAM-Calibrated Capacity & Cost Engine:** Computes Q1–Q3 ceilings (RAM, 70% CPU, FDs, Throughput SLO) and renders a standalone 5-tab HTML + offline WebXDC (`.xdc`) interactive report with optional [Sigma](https://github.com/omidz4t/sigma) delivery to Delta Chat.
- **Hardened Auto-Teardown:** Tracks every Linode VM immediately upon creation (even before boot finishes), traps `SIGTERM`/`SIGINT`, retries transient delete errors, sweeps untracked Cloudflare DNS records by domain, and provides `madbench teardown --sweep` for guaranteed zero-leak cloud cleanup.

---

## Quick Start

### Requirements

- **Python 3.11+** (stdlib only)
- **Go 1.22+** (to build `tools/relay-ping`)
- **OpenSSH (`ssh`, `scp`, `ssh-keygen`)**
- Linode API token and Cloudflare DNS zone credentials (for live cloud benchmarks)

### 1. Initialize workspace and build `relay-ping`

```sh
git clone https://github.com/omidz4t/madbench.git
cd madbench
python3 madbench.py init --skip-sigma
```

This creates `data/{bin,logs,keys}`, generates an Ed25519 keypair in `data/keys/`, copies `.env.example` to `.env` (`0600`), and compiles `data/bin/relay-ping`.

### 2. Configure credentials

Edit `.env` (never committed) with your `LINODE_API_TOKEN`, `CLOUDFLARE_API_TOKEN` (or `CLOUDFLARE_EMAIL` + `CLOUDFLARE_API_KEY`), `CLOUDFLARE_ZONE_ID`, `CLOUDFLARE_DOMAIN`, and `MADBENCH_ACME_EMAIL`.

### 3. Run a turnkey benchmark (auto-provisions and auto-tears down)

```sh
# Quick single-scenario check
python3 madbench.py scenario start ping --prefix smoke1

# Run the 100-member active large-group or multi-user 20 MB file transfer benchmark
python3 madbench.py scenario start large-group-chat --prefix lg1
python3 madbench.py scenario start large-file-transfer --prefix lf1

# Full 4-stage 17-scenario head-to-head suite
python3 madbench.py scenario start suite --prefix run1

# Test a custom locally compiled Madmail binary against default Chatmail Relay
python3 madbench.py scenario start suite --prefix opt1 --madmail-binary /path/to/madmail

# Sweep any orphaned madbench-tagged Linode VMs & DNS records
python3 madbench.py teardown --sweep
```

### 4. Run unit tests (no cloud credentials required)

```sh
python3 -W error -m unittest discover -s tests -v
cd tools/relay-ping && go vet ./... && go test -race ./...
```

---

## Repository Layout

```text
madbench/
├── madbench.py                 # Main CLI entry point
├── src/
│   ├── providers/              # Pure-Python Linode v4 & Cloudflare v4 clients
│   ├── deployer/               # Madmail, Chatmail (cmdeploy), Cloud VLAN, hygiene audit
│   ├── handlers/               # CLI commands (infra, deploy, scenario, telemetry, report)
│   ├── scenarios/              # 19 registered scenarios across Stages 0–3
│   └── utils/                  # Capacity/cost model, 5-tab WebXDC generator, Sigma, SSH
├── tools/relay-ping/           # Go OpenPGP/MIME SMTP/IMAP IDLE benchmark engine
├── docs/benchmarking-plan.md   # Methodology, SLO gates, and capacity equations
├── site/                       # Published GitHub Pages interactive benchmark report
└── tests/                      # Offline Python unit test suite
```

## License

[MIT](LICENSE)

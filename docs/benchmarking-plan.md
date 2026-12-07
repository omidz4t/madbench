# High-Throughput Chatmail vs Madmail Benchmarking Plan

> **Scope:** Fair, strictly sequential comparison of **Chatmail Relay** (Postfix + filtermail + Dovecot) vs **Madmail** (single-binary server) on **Linode Dedicated CPU** plans over **Linode Cloud VLAN** (0% tunnel tax).

---

## Table of Contents

1. [Goals & Non-Negotiable Fairness Rules](#1-goals--non-negotiable-fairness-rules)
2. [Testbed Topology, Dedicated Hardware & Network Profiles](#2-testbed-topology-dedicated-hardware--network-profiles)
3. [Multi-IP & Rate-Limit Fairness via Cloud VLAN](#3-multi-ip--rate-limit-fairness-via-cloud-vlan)
4. [Hybrid Load Architecture & Open-Loop Scheduling](#4-hybrid-load-architecture--open-loop-scheduling)
5. [Group Chat Deep-Dive Scenarios (`[G1]`–`[G4]`)](#5-group-chat-deep-dive-scenarios-g1g4)
6. [Strictly Sequential 4-Stage Execution Protocol](#6-strictly-sequential-4-stage-execution-protocol)
7. [Server & Client Observability (`/proc` + cgroup v2 + PSI)](#7-server--client-observability-proc--cgroup-v2--psi)
8. [Comparable Metrics & Pass/Fail SLO Scorecard](#8-comparable-metrics--passfail-slo-scorecard)
9. [Post-Run Hygiene, Integrity & Leak Audit Checklist](#9-post-run-hygiene-integrity--leak-audit-checklist)
10. [Running with `madbench`](#10-running-with-madbench)

---

## 1. Goals & Non-Negotiable Fairness Rules

A realistic high-throughput chat relay benchmark must answer four questions:

1. **Capacity:** How many concurrent online users and messages/sec can a server sustain within strict latency and error SLOs?
2. **Tail Health:** Under live group storms, media uploads, and reconnect waves, what happens to `p99` / `p99.9` delivery latency?
3. **Efficiency:** What is the resource cost (CPU-sec, RAM, disk write amplification, open FDs, loadavg) per 1,000 users and per 1,000 delivered messages?
4. **Hygiene:** After sustained load, are `0` messages lost, `0` orphaned in INBOX, `0` orphan blobs leaked, and `0` memory/FD leaks?

### Fairness Rules

| Rule | Requirement |
| --- | --- |
| **Rule 1 — Strictly Sequential** | Never benchmark Target A and Target B in parallel. Run all stages on Target A, cool down, verify idle, then run the exact same stages on Target B. |
| **Rule 2 — Dedicated Identical Hardware** | Both targets run on identical Linode Dedicated CPU plans (`g6-dedicated-2` or `g6-dedicated-4`) in the same region (`eu-central`), eliminating noisy-neighbor `cpu_steal%` variance. |
| **Rule 3 — Unbottlenecked Sender** | Sender VM (`g6-dedicated-8`) must stay `< 65%` CPU and `< 65%` RAM so client bottlenecks never masquerade as server limits. |
| **Rule 4 — Transparent Durability** | Record `mail_fsync` mode (`always` / `optimized` / `never`) alongside every throughput and disk-write metric. |
| **Rule 5 — Real Protocol Wire** | All SMTP (`:465`/`:587`) and IMAP (`:993`) sessions use real TLS 1.2+, real Curve25519 OpenPGP/MIME (RFC 3156) payloads, and real `IDLE` → `FETCH BODY.PEEK[]` → `STORE \Deleted` → `EXPUNGE`/`CLOSE`. |

---

## 2. Testbed Topology, Dedicated Hardware & Network Profiles

```mermaid
flowchart LR
    S["Sender VM (g6-dedicated-8)<br/>eth1: 10.100.255.254/16<br/>AnyIP: 10.100.128.0/17<br/>(Go chat-swarm + Canaries)"]
    VLAN["Linode Cloud VLAN (eth1)<br/>1500 MTU • 0% tunnel overhead<br/>Optional tc netem WAN profile"]
    A["Target A: Madmail<br/>(g6-dedicated-2, Debian 13)<br/>eth1: 10.100.0.1/16"]
    B["Target B: Chatmail Relay<br/>(g6-dedicated-2, Debian 12)<br/>eth1: 10.100.0.2/16"]

    S --- VLAN
    VLAN ---|"Run 1 (Sequential)"| A
    VLAN ---|"Run 2 (After Cooldown)"| B
```

### Network Profiles (`tc netem` on Sender `eth1`)

| Profile | RTT / Jitter | Packet Loss | Purpose |
| --- | --- | --- | --- |
| **Profile L (`lan`)** | ~0.4 ms Cloud VLAN, 0 ms jitter | `0%` | Raw server CPU, lock contention, and storage ceiling |
| **Profile W (`wan`)** | 60 ms RTT ± 15 ms normal jitter | `0.1%` | Mobile WAN realism, TLS handshake & socket buffer pressure |

---

## 3. Multi-IP & Rate-Limit Fairness via Cloud VLAN

Running thousands of simulated users from a single public IP causes two artificial bottlenecks:
1. Ephemeral TCP port exhaustion (`~28,000` ports per IP).
2. Per-IP rate limits (`postfix`/`nginx`/relay IP throttles) triggering on the sender VM instead of per-user limits.

**Solution:** Linode Cloud VLAN (`eth1`, 1500 MTU, zero encryption/tunnel overhead):
- Targets bind static VLAN IPs in `10.100.0.0/24` (`10.100.0.1` for Madmail, `10.100.0.2` for Chatmail).
- Sender configures `net.ipv4.ip_nonlocal_bind=1` and `ip route replace local 10.100.128.0/17 dev lo`, providing **32,766 unique source IPs** (`10.100.128.1`–`10.100.255.253`) completely disjoint from the target subnet.
- `/etc/hosts` on the sender maps target FQDNs to their VLAN IPs so real TLS SNI certificates verify cleanly over `eth1`.

---

## 4. Hybrid Load Architecture & Open-Loop Scheduling

### Avoiding Coordinated Omission
- **Closed-loop (flawed):** Wait for message `i` to arrive before sending `i+1`. If the server stalls for 5 seconds, the client pauses and records only 1 slow sample.
- **Open-loop Poisson (implemented in Go `chat-swarm`):** A Poisson arrival timer fires at target rate $\lambda$ (`Exp(λ)` inter-arrival intervals) regardless of in-flight delays. True E2E latency is measured from `t_scheduled` (not `t_sent`):

```text
t_scheduled ──► [Client Queue] ──► [SMTP 250 OK] ──► [* N EXISTS (IDLE)] ──► [IMAP FETCH] ──► [DELETE]
```

For group fan-out ($K$ recipients), `chat-swarm` also measures:
- **Group First-Delivery Latency:** $\min_i(t_{\text{fetched},i}) - t_{\text{scheduled}}$
- **Group Last-Delivery Latency:** $\max_i(t_{\text{fetched},i}) - t_{\text{scheduled}}$
- **Group Fan-Out Skew:** $\max_i(t_{\text{fetched},i}) - \min_i(t_{\text{fetched},i})$

---

## 5. Group Chat Deep-Dive Scenarios (`[G1]`–`[G6]`)

A single inbound group message triggers $K\times$ amplification across storage, IMAP IDLE wakeups, simultaneous TLS `BODY[]` reads, and $K$ deletions.

| ID | Scenario | Workload | Key Metrics |
| --- | --- | --- | --- |
| **`[G1]`** | `group-media-storm` | 1 member uploads a large encrypted media attachment (up to 2 MB) to a $K$-member group while 1:1 text traffic runs concurrently | Disk write ratio (dedup), outbound MB/s, 1st-vs-last member time, background 1:1 `p95`/`p99` |
| **`[G2]`** | `group-reply-cascade` | Multiple members send simultaneous replies/reactions into the same $K$-member group within a short window | Cascade drain time, fan-out skew, missed IDLE pushes, peak CPU & Load1 |
| **`[G3]`** | `group-federated` | Mixed local + remote group members (with optional simulated remote MX 4xx failures) | Local member E2E isolation vs remote delivery lag |
| **`[G4]`** | `group-rcpt-limit` | Progressive `RCPT TO` group sizes (`15`, `50`, `100`, `200`) + optional over-quota recipient probe | Max accepted `RCPT TO` per tx, rate-limit behavior, partial-failure safety |
| **`[G5]`** | `large-group-chat` | Realistic 100-member active group: 100 persistent TLS IDLE clients, pre-encrypted 99-recipient OpenPGP/MIME messages, 16 steady messages (12 text + 4 media @ `1.5 msg/s`) + 8 simultaneous burst speakers = **2,376 deliveries** (24 distinct speakers, `0` rate limits) | Per-stage SMTP (`dial_auth`, `rcpt`, `data`, `submit`), `group_first`/`last`/`skew`, class breakdown (`steady_text`, `steady_media`, `burst_text`, `burst_media`), CPU/RAM/disk writes |
| **`[G6]`** | `large-file-transfer` | Multi-user 20 MB high-entropy OpenPGP/MIME (`~27.3 MB` wire) transfers: **6 simultaneous 1:1 20 MB pairs** (`~164 MB` up/down) + **1× 20 MB 25-member group drop** (`24` concurrent downloads = `~655 MB` fan-out) + continuous **1:1 `bg_text` canary** | Aggregate MB/s throughput, 1:1 & group `p50`/`p95`, 25-member group skew, `bg_text` latency isolation, peak RAM (`VmHWM`), CPU-s, and disk write amplification |

---

## 6. Strictly Sequential 4-Stage Execution Protocol (17 Unified Scenarios)

Run **Stages 0–3** completely on **Target A (Madmail)**, cool down, verify idle, then run the exact same **Stages 0–3** on **Target B (Chatmail Relay)**. Every multi-client stress, scaling, ramp, and 1k fan-in scenario caps per-sender volume at `≤ 8` messages/account so `cmdeploy` is measured at its **true server ceiling** rather than its default per-account anti-spam burst limiter:

| Stage | Scenario | Workload & Purpose |
| --- | --- | --- |
| **Stage 0 — Preflight & Provision** | `provision-bench` (`01`) | Provision 60 accounts sequentially; measure signup `p50`/`p95` latency & `acct/s`. |
| | `ping` (`02`) | Verify Cloud VLAN TLS SNI handshake and baseline 1:1 E2E (`SMTP → IDLE → FETCH`) latency. |
| **Stage 1 — Concurrency & Max Throughput** | `idle-scale` (`03`) | Ramp persistent TLS `:993` IMAP `IDLE` connections (`100 → 250 → 500`) across disjoint AnyIP source IPs, capturing empirical `MB/IDLE-user` & `FDs/user`. |
| | `stress-10w` (`04a`) | 10 concurrent E2E worker pairs (200 msgs across 25 pre-connected pairs, `≤ 8`/sender) measuring fair E2E `msg/s`. |
| | `stress-30w` (`04b`) | 30 concurrent E2E worker pairs (480 msgs across 60 pre-connected pairs, `≤ 8`/sender) measuring sustained high-concurrency E2E `msg/s`. |
| | `max-throughput` (`04e`) | **Q1 Answer:** Stepped multi-client E2E scaling waves (`10w → 25w → 50w → 75w`, `1,280` E2E msgs, `≤ 8`/sender) measuring true peak & SLO-compliant (`p95 ≤ 500ms`) `msg/s`. |
| | `single-sender-burst` (`04d`) | 4 concurrent SMTP connections from 1 account for 15s to expose single-sender burst ceiling vs per-user rate limits. |
| **Stage 2 — Realistic Chat, 1k Fan-In & Ramp** | `realistic-chat` (`05`) | Open-loop Poisson weighted mix (`1to1_text`, `1to1_media`, `group_chat`) tracking delivery ratio & group skew. |
| | `fan-in` (`06a` + `06b`) | **1k Fan-In & Leak Audit:** 125 senders × 8 msgs = **1,000 msgs → 1 pre-initialized INBOX**, full LMTP drain timer, bulk raw IMAP `BODY.PEEK[]` + `\Deleted` + `CLOSE` + verify **`0` leaked**. |
| | `ramp-load` (`07`) | Multi-client open-loop Poisson RPS ramp (`5 → 15 → 25 rps` across 30 users) finding the saturation knee fairly for both servers. |
| **Stage 3 — Group Storms & Soak** | `group-media-storm` (`[G1]`) | 1× 256 KB encrypted media upload to 20-member group + concurrent `bg_1to1_text` latency isolation check. |
| | `group-reply-cascade` (`[G2]`) | 6 simultaneous senders bursting replies into a 20-member group (114 deliveries, fan-out skew, `0` `451` errors). |
| | `group-federated` (`[G3]`) | Mixed local + federated group fan-out delivery check (with lazy-auth pre-initialization). |
| | `group-rcpt-limit` (`[G4]`) | Progressive SMTP `RCPT TO` group sizes (`15`, `50`, `100`) & max accepted recipients per transaction. |
| | `large-group-chat` (`[G5]`) | Realistic 100-member active group conversation + 8-sender burst (`2,376` real 99-recipient OpenPGP/MIME deliveries, per-stage SMTP + fan-out skew + full resource telemetry). |
| | `large-file-transfer` (`[G6]`) | Multi-user 20 MB encrypted file transfers (6× simultaneous 1:1 + 25-member group drop + concurrent background 1:1 text latency isolation, measuring MB/s, peak RAM, and disk write amplification). |
| | `soak` (`08`) | Steady-state sustained load verifying latency stability and zero memory/FD/blob drift. |

### Capacity & Unit-Economics Model (Answering Q1, Q2, Q3)

Every run computes an empirically grounded **4-Constraint Capacity & Cost Model** (`src/utils/capacity.py`) for the selected VPS (default: `g6-dedicated-2`, 2 Dedicated vCPU / 4 GB RAM, `\$36/mo`):
- **Q1 — Peak & SLO Fair Throughput (`msg/s`):** Taken directly from multi-client `max-throughput` (`≤ 8` msgs/sender) and `stress-10w`/`30w`.
- **Q2 — Max Concurrent Natural Conversation Users:** Models active users sending 12 msgs/hr with `1.6×` group fan-out (`19.2` deliveries/hr/user) holding 1 persistent TLS IMAP IDLE connection each, bounded by `min(C_ram, C_throughput_SLO, C_cpu_70pct, C_fd)` using measured stack RSS/user, CPU-ms/delivery, and FDs/user.
- **Q3 — Infrastructure Costs:** Derives `$/1,000 users/month`, `$/1,000,000 delivered messages`, and VPS scaling costs for `1k`, `10k`, and `50k` users (plus interactive live sliders inside the WebXDC report!).

---

## 7. Server & Client Observability (`/proc` + cgroup v2 + PSI)

`madbench telemetry` runs a lightweight 1 Hz pure-Python collector on each target recording JSONL samples of:
- `/proc/stat` → `cpu_busy_pct`, `cpu_steal_pct`
- `/proc/meminfo` → `mem_total_kb`, `mem_avail_kb`
- `/sys/fs/cgroup/.../memory.current` → `cgroup_mem_mb`
- `/proc/loadavg` → `load1`
- `/proc/pressure/{cpu,io}` → Linux PSI stall percentages

---

## 8. Comparable Metrics & Interactive WebXDC Scorecard

Every turnkey run automatically generates `summary.json`, `report.md`, `report.html`, and an offline interactive WebXDC app (`madbench-report.xdc` with custom SVG icon, **Scorecard** head-to-head winner table, **Latency** `p50`/`p95`/`p99` + Linear/Log charts, **Throughput** `msg/s` comparison bars, and **Telemetry & Hygiene** 1 Hz CPU/Load1 sparklines).

| Metric | Target A (Madmail) | Target B (Chatmail Relay) |
| --- | --- | --- |
| `01` Provision Latency (`p50` ms) & Rate (`acct/s`) | | |
| `02` Protocol E2E Latency (`p50` / `p95` ms) | | |
| `03` Sustained Online IDLE Users (`idle-scale`, `500` conns) | | |
| `04a` / `04b` Concurrent E2E Stress (`10w` / `30w` `msg/s`) | | |
| `04d` Single-Sender Burst (`4w`, 15s: `msg/s` & rate-limit tag) | | |
| `05` Realistic Chat Open-Loop E2E `p50` / `p95` & Delivery Ratio | | |
| `06a` / `06b` Fan-In Send (`msg/s`), Raw IMAP Fetch (`msg/s`), Leaked (`0`) | | |
| `07` Ramp-Load Peak RPS & Saturation Latency | | |
| `[G1]`–`[G4]` Group Media Skew, Cascade Drain, Max `RCPT TO` | | |
| `08` Soak Stability & Peak CPU%, `cpu_steal%` (`< 1.0%`), Load1 | | |
| Section 11 Hygiene: RSS (MB), Disk Delta (MB), Orphan Files (`0`), Open FDs, Critical Errors (`0`) | | |

---

## 9. Post-Run Hygiene, Integrity & Leak Audit Checklist

Executed automatically by `madbench` (`src/deployer/hygiene.py`) before and after every turnkey run:

- [ ] **Message Accounting:** `delivered == expected` (`0` lost, `0` send errors).
- [ ] **Disk & Blob Delta:** Baseline vs post-run `du -sb` of mail/state dirs (`disk_delta_mb`).
- [ ] **SQLite / WAL Size:** Tracks `.db`/`.sqlite`/`-wal`/`-shm` bytes before vs after load.
- [ ] **Memory & FD Leaks:** Compares mail service `VmRSS` (`rss_delta_mb`) and `/proc/<pid>/fd` count (`fd_delta`).
- [ ] **Error Log Audit:** Scans `journalctl -p err` for `panic`, `OOM`, `out of memory`, and `deadlock`.

---

## 10. Running with `madbench`

### Turnkey 2-Command Flow

```bash
# 1. One-time init (creates data/{bin,logs,keys}, .env, SSH keypair, state.json, builds data/bin/relay-ping)
python3 madbench.py init

# 2. Run the entire 4-stage strictly-sequential plan (provision -> VLAN -> deploy -> telemetry -> stages 0-3 -> hygiene -> report -> teardown)
python3 madbench.py scenario suite start
```

### Useful Options & Debugging Commands

```bash
# Run a single scenario end-to-end under Mobile WAN profile
python3 madbench.py scenario realistic-chat start --profile wan

# Test a custom local Madmail binary without tearing down servers after
python3 madbench.py scenario suite start --target madmail --madmail-binary /path/to/madmail --keep-servers

# Hot-swap Madmail binary in-place and re-run without reprovisioning
python3 madbench.py update-madmail --binary /path/to/madmail-optimized
python3 madbench.py scenario suite start --target madmail --skip-provision

# Manual inspection / cleanup
python3 madbench.py ssh madmail
python3 madbench.py status --live
python3 madbench.py teardown
```

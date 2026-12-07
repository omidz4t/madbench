# `relay-ping`

Lightweight, standalone Go CLI for benchmarking **Chatmail Relay** and **Madmail** over real TLS SMTP (`:465`/`:587`) and IMAP (`:993`) using RFC 3156 Curve25519 OpenPGP/MIME messages, persistent IMAP `IDLE` workers, open-loop Poisson scheduling, and Cloud VLAN multi-IP source binding.

---

## Features

- **Real Protocol Wire:** Authenticates over TLS SMTP/IMAP, encrypts RFC 5322 + RFC 3156 `multipart/encrypted` OpenPGP/MIME bodies with per-recipient Curve25519 keys, and receives messages via IMAP `IDLE` → `FETCH BODY.PEEK[]` → `STORE +FLAGS (\Deleted)` → `EXPUNGE`/`CLOSE`.
- **Multi-IP Cloud VLAN Binding:** Supports `-local-ip <ip>` (single-probe commands) and `-src-cidr <cidr>` (e.g. `10.100.128.0/17` for `idle-scale` and `chat-swarm`), assigning each simulated user a distinct source IP so ephemeral ports and per-IP rate limits never distort results.
- **Open-Loop Poisson Swarm (`chat-swarm`):** Fires messages on an exponential arrival clock (`Exp(λ)`) independent of in-flight latency to avoid coordinated omission, measuring per-class E2E latency (`p50`, `p95`, `p99`, `p99.9`, `max`) and group fan-out skew (`group_first_ms`, `group_last_ms`, `group_skew_ms`).
- **Zero External Runtime Dependencies:** Compiles to a single static binary (`CGO_ENABLED=0`).

---

## Build & Test

### Via `madbench` (Recommended)

```bash
# Builds static linux/amd64 binary to madbench/data/bin/relay-ping (and optionally runs Go tests)
python3 madbench.py init --test-relay-ping
# Or rebuild & upload to the provisioned sender VM:
python3 madbench.py build-relay-ping --test --upload-sender
```

### Direct Go Commands

```bash
cd madbench/tools/relay-ping

# Vet & run all unit + mock-relay integration tests with race detector
go vet ./...
go test -v -race ./...

# Build static Linux amd64 binary
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags "-s -w" -o ../../data/bin/relay-ping ./cmd/relay-ping
```

---

## Subcommands

| Command | Description |
| --- | --- |
| `provision` | Provision `N` temporary accounts via `POST https://<domain>/new` into a JSON pool |
| `ping` | 1:1 SMTP → IMAP `IDLE` → `FETCH` latency funnel probe (`smtp_submit_ms`, `delivery_to_idle_ms`, `imap_fetch_ms`, `total_e2e_ms`) |
| `send` | Send 1:1 or multi-recipient (`-group-size K`) encrypted OpenPGP/MIME messages |
| `inbox-count` | Query IMAP `INBOX` `EXISTS` / `UIDNEXT` count for an account in a pool |
| `imap-retrieve` | Fetch all `INBOX` messages (`BODY.PEEK[]`), optionally mark `\Deleted` and `CLOSE` |
| `idle-scale` | Ramp persistent TLS `:993` IMAP `IDLE` connections across stepped concurrency levels |
| `chat-swarm` | Open-loop Poisson chat swarm with persistent `IDLE` workers, multi-IP binding, and group fan-out modes |

---

## Usage Examples

### 1. Provision an Account Pool
```bash
relay-ping provision -domain mail.example.test -count 50 -rate 0 -out accounts.json
```

### 2. End-to-End 1:1 Latency Probe (`ping`)
```bash
relay-ping ping -domain mail.example.test -count 10 -interval-ms 500 -body-bytes 256
# With explicit Cloud VLAN source IP binding:
relay-ping ping -domain mail.example.test -count 10 -local-ip 10.100.128.10
```

### 3. Persistent TLS IMAP `IDLE` Concurrency Scaling (`idle-scale`)
```bash
relay-ping idle-scale \
  -domain mail.example.test \
  -steps 100,250,500 \
  -hold-sec 5 \
  -concurrency 64 \
  -src-cidr 10.100.128.0/17
```

### 4. Open-Loop Poisson Chat Swarm (`chat-swarm`)
```bash
# Realistic weighted mix (1:1 text + 1:1 media + group chat)
relay-ping chat-swarm \
  -domain mail.example.test \
  -mode realistic \
  -users 50 \
  -rate 10 \
  -duration 30s \
  -group-size 10 \
  -src-cidr 10.100.128.0/17 \
  -csv-out latencies.csv

# [G1] Group media fan-out storm (2 MB upload to 50-member group)
relay-ping chat-swarm \
  -domain mail.example.test \
  -mode group-media \
  -users 50 \
  -group-size 50 \
  -media-bytes 2097152 \
  -src-cidr 10.100.128.0/17

# [G2] Group reply/reaction cascade (12 simultaneous senders into 50-member group)
relay-ping chat-swarm \
  -domain mail.example.test \
  -mode group-cascade \
  -users 50 \
  -group-size 50 \
  -senders 12 \
  -src-cidr 10.100.128.0/17
```

### 5. Send, Check Inbox & Retrieve
```bash
relay-ping send -accounts accounts.json -count 5 -group-size 10 -body-bytes 1024
relay-ping inbox-count -accounts accounts.json -index 1
relay-ping imap-retrieve -accounts accounts.json -delete
```

---

## JSON Output Example (`chat-swarm`)

```json
{
  "test": "chat-swarm",
  "mode": "realistic",
  "domain": "mail.example.test",
  "users": 20,
  "target_rate_rps": 4,
  "achieved_rps": 6.77,
  "duration_sec": 15.06,
  "sent_messages": 57,
  "expected_deliveries": 102,
  "delivered_deliveries": 102,
  "send_errors": 0,
  "delivery_ratio": 1,
  "smtp_submit_ms": { "count": 57, "p50_ms": 7.55, "p95_ms": 14.0, "p99_ms": 15.6 },
  "total_e2e_ms":   { "count": 102, "p50_ms": 14.46, "p95_ms": 19.24, "p99_ms": 21.9 },
  "group_skew_ms":  { "count": 15, "p50_ms": 1.51, "p95_ms": 1.82, "max_ms": 2.82 }
}
```

---

## Package Layout

```text
madbench/tools/relay-ping/
├── cmd/relay-ping/
│   ├── main.go         # CLI router, provision, ping, send, inbox-count, imap-retrieve
│   ├── swarm.go        # CIDR multi-IP pool, idle-scale, open-loop Poisson chat-swarm
│   ├── main_test.go    # In-process mock SMTP + IMAP/IDLE server & end-to-end tests
│   └── swarm_test.go   # CIDR pool, idle-scale, and chat-swarm race-checked tests
└── internal/
    ├── chatmail/       # POST /new account provisioning & endpoint resolution
    ├── dclogin/        # dclogin: URI parser
    ├── mailtransport/  # TLS/STARTTLS/plain SMTP & IMAP dialers with LocalIP binding
    └── message/        # RFC 3156 Curve25519 OpenPGP/MIME 1:1 & group message builder
```

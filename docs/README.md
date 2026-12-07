# madbench Documentation

Welcome to the documentation for **madbench** — a pure-Python (zero third-party dependencies) CLI and Go load-generator suite for fair, strictly sequential benchmarking of **Madmail** vs **Chatmail Relay** on Linode Dedicated CPU plans over Cloud VLAN.

## Contents

- **[Benchmarking Plan](benchmarking-plan.md)** — Full methodology, hardware & Cloud VLAN topology, open-loop Poisson traffic model, Group Chat deep-dive (`[G1]`–`[G4]`), 4-stage sequential protocol, 1 Hz `/proc` + cgroup v2 + PSI telemetry, SLO scorecard, and post-run hygiene audit.
- **[CLI Command Reference](../cmd.txt)** — Complete 43-command CLI specification (tracked in [`cmd.yml`](../cmd.yml) via [`tools/cmdtrack.py`](../tools/cmdtrack.py)).
- **[`relay-ping` Load Generator](../tools/relay-ping/README.md)** — Go protocol tool powering `provision`, `ping`, `send`, `inbox-count`, `imap-retrieve`, `idle-scale`, and `chat-swarm`.

## 2-Command Quickstart

```bash
# 1. Initialize data/{bin,logs,keys}, .env, SSH keypair, state.json, and build data/bin/relay-ping
python3 madbench.py init

# 2. Run the full 4-stage strictly-sequential benchmarking plan end-to-end
python3 madbench.py scenario suite start
```

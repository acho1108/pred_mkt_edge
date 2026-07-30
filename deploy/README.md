# Running pmq on a Linux server

The loop is a single long-lived Python process holding SQLite files on local
disk. That rules out serverless (Vercel, Lambda): the 120s cycle, the
background research collector thread, and the on-disk `pmq.db` all need a
persistent host. Any small VPS works — **1 vCPU / 1 GB RAM / 10 GB disk** is
ample. Ubuntu 24.04 LTS assumed below.

Nothing here arms live trading. `config.json` ships `"mode": "paper"`, and
live additionally requires an acknowledgement env var — see the main README.

## 1. System packages

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip git tzdata
```

`tzdata` is not optional: `weather_lag` and `pm_weather_lag` resolve climate
days in local standard time via `zoneinfo`, which reads the system tz
database. Without it those two strategies raise every cycle.

## 2. Service account and install directory

```bash
sudo useradd --system --home /opt/pmq --shell /usr/sbin/nologin pmq
sudo git clone https://github.com/acho1108/pred_mkt_edge.git /opt/pmq
sudo chown -R pmq:pmq /opt/pmq
```

Keep it in `/opt`, not a home directory — the unit file sets
`ProtectHome=true`, which would make a `/home/...` install unreadable.

## 3. Virtualenv

```bash
sudo -u pmq python3 -m venv /opt/pmq/.venv
sudo -u pmq /opt/pmq/.venv/bin/pip install -r /opt/pmq/requirements.txt
```

Python 3.10 or newer (union type syntax). Ubuntu 24.04 ships 3.12.

## 4. Carry over the existing paper track record

`pmq.db` is gitignored, so a fresh clone would self-initialize a new $10,000
bankroll and restart the equity curve. To continue the existing history
instead, copy it up **from the Windows machine**:

```bash
scp pmq.db user@your-server:/tmp/pmq.db
```

```bash
sudo mv /tmp/pmq.db /opt/pmq/pmq.db && sudo chown pmq:pmq /opt/pmq/pmq.db
```

Two cautions:

- **Stop the local loop first.** Copying a SQLite file mid-write yields a
  torn database. The loop holds `127.0.0.1:47831` while running — if
  `ss -ltn | grep 47831` is empty locally, it is stopped.
- **Then leave it stopped.** The singleton guard is per-machine, so a local
  loop and a server loop will both trade the same starting state and silently
  diverge into two unrelated track records. Pick one host.

`research.db` (collected order-book snapshots) can be copied the same way, or
left behind to start fresh — nothing reads it for trading decisions.

## 5. Install the service

```bash
sudo cp /opt/pmq/deploy/pmq.service /etc/systemd/system/pmq.service
sudo systemctl daemon-reload && sudo systemctl enable --now pmq
```

```bash
systemctl status pmq --no-pager && journalctl -u pmq -n 30 --no-pager
```

Expect most cycles to report `0 signals, 0 fills`. True arbs are scarce and
short-lived; that is correct behavior, not a broken deployment.

## 6. Reaching the dashboard

It binds `127.0.0.1` only, so it is not reachable from the internet. Tunnel
to it over SSH from your workstation:

```bash
ssh -L 8787:127.0.0.1:8787 user@your-server
```

Then open <http://127.0.0.1:8787> locally.

**Do not rebind it to `0.0.0.0`.** It is an unauthenticated, unencrypted view
of your positions and P&L, and on a public IP it would be world-readable.

## Operations

| Task | Command |
|---|---|
| Live log | `journalctl -u pmq -f` |
| Emergency halt (keeps process up) | `sudo -u pmq touch /opt/pmq/KILL` |
| Resume after halt | `sudo rm /opt/pmq/KILL` |
| Full stop | `sudo systemctl stop pmq` |
| Portfolio snapshot | `sudo -u pmq /opt/pmq/.venv/bin/python -m pmq status` |
| Update to latest | `sudo -u pmq git -C /opt/pmq pull && sudo systemctl restart pmq` |

The `KILL` file halts trading but leaves the loop running and logging, so
`Restart=always` does not fight it. The 3% daily-loss limit halts the same
way, resetting at UTC midnight.

Run `python -m pmq status` through the venv interpreter as the `pmq` user, not
system `python3` — a root-run invocation writes root-owned SQLite journal
files that the service then cannot clean up.

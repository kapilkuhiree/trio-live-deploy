# Lightsail Mumbai migration (E2E -> AWS)

**Why:** the E2E VM sits behind carrier NAT, so its *outbound* IP changed on every boot
(`116.204.174.167` -> `.178`). Kite whitelists the outbound IP, so orders died after every restart.
On Lightsail the public IPv4 is **attached to the instance for its whole life** — stop, start,
reboot, resize: the IP does not change. You whitelist it in Kite **once**.

Target: **AWS Lightsail, Asia Pacific (Mumbai) / ap-south-1, Linux/Unix, 1 GB plan ($7/mo)**.

---

## 1. Create the instance (console)

1. Sign in -> <https://lightsail.aws.amazon.com/ls/webapp/home/instances>
2. **Create instance**
3. **Region:** `Asia Pacific (Mumbai) · ap-south-1`  ← must be Mumbai (lowest latency to Kite/NSE)
4. **Pick a blueprint:** `OS Only` -> **Ubuntu 22.04 LTS**
5. **Choose plan:** **$7 USD** (1 GB RAM · 2 vCPU · 40 GB SSD · 2 TB transfer)
   - Do **not** take $5 (0.5 GB) — too tight for pandas + a live session.
6. **Instance name:** `trio-live`
7. **SSH key:** choose *Upload* or let AWS create one — keep the `.pem`, it replaces `trio_live`.
8. **Create instance** (~2 min)

## 2. Attach a static IP (this is the whole point)

1. Instance page -> **Networking** tab -> **Create static IP**
2. Name `trio-live-ip`, attach to `trio-live` -> **Create**
3. Note the IP. **Use this static IP for everything** (SSH and Kite whitelist).
   Lightsail static IPs are free while attached to a running instance.

## 3. Firewall

Instance -> **Networking** -> IPv4 Firewall: keep **SSH 22** only.
Delete **HTTP 80** and **HTTPS 443** — nothing here serves web traffic.

## 4. SSH in

```powershell
# Windows (PowerShell). Substitute your key path and the static IP.
ssh -i "C:\Users\Kapil Kuhire\.ssh\lightsail-trio.pem" ubuntu@<STATIC_IP>
```

## 5. Upload the bundle

From Windows, in the folder **containing** `TRIO_SERVER_READY`:

```powershell
tar -czf trio_bundle.tar.gz --exclude=.venv --exclude=__pycache__ --exclude=.git TRIO_SERVER_READY
scp -i "C:\Users\Kapil Kuhire\.ssh\lightsail-trio.pem" trio_bundle.tar.gz ubuntu@<STATIC_IP>:/tmp/
```

On the server:

```bash
sudo mkdir -p /opt/trio
sudo tar -xzf /tmp/trio_bundle.tar.gz -C /tmp
sudo rsync -a --exclude '.venv' --exclude '__pycache__' --exclude '.git' \
     /tmp/TRIO_SERVER_READY/ /opt/trio/
```

## 6. Bootstrap

```bash
sudo bash /opt/trio/deploy/bootstrap_lightsail.sh
```

Takes ~5-10 min (Python 3.11 + ~90 locked wheels). It prints python/pandas/numpy versions and
the **egress IP**. It installs the timer **preflight-only** (no `--live`).

## 7. Prove the IP is static (the acceptance test)

```bash
curl -4 -s https://api.ipify.org; echo      # e.g. 13.x.x.x
```
Lightsail console -> instance -> **Stop**, wait for *Stopped*, then **Start**, wait for *Running*.
Reconnect and run the same command. **The IP must be identical.**
It also must equal the static IP from step 2.

> If it changed, the static IP was not attached — fix that before touching Kite.

## 8. Secrets

```bash
sudo cp /opt/trio/.env.example /opt/trio/.env
sudo nano /opt/trio/.env            # ZERODHA_API_KEY / API_SECRET / ACCESS_TOKEN, TELEGRAM_*
sudo chown trio:trio /opt/trio/.env
sudo chmod 600 /opt/trio/.env
sudo sed -i 's|^TRIO_OPTIONS_ARCHIVE_PATH=.*|TRIO_OPTIONS_ARCHIVE_PATH=/opt/trio/output/options_archive.sqlite3|' /opt/trio/.env
```

## 9. Kite whitelist (once, forever)

Kite -> **Console -> API key -> Allowed IPs**: add the static IP, remove the dead E2E IPs.

## 10. Token + verification

```bash
# open on phone, log in, copy ONLY the request_token value from the address bar
# https://kite.zerodha.com/connect/login?api_key=0b0iy63n1q3yb0l&v=3
sudo -u trio bash -lc 'cd /opt/trio && echo "PASTE_TOKEN" | .venv/bin/python scripts/kite_token_refresh.py'

# 1) preflight (read-only)
sudo -u trio bash -lc 'cd /opt/trio && export TZ=Asia/Kolkata TRIO_MARKET_DATA_PROVIDER=zerodha TRADING_MODE=options_intraday && .venv/bin/python -u scripts/weekday_live.py --preflight --weekday-live '"$(TZ=Asia/Kolkata date +%F)"' --underlyings NIFTY'

# 2) full chain, no orders placed
sudo -u trio bash -lc 'cd /opt/trio && bash deploy/start_live_daily.sh --dry-run --once'
```

Expect `kite login : OK`, wallet floor, **NFO active**, account **flat**, then a scan that
prints the contract + ladder it *would* use.

## 11. Go live for the next session

```bash
sudo sed -i 's|run_daily.py --underlyings|run_daily.py --live --underlyings|' \
     /etc/systemd/system/trio-live.service
sudo grep ExecStart /etc/systemd/system/trio-live.service
sudo systemctl daemon-reload
sudo systemctl list-timers trio-live.timer --no-pager
```

## 12. Retire E2E

Only after step 10 passes **and** one live session completes: stop/delete the E2E instance.
Keep the reserved IP until then.

---

## Rollback / if something breaks

| Symptom | Fix |
|---|---|
| `ZoneInfoNotFoundError` | `sudo -u trio /opt/trio/.venv/bin/python -m pip install tzdata` |
| `kite login : FAILED` | token stale -> step 10; or IP missing from Allowed IPs |
| `hashed lock install failed` | check `python3.11 -V` is 3.11.x; re-run `bootstrap_lightsail.sh` |
| timer never fires | `systemctl status trio-live.timer`, `timedatectl` must read Asia/Kolkata |
| `apt` breaks entirely | `bootstrap_lightsail.sh` falls back to conda-forge; pypi/conda do not need apt |

## Cost

| Item | Monthly |
|---|---|
| Lightsail $7 bundle | $7 (~₹630) |
| Static IP (attached) | $0 |
| Snapshots (optional, 8 GB) | ~$0.40 |
| **Total** | **~₹630** vs E2E ~₹3,430 |

Disk billed even when stopped — but with a static IP there is no reason to stop it.

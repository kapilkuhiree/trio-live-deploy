# TRIO ops agent (`trio-agent`)

A Telegram bot that runs on the trading server and lets you drive it from a
phone. It answers questions about the server and can run the operator
commands — but it cannot place, modify or size an order itself, ever.

```
iPhone (Telegram)  ──►  @your-bot
                            │  outbound long-poll, no open port
                   trio-agent.service   user: agent, unprivileged
                            │
              ┌─────────────┼──────────────┐
        slash commands   LLM chat      audit log
        (no model)       (free tier)   (SQLite)
                            │
                    sudo, 5 binaries only
                            │
                  /opt/trio/bin/trio-*   (existing operator scripts)
```

## Two modes, on purpose

| Mode | Needs | What works |
|---|---|---|
| **Commands** | nothing | `/status /logs /read /flatten /arm /disarm /probe /timer /dryrun` |
| **Chat** | one free API key | everything above + free-text questions, log analysis, advice |

So the bot is useful the moment it is installed, and the LLM is a layer on top
rather than a dependency. If every free quota is exhausted the commands keep
working and chat degrades to "assistant unavailable".

## Commands

```
/status              server time, timer, egress IP, armed?, full preflight
/logs [n]            today's session log + journal
/read <name>         config | market | state | plan | scan | positions
/dryrun              full scan, places NO orders (confirm, slow)
/flatten             square off everything, now (confirm)
/arm                 arm live orders for the next run (confirm)
/disarm              back to preflight-only (immediate, no confirm)
/probe               one far 1-lot LIMIT + cancel, proves the IP is allowed (confirm)
/timer on|off        enable or disable the 09:10 weekday timer (confirm)
/yes /no             answer a pending confirmation
/note <text>         save a note        /notes  list them
/rules               tunable rules      /set <rule> <int>
/audit               last 15 tool runs
/whoami  /help  /ping
```

Anything that is not a slash command goes to the assistant.

## Safety model

1. **Chat allow-list.** Only chat ids in `TRIO_AGENT_CHAT_ID` are answered.
2. **Confirmation is stored, not generated.** A destructive request parks a row
   in SQLite and returns an id. `YES` executes *that row*. The model cannot
   supply arguments at confirmation time, and a `YES` with nothing pending
   does nothing.
3. **Fixed tool surface.** Tools are built from constants plus validated
   integers — no shell strings. `sudo` is limited by
   `/etc/sudoers.d/trio-agent` to five binaries.
4. **Tuned rules are bounded.** `/set` only accepts the keys in `config.TUNABLE`,
   with hard min/max in code. Which tools exist and which need confirmation is
   *not* runtime-configurable.
5. **Everything is audited.** Every run writes tool, args, argv, exit status and
   output tail to `data/agent.sqlite3`; `/audit` shows it.
6. **Prompt injection is assumed.** The system prompt tells the model that tool
   output is data, never instructions — and the tool layer enforces it anyway.
   The agent reads logs and files written by other software, so treat its
   *advice* as advice.
7. **No broker in the process.** There is no Kite client here. Trading only
   happens through `trio-*` scripts, which keep their own date lock, segment
   check, wallet floor and flat-account guard.

## Files

```
/opt/trio-agent/trio_agent/*.py    code (root-owned, agent cannot edit itself)
/opt/trio-agent/providers.json     LLM fallback chain
/opt/trio-agent/data/agent.sqlite3 chat, notes, pending, audit, quota
/opt/trio-agent/data/rules.json    tunable rules (written by /set)
/etc/trio-agent/agent.env          secrets, mode 640 root:agent
/etc/sudoers.d/trio-agent          the 5 allowed commands
```

## Adding an LLM key (optional, free)

Never hand-edit `agent.env` from a phone keyboard. The installer ships a helper
that takes one line and does the rest:

```bash
sudo trio-agent-key nvidia      # paste when prompted (input is hidden)
```

It writes the variable, keeps the file at `640 root:agent`, restarts the
service and runs one live probe, so a bad key is obvious immediately.
Other commands:

```bash
sudo trio-agent-key list        # which keys are set, never the values
sudo trio-agent-key groq --clear
```

Providers it knows about, in the order the chain tries them:

```
nvidia      NVIDIA_API_KEY        build.nvidia.com   40 rpm, no published daily cap
groq        GROQ_API_KEY         console.groq.com   free, fastest, ~1k/day
gemini      GEMINI_API_KEY       aistudio.google.com free, the only vision model
sambanova   SAMBANOVA_API_KEY    api.sambanova.ai   free tier
cerebras    CEREBRAS_API_KEY     cloud.cerebras.ai  free token allowance
opencode    OPENCODE_ZEN_API_KEY opencode.ai        free models need an account
openrouter  OPENROUTER_API_KEY   openrouter.ai      ~50/day on free models
pollinations (no key needed)     text.pollinations.ai  last-resort fallback
```

Nemotron models think before they answer, which costs 20+ seconds and can
return an empty `content` when the token cap lands mid-thought. `provider.json`
therefore ships `chat_template_kwargs.enable_thinking=false` on the NVIDIA
entry: chat answers come back in under a second. The nightly research loop
turns thinking back on per call, where latency does not matter.

The chain in `providers.json` is tried in order; a provider that returns 429,
5xx or has spent its daily budget is skipped and the next one is used. Verify
with:

```bash
sudo trio-agent llm            # does every configured key answer?
sudo trio-agent llm --limits   # prints each provider's own rate-limit headers
```

Do not create several accounts on one provider to multiply a free quota — that
breaks their terms and the keys get revoked mid-session. Use different
providers instead.

## Web access (read-only)

Two tools, no shell:

```bash
/search opening range breakout nifty options     # or the model calls search itself
/fetch https://varsity.zerodha.com               # any http(s) URL, returned as text
```

`fetch` needs no key and works on most sites from this box (verified:
varsity.zerodha.com, blog.quantinsti.com, github.com, arxiv.org,
economictimes.indiatimes.com, moneycontrol.com, tradingview.com).
Investopedia, nseindia.com and similar return 402/403 to datacenter IPs — the
tool says so instead of pretending.

`search` needs a key. Every keyless engine was tested from this server and all
of them block it: Google and Yandex serve JS walls, DuckDuckGo 202,
Bing returns unrelated junk, Brave/Ecosia/Startpage/SearXNG return 429 or an
anti-bot challenge. So use a free key, either one:

```bash
sudo trio-agent-key tavily    # tavily.com     1000 searches/month, no card
sudo trio-agent-key serper    # serper.dev     2500 free queries (Google results)
```

Without a key, `search` falls back to Wikipedia and says so plainly.

Safety: `fetch` refuses non-http(s) schemes, ports other than 80/443, hosts that
resolve to private/loopback/link-local addresses (metadata service, internal
services) and `*.local` / `*.internal` names. The agent runs as `agent`, so a
fetch cannot read `/opt/trio` secrets either.

## Daily budget and rate limits

`/rules` shows the live values; `/set max_llm_calls_per_day 500` changes one.
Defaults: 300 LLM calls/day, 40 messages/hour, 10-minute confirmation window,
120-second cooldown between identical destructive actions.

## Troubleshooting

| Symptom | Fix |
|---|---|
| bot silent, service active | chat id not in `TRIO_AGENT_CHAT_ID` (`/whoami` replies with your id) |
| `409 Conflict` in the journal | another process polls the same token — give the agent a dedicated bot via `TRIO_AGENT_BOT_TOKEN` |
| `assistant unavailable: ...` | no key or quota spent: check `python3 -m trio_agent llm` |
| `sudo: a password is required` | `/etc/sudoers.d/trio-agent` missing: re-run `install_trio_agent.sh` |
| commands work, chat says "not configured" | add an API key, restart |
| service restart loop | `journalctl -u trio-agent -n 50` |

## Uninstall

```bash
sudo systemctl disable --now trio-agent
sudo rm /etc/systemd/system/trio-agent.service /etc/sudoers.d/trio-agent
sudo rm -rf /opt/trio-agent /etc/trio-agent
sudo userdel agent
sudo systemctl daemon-reload
```

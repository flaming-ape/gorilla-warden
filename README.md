# Gorilla Warden

Spend and usage control for your AI agents.

> **Help:** Gorilla Warden is free, with community help through [GitHub issues](https://github.com/flaming-ape/gorilla-warden/issues). Paid team plans, when they come, include contracted support. To report a problem, use *Report a bug* on the dashboard or in the tray menu (you see the whole report first; Gorilla Warden never sends it by itself), or email [support@flamingape.ai](mailto:support@flamingape.ai). Security problems: see [SECURITY.md](SECURITY.md) (email, not a public issue).

> **What it can see:** Gorilla Warden works with agents running on the same computer it's installed on. It doesn't see AI used in a web browser or phone app (claude.ai, ChatGPT, Grok), agents on other computers or in the cloud, or programs that send requests directly to a provider without going through Gorilla Warden.

> **In development:** features we're still building, and what's planned next, are listed at [flamingape.ai](https://flamingape.ai). They aren't part of this version until its release notes say so.

> **API keys only, for now.** Gorilla Warden works with agents that use an API key from the provider. Programs signed in with a subscription (Claude Pro or Max, ChatGPT, a Google account): Function Awaiting Providers' Approval. Use an API key for now. *Why* is under *Requirements*.
>
> Advanced: builds made from the source can include subscription pass-through; where this README mentions subscription traffic, it applies only to those.

Your agents send their requests through Gorilla Warden, which passes them on to the provider and does four things:

1. **Limits:** a daily or hourly budget in dollars or tokens per agent and for the whole computer, and which models an agent may use. An agent stuck repeating itself is always stopped. Other limits either stop the agent or just warn you; agents you add in the dashboard start at *Stop*. Before each request, Gorilla Warden checks that the longest possible answer still fits in what's left, so a limit set to *Stop* is rarely passed (see *Known limits*).
2. **Shows what each agent uses:** every request, with its tokens, model and cost in dollars, per agent. You can download it as a spreadsheet (numbers only, never prompts or answers). Your keys are stored encrypted; an agent's own key is passed on, never stored.
3. **Trims waste:** removes clutter from tool output (color codes, progress bars, the same line repeated many times), and asks the provider for its lower price on text the agent keeps resending, like its instructions. Your agent's request is otherwise unchanged. The dashboard's **Savings** box shows what that saved.
4. **Fair share:** when several teams share one provider account, each gets a fair share of its speed limits, so one team can't crowd out the others.

**When Disarmed (Watch only),** Gorilla Warden still watches every agent and alerts you to problems, but takes no action to stop them.

Advanced: config-file names for all of this (on_limit, allowed_paths, [admission] max_wait_s, the X-GW-Warning header, the 429 after a long wait, how max_tokens is reserved) are in *Advanced: run the proxy alone (config file)* and docs/WHAT-IT-DOES.md.

## Requirements

**Gorilla Warden needs a command-line coding agent with an API key:** a program such as Claude Code, Codex CLI or Gemini CLI that you run from PowerShell, Command Prompt or a terminal, using your own API key from the provider (Anthropic, OpenAI, Google, xAI and others). The agents checked so far are listed under [Works with](#works-with).

**Why desktop apps can't be connected:** the ChatGPT and Claude desktop apps and similar apps, including versions with Codex or Claude Code built in, send their requests straight to their maker's servers. They have no setting that lets another program on your computer receive those requests first, so Gorilla Warden can't see, count or limit them. A command-line agent has that setting (the address it sends its requests to), and that's how Gorilla Warden connects to it.

**Why subscription logins aren't supported in the beta:** signing in with a plan such as Claude Pro or Max, ChatGPT, or a Google account means a third-party tool would pass on your login, and the providers' terms restrict that. So the beta works with API keys only. If an agent sends a subscription login, Gorilla Warden refuses the request and tells you to use an API key.

## Install

### Windows
1. Download `gorilla-warden-<version>-windows-x86_64-installer.exe` from the [latest release](https://github.com/flaming-ape/gorilla-warden/releases/latest).
2. Double-click it. If Windows shows a blue "Windows protected your PC" screen, click **More info**, check that the publisher is **Flaming Ape LLC**, then click **Run anyway**. (Windows shows this for new software until it has been downloaded often.)
3. Click **Yes** when Windows asks to allow changes, then **Next**, **I Agree**, **Install**, **Finish**.

Gorilla Warden now runs in the background and starts with Windows. Its icon is next to the clock. The setup page opens in your browser, where you choose your dashboard password.

### Mac
1. Download `gorilla-warden-<version>-macos-<arch>.pkg` from the latest release (`arm64` for Apple-chip Macs).
2. Double-click it. The package is signed by Flaming Ape LLC.
3. Go through the installer. When it asks for your Mac's password, enter it. Right after that, a window asks you to choose your dashboard password (twice, to check you typed it right). Then the dashboard opens.

Gorilla Warden now runs in the background and starts with your Mac. Its ape icon is in the menu bar. To choose the dashboard password later (for example if you closed that window), click the ape icon and choose **Set dashboard password**.

### Linux
1. Open a terminal.
2. Paste this line and press Enter. It downloads Gorilla Warden, checks it is the official release, and sets it to run in the background:
   ```
   curl -fsSL https://github.com/flaming-ape/gorilla-warden/releases/latest/download/install-linux.sh | sh
   ```
3. When it finishes, paste this line and press Enter. Your browser opens the page where you choose your dashboard password:
   ```
   gorilla-warden setup-link --open
   ```
   (If the terminal says it doesn't know `gorilla-warden`, use the full line the installer printed.)

To update later, run the line in step 2 again.

Advanced: Linux needs Ubuntu 22.04 / Debian 12 or newer (glibc 2.35), x86_64, and the `openssl` command (OpenSSL 3); the script checks `SHA256SUMS` against Flaming Ape's signature. See *Advanced: other ways to install* for the .deb, Docker and checking a download by hand.

## First start
1. Choose a dashboard password. It protects the dashboard and the API keys you save there.
2. **Add/Remove Provider:** paste your provider's API key and press **Save and test**. (The test asks the provider for its list of models; it uses no tokens.)
3. **Add/Remove AI Agent → Add an agent:** pick your program, the key, and a daily limit. *Stop the agent and warn me* is chosen for you; pick *Just warn me* if the agent should never be stopped.
4. The last step shows the lines that point your agent at Gorilla Warden, ready to copy. *Result* turns green when its first request arrives.

**Lost the setup page, or it asks for a setup code?**
- Windows: open **Gorilla Warden – First-time setup** from the Start menu and click **Yes**.
- Mac: click the ape icon in the menu bar and choose **Set dashboard password**.
- Linux: run `gorilla-warden setup-link --open` again.

**Forgot your password?** It can only be reset with this computer's administrator approval, so a program can't reset it and turn Gorilla Warden off.
- Windows: open **Gorilla Warden – Reset password** from the Start menu and click **Yes**.
- Mac: click the ape icon in the menu bar, choose **Set dashboard password**, and enter your Mac's password.
- Linux: in a terminal, paste the line below and press Enter (it asks for your computer password):
  ```
  sudo ~/.local/bin/gorilla-warden admin reset-password
  ```

Advanced: installed from the .deb, the Linux line is `sudo gorilla-warden admin reset-password`; on a Mac without the menu bar icon, `sudo /Library/GorillaWarden/app/gorilla-warden admin reset-password --type-password` in Terminal. A reset signs out every browser.

## What the dashboard shows
- **Usage export:** on the Usage tab, download a CSV with one line per request (time in UTC and on this computer's clock, agent, model, status, tokens, cost; no prompts or answers) for the last day, 30 or 90 days, or for one agent and/or a range of days. It's a usage export for spreadsheets, not an audit trail: old rows are deleted with the history (90 days by default), it has no record of setting changes, and an agent named in the address rather than by its token is whatever name the caller sent. Limits are per agent, team or company, not per person.
- **Live data flow** (Dashboard): each agent's row says what it's doing from the shape of its requests, never their content (*thinking*, *using tools* when a request carries tool results, *answering*, *several requests*, *queued* in orange, stopped in red, *idle*), after an optional **job name** you give it (agent *Settings*, e.g. "coding · using tools"). An API connection's card shows the fullest of the provider's own rate limits ("45% of tokens limit used · resets in 1h 47m"), or, once you set a **Monthly budget** on it (*Add/Remove Provider*), "$X left · runway ...": the budget less this month's spend of its agents through Gorilla Warden (an estimate from the price table; Gorilla Warden can't read your account's balance) and how long the rest lasts at the last 5 hours' rate. Above the flow: tiles (tokens, API spend, requests, the Warning/Caution summary, blocked, loops stopped, bloat removed); under it, the latest two refusals, warnings and queued requests. The Dashboard tab fits one screen; the charts (tokens and requests per minute, the last 24 hours' spend per hour, savings) and the spreadsheet download are on the **Usage** tab, the meters on **Limits**, the full list on **Limit events**. Each top tile and *Spent / Saved today* has a ↺ (on hover) that makes it count from then on ("since HH:MM"); display only: usage records, limits and the spend they count are never changed.
- Every saved provider key has a *Test connection* button (*Add/Remove Provider*). Adding an agent also fills in **Limits for all agents** where none is set (see *Limits* below).
- **Paid Tier Tools:** the last tab of the dashboard menu describes planned paid team features, one sub-tab each. They show a short summary and an *Interested?* link that opens only when you click it; the tab itself sends nothing anywhere.

## Uninstall

**To keep your settings** for a later reinstall: Windows: Settings → Apps → Installed apps → Gorilla Warden → Uninstall, and answer **No** when asked about your keys, limits and history. Mac and Linux: the same steps as below, without `--purge`, and skip the last step.

### Uninstall completely

This removes everything: the program, the background service, your settings, saved provider keys, usage history and logs. It can't be undone. Your agents go straight to their providers again, with no limits.

**Windows**
1. If other people use this PC: each of them signs in, clicks the Gorilla Warden icon next to the clock → **Disconnect all**, and then uses **Switch user** (not Sign out) so they stay signed in.
2. Open **Settings → Apps → Installed apps**. Next to **Gorilla Warden**, click **⋯ → Uninstall**, then **Uninstall** again.
3. Windows asks "Do you want to allow this app to make changes to your device?" Click **Yes**.
4. When asked **"Also delete my keys, limits and history?"**, click **Yes**. Click **Close** at the end.
5. Remove each user's leftover folder: click Start, type **PowerShell**, and choose **Run as administrator** (click **Yes**). Paste this line and press Enter. You should see: nothing printed.
   ```
   Remove-Item -Recurse -Force "C:\Users\*\AppData\Roaming\GorillaWarden"
   ```
6. Restart the PC.

**Mac**
1. Open **Terminal**: press Command and Space, type **Terminal**, press Enter.
2. Paste this line and press Enter. Type your Mac's password (nothing shows while you type) and press Enter. Then type **DELETE** and press Enter. You should see: "Gorilla Warden is removed."
   ```
   sudo /Library/GorillaWarden/app/uninstall.sh --purge
   ```
3. Remove each user's leftover folder: paste this line and press Enter (type your password again if asked). You should see: nothing printed.
   ```
   sudo sh -c 'rm -rf /Users/*/"Library/Application Support/GorillaWarden" /Users/*/Library/Logs/GorillaWarden.log'
   ```

**Linux**
1. Open a terminal.
2. Paste this line and press Enter. Type **DELETE** and press Enter when asked. Programs you connected are put back the way they were.
   ```
   curl -fsSL https://github.com/flaming-ape/gorilla-warden/releases/latest/download/install-linux.sh | sh -s -- --uninstall --purge
   ```
3. Remove the leftover folders: paste this line and press Enter. You should see: nothing printed.
   ```
   rm -rf ~/.local/share/gorilla-warden ~/.config/gorilla-warden
   ```
   If someone else on this computer also installed Gorilla Warden, they do steps 2 and 3 from their own login.

If you moved Gorilla Warden's data folder (with `XDG_DATA_HOME`): an uninstall for the whole computer (`--system`) doesn't put back the programs you connected, and step 3 doesn't remove that folder. So before step 2, click the Gorilla Warden icon → **Disconnect all**, and after step 3, delete the `gorilla-warden` folder inside the folder you moved it to.

Advanced: installed with `--system`: in step 2 use `| sudo sh -s -- --uninstall --system --purge`, and in step 3 `sudo sh -c 'rm -rf /home/*/.local/share/gorilla-warden'`. Installed from the .deb: as each user `gorilla-warden service uninstall --purge`, then `sudo apt purge gorilla-warden`, then step 3. Linux keeps Gorilla Warden's start-up and error lines in the system log until the system clears them (no prompts, answers or keys are in them).

Advanced (Windows): data in `%ProgramData%\GorillaWarden`; silent uninstall `uninstall.exe /S /PURGE`; a service you installed yourself with `--data-dir` is removed with `gorilla-warden service uninstall --purge` (as administrator) before uninstalling.

## Connect your agents

**Programs on this computer (easiest):**
1. Open the dashboard's **Add/Remove AI Agent** tab, *Programs on this computer* (on Windows also in the tray icon's menu).
2. Click **Connect** next to Claude Code, Codex CLI, Hermes Agent or Python apps.
3. Restart that program. Claude Code and Codex CLI pick up the change at their next start; for Python apps, restart the computer (or sign out and in). On Windows the tray offers to restart now (No is the default).

The dashboard shows **Waiting for your agents…** and a green check once each program's first request comes through (or says why it failed).

Only the address the program sends its requests to is changed, so its own sign-in or key keeps working. Each change is backed up first, a settings file Gorilla Warden can't read cleanly is never touched, and **Disconnect** (or **Disconnect all**, or uninstalling) takes out only what Gorilla Warden added: settings you changed since are left as you set them.

If Gorilla Warden isn't running, connected programs can't reach their provider: the tray icon turns grey and offers **Disconnect all** first.

Advanced: the files changed are `~/.claude/settings.json`, `~/.codex/config.toml`, `~/.hermes/config.yaml` (Hermes: Linux and macOS, dashboard only, when it uses its own OpenAI-compatible address such as a local Ollama: Gorilla Warden adds a connection to that address and sends Hermes's agent there) and user environment variables for Python apps using the Anthropic or OpenAI SDKs (macOS: a marked block in `~/.zshenv` and in bash's login file, read by programs started from a new Terminal window, not by apps started from Finder or the Dock). The program's address becomes its own agent address (`/a/default/<program>`); backups are in the data folder (`backups/`). The tray menu lists the same programs on Linux and macOS too. From a terminal: `gorilla-warden connect status | connect <program> | disconnect <program>|--all`.

**Any other program:** use **Add/Remove AI Agent → Add an agent**. Its last step shows the exact lines to paste for your program (Gemini CLI included), and a test request. For Grok Build, the section below shows the lines.

**Programs signed in with a subscription** (Claude Pro or Max, ChatGPT, a Google account): Function Awaiting Providers' Approval. Use an API key for now.

### Advanced: connecting by hand
Point the agent's base URL at Gorilla Warden. **Use 127.0.0.1, not localhost.** The path names the agent:
- Anthropic SDK / Claude Code: `http://127.0.0.1:8790/t/<tenant>/<team>/<agent>`
- OpenAI SDK: `http://127.0.0.1:8790/t/<tenant>/<team>/<agent>/v1`
- **OpenAI formats:** both are metered: Chat Completions and the Responses API (`/v1/responses`, used by Codex CLI and the OpenAI Agents SDK, and its compaction call `/v1/responses/compact`). Other calls are passed through; if the answer reports billed tokens (embeddings), they're counted too. For the Responses API, trimming, the response cache and routing are off (docs/WHAT-IT-DOES.md). Codex CLI: the dashboard's connect step shows the `~/.codex/config.toml` lines (a `model_providers` entry with `wire_api = "responses"`), checked with Codex CLI 0.160.0.
- **Gemini CLI** (Google's own format, API-key login only): a connection on the **Google Gemini (Gemini API, for Gemini CLI)** preset, then start Gemini CLI with `GEMINI_API_KEY=<the agent's gw- token>` and `GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:8790`; checked with Gemini CLI 0.66.0 against the test provider and with a real Google key (gemini-3.5-flash-lite). On a free-tier key a busy model can answer 503 "high demand" for hours (gemini-3.8-flash did on Nov 2); Gemini CLI then retries without saying so, so pick a less busy model (a flash-lite one) with `-m`.
- **Grok Build** (xAI; API key only, never its SuperGrok sign-in): a connection on the **xAI (Grok)** preset, then a model block in `~/.grok/config.toml` (`[model.warden]` with `model = "grok-4.3"`, `base_url = "http://127.0.0.1:8790/v1"`, `env_key = "GW_AGENT_TOKEN"`; under `[models]`, `default`, `session_summary` and `prompt_suggestion` set to `"warden"`, so its title and suggestion calls go through Warden too), and `GW_AGENT_TOKEN=<the agent's gw- token>`. Run `grok logout` first if you signed in to Grok Build: a stored sign-in wins over a key. Checked with Grok Build 1.0.70 against the test provider and with a real xAI key (grok-4.3).
- Optional: send a job id in the `X-GW-Job` header, for per-job caps and reports.

> **⚠ Subscription pass-through (builds made from the source only):** official release builds don't include it. Before turning it on in such a build, check your provider's terms. Some providers forbid using a subscription sign-in in third-party programs such as Gorilla Warden, and doing so can put your account at risk. Google-account (Gemini) sign-ins are always refused.

Advanced (builds made from the source only): the Claude Code docs support sending requests through a gateway with `ANTHROPIC_BASE_URL`; the subscription login stays in charge of usage limits. Gorilla Warden detects these requests as `subscription`. Tested with real Claude Code sessions (from 2026-09-30). Pass-through is off by default and is for Claude Code only: other tools sending a sign-in login are refused.

## Limits

**Helper agents and new names.** A program can start helper agents, or be copied under a new name, and an agent name Gorilla Warden doesn't know would otherwise have no limits. The dashboard's **Limits for all agents** (Limits tab) sets the limits each unknown name gets, and a total for all agents on this computer; adding an agent fills in whichever of them isn't set: the total at $50 per 24 hours (or the agent's own daily dollar limit, if higher), and for unknown names the new agent's own limits and what it does at them. A value you set is never changed; both show on the Limits tab to change. A new install sets the total when you choose the password, so a program connected from the tray is counted from the start; an install from before 0.6.4 gets it once, at its first start. The total and `[machine]` both apply (the lower one counts where both set one), and at the total each agent does what its own setting says: blocking agents stop, the others are warned.

## Works with
Agents and tools checked through Gorilla Warden, with the version checked and how. "Test provider" means Gorilla Warden's own stand-in for a provider (no real model, no cost).

| Agent or tool | Version | Checked how |
|---|---|---|
| Claude Code | 2.1.314 | Real Anthropic API key through Warden, Oct 31–Nov 7 (582 requests) |
| Codex CLI | 0.165.0 | Real program through Warden with a real OpenAI API key (Nov 9, gpt-6-luna and gpt-5.6-luna, Responses API, streamed): small coding jobs finished (a bug fixed and checked, a shell command, a new file), Warden's token counts equal Codex's own, a spend limit stopped the agent before going over, the loop stop ended a run repeating the same failing call, OpenAI's rate limits read. Codex's current models need its `codex-code-mode-host` program, which the npm package includes and the bare release binary doesn't. Also a local Ollama model (0.160.0, `harness/real_codex.py`) |
| Gemini CLI | 0.66.0 | Real binary through Warden, API-key login (`harness/real_gemini_cli.py`, test provider). With a real Google key (Nov 2, gemini-3.5-flash-lite, free tier, $0.0074): answer, a file-reading task, a refused model, the spend limit, Warden's token count equal to Gemini CLI's own (8,477); the loop stop on the test provider only |
| Hermes Agent | Oct 2026 checkout | Our own crew's daily work since Oct 1 on a local Ollama model; connect and disconnect (`harness/real_hermes.py`) |
| Ollama (OpenAI-compatible address) | local, qwen2.5:7b-instruct | `harness/real_ollama.py`, real local model |
| Aider | 0.86.2 | **Real OpenAI key through Warden, Nov 12** (gpt-5-nano, run as a separate locked-down user): three small jobs done (a bug fixed, a function added, a file created), Warden's token counts equal Aider's own, a request that alone could pass its spend limit refused before sending ($0), and a spend limit stopping the agent before going over ($0.00066 of $0.0015; Aider retries a refusal with growing waits, 9 refusals in about a minute, $0 each). Loop stop: not applicable (Aider sends no tool calls). Also: Real program through Warden: fixes a bug on a local Ollama model, streamed and logged; a Grok model priced through the xAI preset (`harness/real_aider.py`, test provider for xAI). Not yet with a real xAI key |
| Grok Build (xAI) | 1.0.70 | Real program through Warden's xAI preset with an API key (a model block in `~/.grok/config.toml`, see *Advanced: connecting by hand* above): answer, Grok price, Warden's token count against Grok Build's own, a refused model, a stuck run stopped by the loop stop (`harness/real_grok_build.py`, test provider). With a real xAI key (Nov 2, grok-4.3, $0.0099): answer, token counts, a file-reading task, a refused model and the spend limit; the loop stop on the test provider only |
| grok-cli (open-source) | 1.0.1 | **Real xAI key through Warden, Nov 12** (grok-4.3, run as a separate locked-down user, since its headless mode approves every tool, shell included): three small jobs done (a bug fixed, lines counted with a shell command, a file created), all requests answered, a request that alone could pass its spend limit refused before sending ($0), a spend limit stopping the agent before going over ($0.0113 of $0.015), and the loop stop ending a run that read the same file 6 times with the same result. Gorilla Warden removes xAI's retired Live Search setting, which xAI now refuses, so grok-cli works (grok-cli 0.0.34, its latest release, sends it on every request). Also: Real program through Warden's xAI preset: answer, Grok price, a stuck run stopped by the loop stop (`harness/real_grok_cli.py`, test provider). |
| Continue CLI (`cn`) | 1.5.47 | **Tested with local models** (not yet with a paid provider's key): through Warden to a local Ollama model (qwen2.5:7b-instruct, Nov 12, read-only mode: answer, usage logged, a file read; `harness/real_continue.py --ollama`). Also real program through Warden's OpenAI connection, read-only mode: answer, logged with usage and price, a stuck run stopped by the loop stop (`harness/real_continue.py`, test provider, Nov 3). With a `gpt-5*` or `o1`/`o3`-style model it uses the Responses API whatever address it's given; Warden meters that, but the test provider has no Responses API, so that path wasn't run with Continue. |
| Cline CLI | 3.0.74 | **Tested with local models** (not yet with a paid provider's key): through Warden to a local Ollama model (qwen2.5:7b-instruct, Nov 12, plan mode: answer, usage logged, a file read; `harness/real_cline.py --ollama`). Also real program through Warden's OpenAI-compatible address, plan mode: answer, logged with usage and price, a stuck run stopped by the loop stop (`harness/real_cline.py`, test provider, Nov 3). Cline warns at 3 identical tool calls in a row and ends the run itself at 5, before Warden's default of 6, so the check sets Warden's loop threshold to 4. |

Our tests send the Anthropic and OpenAI formats directly over HTTP, as the official SDKs do; the SDK packages themselves aren't part of the tests.

**Prepared, not yet run:** Gemini's OpenAI-compatible address has a preset with prices, but hasn't been run through Warden yet, so it isn't listed above.

**Not supported:** editors and apps that send requests from their maker's own service, or only with their own sign-in, rather than to an address you can set on this computer: as far as we know that includes Cursor, GitHub Copilot and Windsurf-style editors (not tested), and it includes chat apps in a browser or on a phone (claude.ai, ChatGPT, Gemini, Grok). Gorilla Warden only sees requests sent to it on this computer.

## What has been measured (no guarantees)
Savings and speed depend on your agents, models and prompts. These are the results of our own tests, each on the workload named; yours will differ. The dashboard's **Savings (est.)** box shows the estimate for your own traffic.

- **Cost, one real model:** Claude Sonnet 5.5, 32 tasks (coding, operations, triage, data extraction, research), 2 runs each, Sep 30, 2026: cost per run 36.9% lower through Gorilla Warden, and all 32 tasks passed both ways. Nearly all of it came from turning on prompt caching for agents that didn't ask for it; an agent that already uses prompt caching saves much less. Trimming saved about nothing on those tasks. Details in RESULTS.md.
- **Gorilla Warden's own time per request** (not the provider's): median 3.6 ms for Claude Code (2,028 requests) and 1.4 ms for Hermes (5,857 requests) on this project's own agents, Oct 1–18, 2026; with 1,000 simulated agents against a test provider, 3.8 ms more than a direct connection at the median and 8.3 ms at the 95th percentile (EVIDENCE.md, S01, latest run Nov 16, 2026).

Limits and pass-through are covered by unit tests against the fake provider.

## Known limits
The same list is in the app under **Settings → Known limits**.

- **Spend limits.** An agent set to *Stop* is stopped before a request that wouldn't fit in what's left of its limit. Gorilla Warden estimates each request before it sends it, counting the longest answer the agent asked for, and gives back what wasn't used. In our tests with English text and code, spend stayed under the limit. It can go over in three cases:
  - **A request that points to a document stored at the provider** (a file ID or a link) instead of including it. Gorilla Warden can't see the document's size before sending, so it lets only one such request through at a time until it has seen what the document costs: a limit can be passed by at most one document's cost (two on Linux and Mac, which run two copies of Warden's proxy). After the first answer it knows the size, and the limit holds.
  - **Text in languages written with many characters per word** (for example Chinese, Japanese or Korean) can be counted low before sending. Not measured yet.
  - **A provider or local server that ignores the answer length** the agent asked for.
- **"Warn only" limits never stop an agent.** They show a warning and let every request through.
- **New agent names get the Limits for all agents.** A program can start helper agents or run under a new name. Each new name gets the Limits for all agents (Limits tab). Gorilla Warden sets these for you: a $50-a-day total at setup, and when you add your first agent, new names get that agent's limits. If you clear the limits for new names, they have none of their own; only the total, if it is still set, applies.
- **The loop stop catches an agent repeating the same tool calls and getting the same results** (any result: an error, "pending" or nothing). One call is stopped at its 6th identical result. A cycle of 2 or 3 calls is stopped after 6 turns. A cycle of 4 to 6 calls is stopped after going round twice. It doesn't catch a cycle of 7 or more calls, or an agent trying different things that all fail. Spend limits are the backstop: set one on every agent.<br>
  An agent waiting on a status that never changes can be stopped too. If that's expected, release it (Active AI Agents → Release) or raise its loop number.<br>
  <small>Advanced: the number 6 can be changed in the settings file (loop_threshold), for all agents or one agent. Several tool calls in one turn count as one.</small>
- **Subscriptions: not supported yet.** Function awaiting providers' approval. API keys only.
- **When Disarmed (Watch only), Gorilla Warden watches and alerts, but doesn't stop, trim or change anything.**
- **Gorilla Warden only sees what is sent through it.** It doesn't see subscription sign-ins, desktop apps, AI in a browser or a phone app, agents on other computers, or programs that call a provider directly.
- **An agent running as you can take a program out of Gorilla Warden.** Connecting a program only changes where it sends its requests, in the program's own settings file. An agent can change that back and send requests straight to the provider. A dashboard password can't prevent this. It only works if the program has a real provider key or sign-in, so where you can, give agents a Gorilla Warden agent token instead of the real key.
- **On Windows, the protection relies on Windows asking before a program gets administrator rights.** If Windows is set to never ask, an agent running on an administrator account could change Gorilla Warden's settings or stop it. To keep Windows asking: Start menu → type **UAC** → **Change User Account Control settings** → any setting except **Never notify.**<br>
  <small>Advanced: this applies when User Account Control is off, or set to approve administrator rights without asking (ConsentPromptBehaviorAdmin = 0).</small>
- **Costs are estimates** from Gorilla Warden's price table, not the provider's bill. They can differ when a provider changes its prices before the table is updated, or bills something the table doesn't price yet.
- **Requests to xAI:** Gorilla Warden removes xAI's retired Live Search setting, which xAI now refuses, so grok-cli works. Nothing else in the request changes, and subscription traffic is never touched.
- **Updates restart Gorilla Warden.** It's down for a second or two (in our tests: under 1 on a Mac and on Linux, about 2 on Windows), or up to 10 seconds if an answer is still coming in. Agents' requests wait or fail during that time, and an answer still in progress is cut off.
- **A dashboard sign-in lasts 12 hours,** even if the browser or the computer restarts. On a shared computer, click **Sign out** when you're done.

## Advanced: other ways to install

**From the source** (Python 3.11 or newer): `.venv/bin/python -m gw.app` (the installed version runs as a background service). The dashboard is at http://127.0.0.1:8780; the first start opens it with a **one-time setup link** (`http://127.0.0.1:8780/#setup=...`), so only someone with the link can set the dashboard password. Other people using this computer can't see the link: on Linux and macOS the browser opens it through a private page in Gorilla Warden's data folder (with a snap or flatpak browser, such as Ubuntu's Firefox, a private folder in your Downloads), deleted once the password is set. Programs running under your own account can read the link until then, so set the password as soon as the page opens. Lost the link, or the setup page asks for a setup code? Run `gorilla-warden setup-link --open` as the user Gorilla Warden runs as. Each new link replaces the last; once the password is set it says so and stops. Change the password later on the Settings tab (*Theme and password*); forgotten: `sudo gorilla-warden admin reset-password` (it needs administrator approval and gives a new setup link).

**Windows installer, details:** approve the administrator prompt (Windows shows none when it is set to never ask, or when the installer is started from a program already running as administrator). It installs to Program Files and sets up the background service (starts at boot, restarts if it fails) and the tray icon. Installed silently, or the *Open the setup page* box unticked? Open *Gorilla Warden – First-time setup* from the Start menu. Installing a newer version over it upgrades in place, keeping the data folder the service uses.

**Mac package, details:** it installs the app to `/Library/GorillaWarden/app` (a folder only an administrator can change) and the `gorilla-warden` command, and runs Gorilla Warden as a system service in its own hidden account (`_gorillawarden`): it starts at boot, restarts if it fails, and programs running as you (your agents) can't open its data, stop it or change its settings. The dashboard password is chosen in a window that only the system shows, right after the Installer's own password prompt (later: *Set dashboard password* in the menu bar, after your Mac's password), so no setup link exists for an agent to read. If you had an earlier per-user install, its agents, limits, keys and history are moved into the system service (each provider's address and the alert email are reset for safety; the dashboard says which). To remove it: `sudo /Library/GorillaWarden/app/uninstall.sh` (settings are kept; add `--purge` to delete them and the service's account). Before opening the package you can check it: in Terminal, `shasum -a 256 ~/Downloads/gorilla-warden-<ver>-macos-<arch>.pkg` must print the same value as the release's `SHA256SUMS` file. The package is signed by Flaming Ape LLC: in Terminal, `pkgutil --check-signature ~/Downloads/gorilla-warden-<ver>-macos-<arch>.pkg` shows Flaming Ape LLC. Tested on real Macs (a MacBook with macOS 26 and a Mac mini with macOS 27) as well as on GitHub's Mac computers.

**Linux one-line install, details** (no root, no Python needed; x86_64 for now): it downloads the app for your processor, checks that the release's list of files (`SHA256SUMS`) carries Flaming Ape's release signature (`SHA256SUMS.sig`, checked against the public keys written into the script; needs the `openssl` command, OpenSSL 3), refuses the app unless its SHA-256 matches that list, puts it in `~/.local/lib/gorilla-warden` (with `gorilla-warden` in `~/.local/bin`), and sets up your background service (starts at boot, restarts if it fails). Running the line again updates: the version before stays next to it for going back. It needs a Linux at least as new as Ubuntu 22.04 or Debian 12 (glibc 2.35), on x86_64. The script is short and commented: download it and read it first if you prefer. The signature check guards against changed release files, not against a changed script: when you run the line straight from the release, the script comes from the same place, so reading it first (or comparing it with the copy in the source) is the check for that.

**Checking a download by hand:** each release has a `SHA256SUMS` file. Compare it with `sha256sum <file>` (Linux), `shasum -a 256 <file>` (macOS) or `Get-FileHash <file>` in PowerShell (Windows). The Windows installer and the Mac package are also signed by Flaming Ape LLC; the Linux files are checked by these sums only.

**Linux .deb** (Debian, Ubuntu; no Python needed): `sudo apt install ./gorilla-warden_<ver>_amd64.deb`, then as your own user `gorilla-warden service install` (runs in the background, starts at boot, restarts if it fails; it waits until Gorilla Warden answers, or says why it doesn't), and as that same user `gorilla-warden setup-link --open` for the first-run setup. Upgrading the package restarts running services on the new version; `sudo apt remove gorilla-warden` stops them and puts the programs they connected back on their providers. apt never deletes your data or key: run `gorilla-warden service uninstall --purge` first if you want them gone.

**Docker:** `docker build -t gorilla-warden .` then
`docker run -d --name gorilla-warden --restart unless-stopped --stop-timeout 20 -p 127.0.0.1:8790:8790 -p 127.0.0.1:8780:8780 -v gw-data:/data -v gw-keys:/keys gorilla-warden`.
`--stop-timeout 20`: at a stop, requests in flight get 4 s to finish, then are cut and logged (about 8-10 s in all); Docker's default 10 s can kill Warden before their usage is written. Publish the ports on 127.0.0.1 as shown. The admin password is set through a one-time setup link printed in the container's log (`docker logs gorilla-warden`); for a new one, `docker exec gorilla-warden python -m gw.app setup-link --config /etc/gorilla-warden/gorilla-warden.toml`. The link uses the first name in `[ui] allowed_hosts` (127.0.0.1 in the shipped config). The master key goes to its own volume (`/keys`), or set `GW_MASTER_KEY`; keep it out of `/data` backups. If agents reach the proxy at another address, set `[server] public_url` (see `packaging/docker/gorilla-warden.toml`) so the dashboard shows them the right one. The dashboard answers only to an IP address, `localhost` or the machine's own name (protection against DNS rebinding); to open it under another name, list it in `[ui] allowed_hosts`. Use named volumes: a host folder must be writable by the container's user (uid 10001).

If Gorilla Warden is already running, a second start stops with "port … is already in use" instead of running twice. A `host` it can't listen on (a name that doesn't resolve, an address this computer no longer has) or a port below 1024 without administrator rights gets its own message naming the setting.

## Advanced: run the proxy alone (config file)
```
.venv/bin/python -m gw.proxy --config gw.toml        # listens on 127.0.0.1:8790
.venv/bin/python -m gw.report --db gw.db --config gw.toml --hours 24
```
The report covers the `--hours` up to now (this computer's clock); its "% of limit" lines are what the proxy counts now. Add `--harm` to see, per agent, whether Gorilla Warden got in the way: its own time per forwarded request (median and worst, without the provider's time or deliberate queue waits; for a streamed answer it adds up the relay of each event, done while the provider is still writing, so the agent's added wait is smaller), every queue wait, every refusal, and failed requests by cause (Warden, possibly Warden, provider/network).

Example `gw.toml`:
```toml
[server]
db = "gw.db"

[upstreams]
anthropic = "https://api.anthropic.com"
openai = "https://api.openai.com"
google = "https://generativelanguage.googleapis.com"
allow_nonlocal = true            # required to reach a real provider

[rules]                          # lossless bloat trimming + loop stop
cache_markers = true
trim = true
loop_detect = true

[agents."initech/*"]                 # defaults for all of the initech's agents
max_usd_per_day = 20.0           # last 24 h (rolling); API-billed dollars only (subscription use: token limits)
max_job_cost_usd = 3.0           # per job id; API-billed dollars only, like the others

[agents."initech/coder"]
allowed_models = ["claude-sonnet-5-5", "claude-haiku-4-5"]
max_tokens_per_hour = 3000000
on_limit = "block"               # this one is enforced; others only warn
# answer_cap = 4000              # off by default: the longest answer for a request that sets no max_tokens,
                                 # sent as its max_tokens (a longer answer is cut off at it); see below

[tenants."initech"]
max_usd_per_day = 50.0

[machine]                        # everything on this computer, every tenant (same four settings)
max_tokens_per_day = 100000000

[admission]                      # fair share (on by default)
max_wait_s = 120                 # longest a request waits for its team's share (SDKs wait 10 min)

[teams."initech/research"]           # optional: a bigger share for one team (default weight 1)
weight = 2
```

Every setting is listed in the config reference at the top of `gw/config.py`.

**A request that sets no `max_tokens` on a stop-mode limit.** Such a request may produce a long answer, so a limit
that stops reserves 32,768 answer tokens for it before sending (on an expensive model that can be more than a small
limit: on gpt-5.5-pro, $5.90). When a limit is too small for even one such request, the dashboard says so when you
save it, and the agent's card keeps showing it (the app also prints it at start for config entries with a model
list). Three ways out: have the agent set `max_tokens`; set the agent's **answer cap** (Settings, "Longest answer
when the agent doesn't set one", or `answer_cap`), which Warden sends to the provider as that request's
`max_tokens` and reserves instead (answers longer than the cap are cut off at it, so it is off by default; a
`max_tokens` the agent sets is never changed, and subscription traffic passes through unchanged); or raise the
limit. Where a model's own longest answer is known and below 32,768, Warden reserves that instead (OpenAI's older and chat-latest models, from OpenAI's model pages on 2026-11-05: gpt-4o 16,384, gpt-3.5-turbo 4,096 and so on; the list is `MAX_ANSWER_TOKENS` in gw/pricing.py).

## Advanced: where the encryption key is kept

Stored provider API keys are encrypted with a master key, which never lives in the data folder. The `[server] key_store` setting chooses where it goes:

| | Default (`auto`) | Why |
|---|---|---|
| **macOS** | Keychain | Always available to the service's own account |
| **Windows** | Credential Manager | Always available to the service's own account |
| **Linux** | Protected file `~/.config/gorilla-warden/master.key` (folder 0700, file 0600; a data folder other than the default gets its own `master-<id>.key` there) | See below |
| **Docker** | Protected file `/keys/master.key` in its own volume, or the `GW_MASTER_KEY` environment variable (from a secret) | A container has no OS secure store; `GW_MASTER_KEY` overrides any setting |

**Why Linux defaults to a file.** Linux's secure store (Secret Service, e.g. GNOME Keyring) is usually locked or absent for a background service that starts at boot, before anyone logs in. If the master key were only there, Gorilla Warden could start without being able to decrypt your stored API keys. The protected file is readable only by the account Gorilla Warden runs as. `key_store = "os"` opts in to Secret Service where it's reliably unlocked (e.g. a desktop that auto-logs in). If the keyring is locked or has no default keyring when Gorilla Warden starts, it stops at once and says so; it never waits for an unlock prompt, and the API keys saved with it are untouched (sign in to the desktop and start it again).

**Upgrading from 0.4.1 or earlier** moves the key file out of the data folder on the first start (copied, checked against the stored API keys, then deleted; the config's `key_path` is updated). The default data folder's key becomes `master.key` (or `master-<id>.key` if another install of the same user already has a different `master.key`, which is left alone); any other data folder's key becomes `master-<id>.key`. The config file says which file is in use.

**Subscription sign-ins after an upgrade:** 0.4.1 and earlier passed sign-in (subscription) traffic on with no setting. Now: Function Awaiting Providers' Approval. Use an API key for now.

Advanced (builds made from the source only): pass-through is off unless `[subscriptions] enabled = true` (read the warning under [Connect your agents](#connect-your-agents) first). If the usage history shows subscription traffic in the last 30 days and the setting is off, start-up prints a note saying so.

**Moving to a secure store is safe:** an existing key file is copied into the store, read back and checked, and only then deleted. Back up the key separately from the data folder; the data folder alone can't decrypt anything. The dashboard's state (`/api/state`, `key_store`) shows which store the running copy uses; the installers' smoke tests check it on each OS. They run in the `release` workflow, by hand before each release, not on every change.

## Advanced: company networks (certificates, web proxy)

Gorilla Warden's connections to providers (and the connection test, the daily check and alert email) have their certificates checked by the operating system, the same way your browser does: Windows' own certificate store (which fetches a missing root certificate from Windows Update when a site needs one), the macOS Keychain, or the system's CA file on Linux. So if your company inspects HTTPS traffic and its root certificate is installed on the computer for the browser, Gorilla Warden accepts it too; nothing to configure. On Linux the CA file is read when Gorilla Warden starts, so restart it after adding a root certificate (Windows and macOS are asked on every new connection). If a provider's certificate is refused, the error says so in plain words and names the address. The startup output says which checker is in use (`Certificates: checked by the operating system`).

**A company web proxy:** if this computer can reach the internet only through a proxy, add it under `[server]` in the settings file, as `outbound_proxy = "http://<proxy name>:3128"` (the address and port your browser or IT uses), and restart Gorilla Warden. Provider requests, *Test connection* and the daily check then go through it; addresses on this computer (a local model server, the test stand-in) don't. The startup output shows it (`Outbound proxy: ...`). Gorilla Warden doesn't read `HTTPS_PROXY` or the Windows proxy setting, and can't sign in to a proxy that asks for a user name and password (the error says "it asks for a sign-in"); alert email doesn't use the proxy.

**A slow local model:** Gorilla Warden gives up on a request when the provider sends nothing for 10 minutes (the same wait the OpenAI and Anthropic tools use), and the agent gets an error saying so. If your agent waits longer on its own and your model can be that slow (for example a big model on a computer without a graphics card), add `provider_wait_s = 1800` (seconds) under `[server]` in the settings file and restart Gorilla Warden.

## Alerts

When an agent is stopped in a loop, has a request blocked, goes past a limit set to warn, reaches 80% of a limit set to stop (counting the requests still running, each at its longest possible answer), or sends exactly the same request 5 times within a minute and gets an answer each time (a warning only: nothing is stopped; a request that failed or was refused doesn't count, so an SDK retrying it doesn't either), or when Gorilla Warden itself has a problem (its request log can't be written, the shared limit checker is down), or when the daily check finds a new version, you get a short notice: on Windows from the tray icon, on Linux and macOS as a desktop notification from the background service, and optionally in your browser while a dashboard tab is open. A notice names the agent and what happened, never what it was working on, and repeats at most once per agent and kind every 10 minutes (loops) to an hour (warnings); desktop notifications (and the Windows tray's) stop at 20 an hour. Turn it off, or choose the kinds, on the Settings tab (*Alerts*). The same notices can also go by **email through your own mail server** (*Email alerts* on that card: server, port, STARTTLS or SSL, user, password, from, to; at most 12 an hour; *Send a test email*). Gorilla Warden sends email only to the server you enter, requires encryption unless that server is on the same computer, and keeps the password encrypted like your API keys.

**Caution light (the tray icon):** green while Gorilla Warden runs, grey when it doesn't. After an alert it blinks until you look: **yellow** for a limit set to warn that was passed, a limit set to stop that is at 80%, an agent with a dollar limit using a model that has no price (it counts as $0, so the dollar limit can't count it; once a day per agent and model), an agent repeating the same request, or a problem in Gorilla Warden itself; **red** when an agent was stopped (loop or blocked request). Opening the alert or the dashboard, or *Acknowledge* in its menu, turns it green again; the alert stays on the dashboard. While the fleet view's Agent Alert System lists WARNING or CAUTION entries not yet acknowledged (also ones whose condition is over), the light stays red or yellow until they're acknowledged there (or with *Acknowledge* in the tray's menu); a click on the light then shows the Agent Alert System, also with 10 or fewer agents. On Windows and Linux a click on the lit icon opens the newest alert; on macOS (menu bar) a click shows the menu, whose first rows are then *Acknowledge* and *Open the alert*. On Windows a click on an alert's notification opens it too, and a stop's notification stays on screen until dismissed. It starts at each login: on Windows from the installer, on Linux and macOS from `gorilla-warden service install`. Linux needs a desktop with a tray (KDE, Xfce, Ubuntu's desktop; plain GNOME has none, so there you get the notifications only). The light itself shows only the alert's kind and time; its notifications show the alert's short line, which for a spending limit names the amount spent and the limit. Neither shows prompts, answers or keys, and any program on this computer can read the light or acknowledge it.

**Fleet view and the Agent Alert System (many agents):** the per-agent view has room for 10 agents, one line each, and keeps the same size as agents are added; above 10 agents the dashboard's live data flow always shows the Agent Alert System instead (the **Active AI Agents** tab still lists every agent); with 10 or fewer, *View* switches between *Agents* (the default) and *Agent Alert System*. It opens with three lines, worst first: "1 – Agent stopped", "2 – Agents in caution", "25 – Agents running normally"; each opens the **Active AI Agents** list, sorted stopped, caution, normal, at that group. Its boxes sit in the flow's left column, Gorilla Warden in the middle and the providers on the right, with the glowing data flow's sparks running between them on one lane per box: a red **WARNING** box (an agent blocked by a limit or stopped in a loop), an amber **CAUTION** box (past a limit set to warn, at 80% of a limit set to stop, or 3+ provider errors in 10 minutes) and one green line, *Running normally and on budget* (their requests per minute, spend today and provider errors in the last hour). A box lists every entry since the last *Reset All*, acknowledged or not (when it happened, whether and when it was acknowledged, and whether the agent is still in that state now), and its number is how many rows that is; beside it, the agents in that state now. *Reset All* (after "Clear all warnings and cautions from the list? This doesn't change any agent.") clears every warning and caution from the list and its counts (display only). Every count on the page (the summary lines, the boxes, the Warning/Caution tile, the Gorilla Warden box, the provider cards and the Active AI Agents strip) comes from one reading per refresh, and a deleted agent is no longer counted as an agent (its past spend stays in the totals). Each entry is one line (name, short reason, time, *Acknowledge*), its full sentence on hover. An agent still stopped names what stopped it with the numbers ("Stopped: spend limit ($0.52 of $0.50 in the last 24 hours)", "Stopped: loop. The same tool call returned identical results 6 times."), there, on its line on Active AI Agents and in *Recall*, with a button: **Resume** for a limit (raise that limit; it stays raised; refused at or below what's already used in that window; none for a job limit, which stops only that job, or a limit set only in the config file) and **Release** for a loop stop (after a warning, the agent goes on and is stopped again after 6 more identical results). If the agent already ended its run, tell it to continue. Both show on Limit events. On the Usage tab, this view's tokens per minute are three small charts (WARNING, CAUTION, running normally), each on its own scale, and *Show as table* lists every agent, busiest first. Its Agent Alert System (AAS), inspired by aircraft crew alerting systems, keeps an entry listed until *Reset All*; *Acknowledge* (or *Acknowledge all*) marks it seen, and it stays listed also once its condition is over (then marked "cleared" with the time); *Recall* shows the entries acknowledged in the last 24 hours (the newest 50) back in their own boxes. A condition that comes back after it was acknowledged and had ended is a new entry. Entries are kept across restarts and show the same short line as the request log (the rule's reason), never prompts, answers or keys; *Delete all history now* removes them. Acknowledging is for this Gorilla Warden as a whole, not per person signed in.

## The daily check (updates and prices)

Once a day Gorilla Warden downloads one small file from GitHub listing new versions and current prices. It's the only call it makes on its own. **It only downloads:** it sends nothing about you, your computer or your agents.

Advanced: the dashboard process makes a plain `GET` to GitHub Releases with `User-Agent: gorilla-warden` and nothing else (no ID, no version, no usage, no prompts); the file is signed.

- **Nothing in the file is used unless its signature checks out** against the release key built into the program. A changed or unsigned file is ignored and the dashboard says why; an older copy can't replace a newer one; a price table older than the one built into your version is ignored. Each proxy checks the signature again before using the prices.
- **Your choice** (Settings tab, *Updates and prices*): *Tell me* (the default: nothing installs until you choose to update), *Automatic*, or *Don't check* (no download at all; you won't hear about fixes). The config file can set the default: `[updates] check = "notify" | "auto" | "off"`, and `url` for a mirror (https only).
- **Installing updates by itself (*Automatic*):** on Windows and the Linux one-line install, *Automatic* installs new versions by itself when your agents are quiet, and goes back to the previous version if the new one doesn't start. Agents may wait a few seconds during a switch (up to about a minute when it goes back). On macOS and the `.deb`, *Automatic* shows a notice for now, like *Tell me*.

  Advanced: Gorilla Warden downloads the new version's archive named in the signed file, refuses it unless its SHA-256 matches, unpacks it next to the current version and checks it starts. It waits for a quiet moment, before the download and again just before the switch: no request in flight for 120 s (looked at every 30 s), or after 6 hours of waiting each time if agents are busy around the clock. Then the version that's running switches the service over: it copies the database first (`backups/updates/` in the data folder, last 3 kept), restarts on the new version and waits up to 60 s for the proxy and dashboard to answer. If they don't, it goes back to the version before by itself and says so on the dashboard and as an alert; that version is never tried again. During the restart agents can't reach Gorilla Warden for a few seconds (measured 0.7-0.9 s on Linux, 1.6-1.9 s on Windows; macOS not measured); an answer still arriving gets up to about 8 s to finish, then is cut and logged, and the restart takes that much longer (`harness/update_downtime.py`). On Windows the switch runs as a one-time scheduled task that removes itself; a tray icon already running keeps its old code until the next sign-in.
- **The release keys are Flaming Ape's** (gw-1, and the spare gw-2), built into the program since 0.6.4; the private halves never go to GitHub or a build server: each release's file is signed by hand. Builds before 0.6.4 have no key and never make the call (the card says "Not in this build").

## Report a bug

*Report a bug* (top of the dashboard, and in the tray menu) makes a short report: your description, an optional reply email, the version, system and kind of install, the last update outcome, recent "needs attention" notices, the requests Gorilla Warden refused in the last 7 days with the reason for each, your settings (connections without their keys, agents and their limits; no tokens, passwords or mail settings), and recent problem lines from Gorilla Warden's own log (each can be unfolded to read in full). **You see the whole report and can edit or delete any line.** API keys, agent tokens, sign-in headers and long quoted text (possibly from a prompt) are removed automatically, and the report says how many items were removed. This computer's name and your user name (also in folder paths) are replaced too. The report does name your agents and your connections' addresses (well-known provider addresses and addresses on this computer in full; any other host as [custom host]), and holds your reply email if you give one. **Send report** works only after you tick the consent box, and it doesn't send anything itself: your mail program opens with the report addressed to support@flamingape.ai, and you press send there. A report too long for an email link is saved as a file for you to attach. **Save a copy** keeps the exact report for your records. After a part of Gorilla Warden crashed and was restarted, or an update was rolled back or couldn't be installed, the dashboard offers the same report once ("Something went wrong. Want to send us a report?"); nothing is sent unless you send it.

## License and trademarks

Gorilla Warden is licensed under the [Apache License, Version 2.0](LICENSE). Copyright 2026 Flaming Ape LLC; see [NOTICE](NOTICE).

"Gorilla Warden" and "Flaming Ape" are trademarks of Flaming Ape LLC. They are **not** licensed under the Apache License 2.0: the license covers the code, not the names or logos. A fork or redistribution needs its own name.

Gorilla Warden is open core. The core in this repository (everything outside `commercial/`) is Apache-2.0, fully functional and unlimited: no caps on agents or teams. Optional paid team features will live in `commercial/` under their own license.

## Support Gorilla Warden

Gorilla Warden is free. If it saves you money or trouble, you can support its work: [☕ buy us a coffee](https://buymeacoffee.com/flamingapellc).

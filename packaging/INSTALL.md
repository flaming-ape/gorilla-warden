# Installing Gorilla Warden

Gorilla Warden is spend and usage control for your AI agents. Your agents send their requests through it. It shows live usage per agent, trims bloat without changing what the model sees, warns or blocks when an agent passes its limits, and stops runaway loops.

Need help? Gorilla Warden is free, with community help through GitHub issues (https://github.com/flaming-ape/gorilla-warden/issues). Paid team plans, when they come, include contracted support. To report a problem, use **Report a bug** at the top of the dashboard, or email support@flamingape.ai.

Using a Mac? The Mac installer package (`gorilla-warden-<version>-macos-<arch>.pkg`, from the same release page) needs no Python and is the easier way:
1. Double-click the package and go through the installer.
2. When the installer asks for your Mac's password, enter it. Right after that, a window asks you to choose your dashboard password.
3. The dashboard opens. To choose or change the dashboard password later, click the ape icon in the menu bar and choose **Set dashboard password**.

This folder (the zip) is for running Gorilla Warden with your own Python, on Windows, macOS or Linux.

## You need
- **Python 3.11 or newer.** Windows and macOS: https://www.python.org/downloads/ (on Windows, tick "Add python.exe to PATH"). Linux: your package manager.
- An internet connection during installation.

## Install
1. Unzip this folder wherever you want Gorilla Warden to live.
2. Run the installer:
   - **Windows:** double-click `install.bat`.
   - **macOS / Linux:** open a terminal in the folder and run `./install.sh`.

   It downloads the parts Gorilla Warden needs and checks that each one is exactly the tested version. If a check fails, the install stops: download Gorilla Warden again rather than trying to get around it.

   Advanced: pinned versions from PyPI, each checked against the SHA-256 in `requirements.txt`; ready-made packages only, so no compiler is needed. On an Intel Mac, `cryptography` is 48.0.1 (the newest with an Intel build) instead of the tested 50.0.2.

## Start
1. Start Gorilla Warden:
   - **Windows:** double-click `start.bat`. Keep the window open while it runs.
   - **macOS / Linux:** in a terminal in this folder, type `./start.sh` and press Enter.
2. The dashboard opens in your browser on the first start. Choose a dashboard password there. It protects the dashboard and the API keys you save. (The first start opens a one-time setup link, so only you, not another program on this computer, can choose the password.)

**The page asks for a setup code, or you closed it?** In this folder, type `./start.sh setup-link --open` and press Enter (Windows: `start.bat setup-link --open` in a Command Prompt in this folder). Your browser opens a new setup page.

**Change the password later:** on the dashboard's **Settings** tab, open *Theme and password* and press **Password**.

**Forgot the password?** Resetting it needs this computer's administrator approval, so a program running as you (such as an agent) can't reset it and turn Gorilla Warden off. The reset signs out every browser and gives you a new setup link for choosing a new password.
1. Open a window for typing commands in this folder:
   - **macOS / Linux:** a terminal in this folder.
   - **Windows:** a Command Prompt opened as administrator: in the Start menu type `cmd`, right-click *Command Prompt*, choose *Run as administrator* and click **Yes**. Then type `cd`, a space, drag this folder into the window, and press Enter.
2. Type the reset line for your system (on the Advanced line below) and press Enter. On macOS and Linux it asks for your computer password.
3. Open the setup link it prints in your browser, and choose a new password.

Advanced, the reset line: macOS / Linux `sudo ./start.sh admin reset-password`; Windows `start.bat admin reset-password` in a Command Prompt opened as administrator.

## Set up
1. **Add/Remove AI Agent** tab, **Add an agent**: four steps: which program, which provider key (paste a new one or pick a saved one; stored encrypted on this computer), limits, then the exact settings to put into the agent and a check that its first request arrived. Saved keys can be tested or replaced on the **Add/Remove Provider** tab (before Add/Remove AI Agent), where you can also add a key first.
2. **Active AI Agents** tab: every agent with its status, usage and spend; open one to change its limits, disconnect it or give it a new token.
3. **Dashboard:** watch the live flow. The switch at the top disarms Gorilla Warden (*Disarmed · Watch only*: it keeps watching and counting but stops nothing) and arms it again (*Armed · Protection Enabled*).

## Where your data is
- Windows: `%APPDATA%\GorillaWarden`
- macOS: `~/Library/Application Support/GorillaWarden`
- Linux: `~/.local/share/gorilla-warden`

That folder holds the settings file (`gorilla-warden.toml`) and the usage database. Your stored API keys are in the database, encrypted with a master key that is kept **outside** the data folder:
- Windows: Credential Manager (Windows' own password store)
- macOS: Keychain
- Linux: `~/.config/gorilla-warden/master.key`

Without the master key, stored API keys can't be read, by you or anyone else. A backup of the data folder alone is safe to keep anywhere; to move to another computer you also need the key (or add your API keys again there).

## Stop and remove
- **Stop:** close the `start.bat` window (Windows), or press Ctrl+C in the terminal running `./start.sh`.
- **Remove:** stop it, then delete this folder. Your settings and usage history stay in the data folder above, so a later install picks them up; delete that folder too (and the master key: the Linux file above, or the "Gorilla Warden" entry in Credential Manager / Keychain) to remove everything.

## Other computers
By default only this computer can use Gorilla Warden. Agents on other computers can use it too, after a change in the settings file. Anyone on your network can then reach it, but they still need an agent token (or their own login) to get anything through. Traffic between computers is not encrypted, so only do this on a network you trust. The dashboard stays limited to this computer.

Advanced: set `host = "0.0.0.0"` under `[server]` in `gorilla-warden.toml` and restart; the dashboard stays on this computer unless you also change `[ui] host`.

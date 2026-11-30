# Security

## Reporting a security problem

Email **[support@flamingape.ai](mailto:support@flamingape.ai)** with "Security" in the subject line. Please **don't open a public GitHub issue** for a security problem, and don't post it anywhere public until it is fixed.

Helpful to include:
- the Gorilla Warden version (the first lines of a *Report a bug* report show it) and your operating system;
- what an attacker can do, and what they need first (for example: another user on the same computer, a web page open in your browser, network access to the proxy port);
- steps to reproduce it.

Never send a real API key, agent token or prompt text. A `fake-` key and a made-up prompt show the problem just as well. If the dashboard's *Report a bug* helps, you see the whole report before you send it, and keys and tokens are removed from it automatically.

## Supported versions

During the beta, fixes go into the latest release only, published on the repository's Releases page. Builds that have the daily check also show new versions on the dashboard, unless it is turned off; see [The daily check](README.md#the-daily-check-updates-and-prices).

## What Gorilla Warden protects, and what it doesn't

[audit/THREAT-MODEL.md](audit/THREAT-MODEL.md) lists what is protected (provider keys, spend and rate limits, agent traffic, availability, the dashboard), from whom, and what is out of scope, for example anyone who runs programs as the same OS user. A problem inside that list is a security problem. A way around something on the out-of-scope list is still worth telling us about, but it may be by design.

How keys are stored: [audit/KEYS.md](audit/KEYS.md). Every network connection Gorilla Warden makes: [audit/NETWORK.md](audit/NETWORK.md).

## Checking a download

- **Windows:** the installer and Gorilla Warden's programs are signed by **Flaming Ape LLC**.
- **macOS and Linux:** not code-signed. Each release has a `SHA256SUMS` file; check your download against it as [README](README.md#quick-start-app-with-dashboard) describes.

If a download doesn't match, don't run it, and tell us at the address above.

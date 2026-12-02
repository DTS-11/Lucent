<h1 align="center">
  <img src="./lucent/assets/images/bot-logo.png" width="180" height="180" alt="Lucent logo"><br>
  Lucent
</h1>

<p align="center"><strong>Your server, on autopilot.</strong></p>
<p align="center">Automate the boring parts of Discord with custom rules, welcome flows, and built-in anti-alt &amp; automod protection. Fast, reliable, and zero bloat.</p>

<p align="center">
  <img src="https://img.shields.io/badge/discord.py-2.7.1-blue?style=flat" alt="discord.py 2.7.1">
  <img src="https://img.shields.io/badge/Python-3.11%2B-green?style=flat&logo=python" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/uv-managed-purple?style=flat" alt="uv managed">
  <img src="https://github.com/DTS-11/Lucent/actions/workflows/ci.yml/badge.svg" alt="CI">
</p>

<p align="center">
  <a href="https://discord.gg/WhNVDTF">💬 Support</a> ·
  <a href="https://github.com/DTS-11/Lucent">⭐ Source code</a>
</p>

## • What is Lucent?

- 🛡️ A Discord bot for moderation, server protection, tickets, and staff tools.
- ⚙️ Automations built with **Trigger → Condition → Action** workflows.
- 💬 Daily commands are mention-first: `@Lucent <command> [arguments]`.
- ✨ Use `/help` to explore commands and `/setup` to configure Lucent in your server.

## • Features

- 🔨 **Moderation** — ban, kick, timeout, warn, message cleanup, role and channel tools.
- 🧾 **Case history** — review warnings and moderation actions with searchable case IDs.
- 🛡️ **Server protection** — Anti-Alt checks and configurable AutoMod modules.
- ⚡ **Workflows** — automate joins, schedules, safety alerts, moderation events, and tickets.
- 🎫 **Ticket tools** — persistent panels, private threads, transcripts, and staff tracking.
- 🎭 **Role menus** — let members assign roles through buttons and select menus.
- 📋 **Server logs** — choose which events Lucent records in your log channel.
- 🏷️ **Staff utilities** — tags and embed templates.
- 🖱️ **Quick actions** — moderate members and messages from Discord’s right-click menus.

## • Get started

1. Add Lucent to your server.
2. Run `/setup` and choose the features and channels you want to configure.
3. Use `@Lucent help` for commands, examples, and usage details.
4. Run `/view_setup` any time to review your server configuration.

### Command examples

```text
@Lucent ban @member spam
@Lucent timeout @member 1h repeated spam
@Lucent workflow list
```

## • Plans

| | 🆓 Free `$0` | 💠 Plus `$7/month` | 🚀 Pro `$15/month` |
|---|---|---|---|
| Stored tier | `0` | `1` | `2` |
| Active workflows | 5 | 25 | Unlimited |
| Actions per workflow | 2 | 5 | 20 (absolute schema cap) |
| Tags | 25 | 50 | 250 |
| Role menus | 3 | 15 | 100 |
| AutoMod modules | 1 | Unlimited | Unlimited |
| Warn thresholds | 1 | Unlimited | Unlimited |
| Core moderation, warnings/cases, free-supported protection | ✅ | ✅ | ✅ |
| Core tickets/logging | ✅ | ✅ | ✅ |
| `setup` / `view_setup`, `help`, mention commands, context menus | ✅ | ✅ | ✅ |
| Multiple AutoMod modules & bulk module manager | — | ✅ | ✅ |
| Plus AutoMod modules, per-channel overrides & module settings | — | ✅ | ✅ |
| Advanced workflow conditions/actions | — | ✅ | ✅ |
| Advanced role menu configuration & ticket transcripts | — | ✅ | ✅ |
| Unlimited warn thresholds, bulk warning clear & advanced logging | — | ✅ | ✅ |
| Tempban & role-action thresholds (`role_add`, `role_remove`) | — | — | ✅ |
| `join_rate` protection/lockdown config & warn decay | — | — | ✅ |
| Role menu selection limits & full workflow capabilities | — | — | ✅ |
| Insights/analytics (`@Lucent insights`) | — | — | ✅ |
| Highest configuration and workflow limits | — | — | ✅ |

### Tier-exclusive features

- **Plus & Pro:**
  - **AutoMod:** Enable multiple AutoMod modules simultaneously (Free is limited to 1 active module), use the bulk module manager (`@Lucent automod modules`), unlock Plus modules (`username_filter`, `default_avatar`, plus content-dependent `newline_spam`, `repeated_chars`, `scam_links`), configure per-channel overrides (`@Lucent automod override`), tweak module settings (`@Lucent automod settings`), and stack unlimited warn thresholds.
  - **Workflows & Automation:** Advanced workflow conditions and actions.
  - **Moderation, Tickets & Logging:** Advanced moderation tools (such as bulk warning clear), ticket transcripts, advanced role menu configuration, and advanced logging/protection settings.
- **Pro only:**
  - **Protection & AutoMod:** `join_rate` raid detection and auto-lockdown settings, warn decay (`@Lucent automod decay <days>`), and `tempban` / `role_add` / `role_remove` threshold actions.
  - **Moderation & Role Menus:** `@Lucent tempban` and role menu selection limits.
  - **Workflows & Analytics:** Full workflow capabilities, server insights/analytics (`@Lucent insights`), and reserved workflow execution history.

Workflow execution logs/history are not shipped yet; they are reserved for the Pro tier when implemented. Content-dependent scanners and workflow features are unavailable on every tier until Message Content Intent access exists; see below.

Use `@Lucent premium` to check the tier enabled for your server. Upgrade at [lucentbot.app/premium](https://lucentbot.app/premium).

Entitlements are database-driven from the subscription record; no Polar product IDs or webhook IDs are stored in code. In Polar, rename the paid products/prices to **Plus — $7/month** and **Pro — $15/month**. Keep the stored tier values `0`/`1`/`2`: the former Basic plan was tier `1` and maps directly to Plus (tier `1`) with no database migration. See [POLAR.md](POLAR.md) for the full billing-side checklist.

## • Message Content Intent

- ⛔ Lucent does not have Discord's privileged Message Content Intent.
- 🚫 Content-dependent AutoMod scanners (`banned_words`, `all_caps`, `invites`, `emoji_spam`, `zalgo_text`, `scam_links`, `newline_spam`, `repeated_chars`) are unavailable/future.
- 🚫 Content workflow features are unavailable/future: `message_create` text matching, `contains_text`/`contains_link`, `{content}` placeholders, and `send_embed.from_message`.
- ✅ Metadata-based modules still work: `message_spam`, `mass_mentions`, `username_filter`, `default_avatar`, and `join_rate`.
- ✅ Mention commands (`@Lucent ...`) and interactions work without the intent.

## • Run locally

- 🐍 Python 3.11+ and [uv](https://docs.astral.sh/uv/) are required.
- 🗄️ PostgreSQL is required for database-backed features.
- 📦 Install dependencies from the project directory:

  ```bash
  cd lucent
  uv sync --group dev
  ```

- 🔐 Copy `.env.example` to `.env` and add your bot token and database URL.
- ▶️ Start Lucent from `lucent/` with `uv run python __main__.py`.
- 🧑‍💻 See [CONTRIBUTING.md](./CONTRIBUTING.md) for development notes.
- 🛠️ The owner-only `jishaku` tooling is installed and loaded by default; set `ENABLE_JISHAKU=0` in `.env` to disable it.
- 🧪 Set `TEST_BOT` to a second bot token to run in test mode; that automatically uses `TEST_PG_URL` instead of `PG_URL`. With `TEST_BOT` unset, `TOKEN` and `PG_URL` are used.

## • License & Legal

- 📜 **Bot Source Code:** Source-available under the [Lucent Source-Available License](./LICENSE) (not OSI-certified open source). You may inspect, modify, and self-host Lucent for servers you own or control; operating a public or third-party hosted bot service is prohibited.
- 🖥️ **Web Dashboard (`lucentbot.app`):** Proprietary and closed-source.
- ⚖️ [Terms of Service](./TERMS_OF_SERVICE.md) · 🔒 [Privacy Policy](./PRIVACY_POLICY.md)

## • Links

- 💬 [Support server](https://discord.gg/WhNVDTF)
- 📚 [Source code](https://github.com/DTS-11/Lucent)
- 🤝 [Contributing](./CONTRIBUTING.md)

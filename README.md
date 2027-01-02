<h1 align="center">
  <img src="./lucent/assets/images/lucent-ghost-v2-1024.png" width="180" height="180" alt="Lucent logo"><br>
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

| Feature / Quota | 🆓 Free (`$0`) | 💠 Plus (`$7/month`) | 🚀 Pro (`$15/month`) |
|---|---|---|---|
| Stored tier | `0` | `1` | `2` |
| Active workflows | 5 | 25 | Unlimited |
| Actions per workflow | 2 | 5 | 20 (schema cap) |
| Tags | 25 | 50 | 250 |
| Role menus | 3 | 15 | 100 |
| AutoMod active modules | 1 | Unlimited | Unlimited |
| AutoMod warn thresholds | 1 (`timeout`, `kick`, `ban`) | Unlimited (`timeout`, `kick`, `ban`) | Unlimited (+ `tempban`, `role_add`, `role_remove`) |
| Core moderation, warnings/cases & Anti-Alt | ✅ | ✅ | ✅ |
| Core tickets & core logs (`antialt`, `automod`, `guild`, `joins`, `member`, `mod`, `roles`) | ✅ | ✅ | ✅ |
| `setup` / `view_setup`, `help`, mention commands & context menus | ✅ | ✅ | ✅ |
| Plus AutoMod modules (`newline_spam`, `repeated_chars`, `scam_links`, `username_filter`, `default_avatar`) | — | ✅ | ✅ |
| AutoMod module settings & per-channel overrides | — | ✅ | ✅ |
| Workflow advanced conditions (`has_permission`, `time_window`, `previous_result`, `regex` match) | — | ✅ | ✅ |
| Workflow advanced actions (`delete_message`, `notify_staff`, `wait`, `create_moderation_case`, `set_scheduled_task`, `timeout_member`, `open_ticket`) | — | ✅ | ✅ |
| Role menu customization (title, description, item labels, emojis, descriptions) | — | ✅ | ✅ |
| Advanced server logging (`all`, `integrations`, `invites`, `messages`, `voice`) | — | ✅ | ✅ |
| Bulk warning clear (`@Lucent warnings @member clear:true`) & ticket HTML transcripts | — | ✅ | ✅ |
| Workflow role actions (`add_role`, `remove_role`) & execution history (`@Lucent workflow history`) | — | — | ✅ |
| Role menu selection limits & role gates (`max_selections`, `required_role_id`) | — | — | ✅ |
| `join_rate` raid protection, `lockdown_minutes` & server-wide lockdown (`@Lucent lock server`) | — | — | ✅ |
| AutoMod warn decay (`@Lucent automod decay <days>`) | — | — | ✅ |
| Temporary bans via AutoMod warn thresholds & server insights (`@Lucent insights`) | — | — | ✅ |

### Tier-exclusive features

- **Free (`$0`):**
  - **Workflows:** Up to 5 active workflows (max 2 actions each) with core triggers, conditions, and messaging/logging actions (`send_message`, `send_embed`, `send_dm`, `log_channel`).
  - **AutoMod & Protection:** Anti-Alt screening (`antialt`), 1 active core AutoMod module (`banned_words`, `all_caps`, `message_spam`, `invites`, `mass_mentions`, `emoji_spam`, `zalgo_text`), and 1 warn threshold (`timeout`, `kick`, `ban`).
  - **Server Tools:** Up to 25 tags, 3 basic role menus (`single`/`multi`), core moderation, tickets, and core log events.
- **Plus (`$7/month`):**
  - **Workflows:** Up to 25 active workflows (max 5 actions each), regex matching on triggers/`contains_text`, advanced conditions (`has_permission`, `time_window`, `previous_result`), and advanced actions (`delete_message`, `notify_staff`, `wait`, `create_moderation_case`, `set_scheduled_task`, `timeout_member`, `open_ticket`).
  - **AutoMod:** Unlimited active modules, Plus modules (`username_filter`, `default_avatar`, `newline_spam`, `repeated_chars`, `scam_links`), bulk module manager (`@Lucent automod modules`), per-channel overrides (`@Lucent automod override`), module settings (`@Lucent automod settings`), and unlimited warn thresholds.
  - **Moderation, Role Menus, Tickets & Logging:** Up to 50 tags, 15 role menus with custom title/description/labels/emojis, bulk warning clear, ticket HTML transcripts, and advanced log modules (`all`, `integrations`, `invites`, `messages`, `voice`).
- **Pro (`$15/month`):**
  - **Workflows:** Unlimited active workflows (up to 20 actions each), role actions (`add_role`, `remove_role`), and workflow history (`@Lucent workflow history`).
  - **Protection & AutoMod:** `join_rate` raid detection & `lockdown_minutes`, server-wide lockdown (`@Lucent lock server`), warn decay (`@Lucent automod decay <days>`), and `tempban` / `role_add` / `role_remove` threshold actions.
  - **Moderation, Role Menus & Analytics:** Up to 250 tags, 100 role menus with `max_selections` & `required_role_id`, and server insights/analytics (`@Lucent insights`).

Workflow execution history (`@Lucent workflow history`) is available on Pro. Content-dependent AutoMod scanners and workflow features automatically activate only when Discord's privileged Message Content Intent is enabled for the bot token; see below.

Use `@Lucent premium` (mention-prefix command) to check the tier enabled for your server. Upgrade at [trylucentbot.vercel.app/pricing](https://trylucentbot.vercel.app/pricing) (configurable via `UPGRADE_URL`).

Entitlements are database-driven from the subscription record; no Polar product IDs or webhook IDs are stored in code in the bot. The companion dashboard exposes `/api/webhooks/polar` to verify Standard Webhooks signatures and sync subscription state transactionally. In Polar, name the paid products/prices **Plus — $7/month** and **Pro — $15/month**. Keep the stored tier values `0`/`1`/`2`: the former Basic plan was tier `1` and maps directly to Plus (tier `1`) with no database migration. See [POLAR.md](POLAR.md) for the full billing-side checklist.

## • Message Content Intent

- Lucent's runtime requests Discord's privileged Message Content Intent and checks at startup whether Discord granted it.
- **When enabled on the bot application:** content-dependent AutoMod scanners (`banned_words`, `all_caps`, `invites`, `emoji_spam`, `zalgo_text`, `scam_links`, `newline_spam`, `repeated_chars`) and content workflow features (`message_create`/`message_edit` text matching, `contains_text`/`contains_link`, `{content}` placeholders, and `send_embed.from_message`) run automatically.
- **When unavailable (e.g., unapproved/test apps):** those content-dependent features are automatically skipped at runtime rather than running with empty message bodies.
- Metadata-based modules always work without Message Content Intent: `message_spam`, `mass_mentions`, `username_filter`, `default_avatar`, and `join_rate`.
- Mention commands (`@Lucent ...`) and interactions always work without the intent.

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

# Privacy Policy

**Effective Date:** [EFFECTIVE DATE — COMPLETE MANUALLY]  
**Last Updated:** [LAST UPDATED DATE — COMPLETE MANUALLY]

This Privacy Policy explains how **[OPERATOR / LEGAL ENTITY NAME — COMPLETE MANUALLY]** ("Lucent", "we", "us", or "our") collects, processes, stores, and deletes information when you use the hosted **Lucent** Discord bot, the **Lucent** web dashboard (`lucentbot.app`), and related hosted services (the "Service").

> **Self-Hosted Instances:** Lucent's bot source code is source-available under [LICENSE](./LICENSE). If you interact with a self-hosted instance operated by someone else, that operator's own database and privacy practices apply, not this Policy.

---

## 1. Information We Collect and Process

Lucent is a deterministic Discord server management and automation tool (it does not use AI as a core feature). Depending on the features enabled in a Discord server, Lucent processes and stores the following categories of data:

### A. Server Configuration and Feature Data (Stored in PostgreSQL)
- **Server & Logging Config (`guild_config`):** Discord guild (server) ID, configured log channel ID, and enabled log module names.
- **Protection & AutoMod Config (`automation_config`, `wordlists`):** Guild ID, AutoMod/Anti-Alt/safety configuration JSON, and server-defined custom wordlists (with updater user ID).
- **Staff Utilities (`tags`, `embed_templates`):** Guild ID, tag names and content, embed template names and JSON data, creator user IDs, and tag usage counts.
- **Role Menus (`role_menus`, `role_menu_items`):** Guild ID, channel/message IDs, menu configuration, role IDs, labels, emojis, descriptions, and creator user ID.
- **Ticket Panels & Tickets (`ticket_panels`, `tickets`):** Guild ID, channel/message/thread IDs, support role ID, ticket creator and closer user IDs, ticket subject, status, and open/close timestamps.

### B. Moderation and Automation Records (Stored in PostgreSQL)
- **Moderation Cases (`moderation_cases`, `moderation_case_edits`):** Case UUID, guild ID, subject user ID, moderator user ID, editor user ID, action type (`warn`, `timeout`, `kick`, `ban`, `unban`, `autoban`, `automod`, `antialt`), source, reason, duration, status, metadata, and timestamps.
- **Workflows & Execution History (`workflow_definitions`, `workflow_runs`, `workflow_run_state`, `scheduled_tasks`, `workflow_dedupe`):** Guild ID, workflow definitions (triggers, conditions, actions), creator user ID, scheduled task payloads, deduplication message IDs, and workflow run logs (status, matched conditions, action results, errors, timestamps).

### C. User Preferences (Stored in PostgreSQL)
- **Timezone (`user_preferences`):** Discord user ID and optional user-configured timezone.

### D. Subscription and Billing Metadata (Stored in PostgreSQL)
- **Entitlements (`subscriptions`):** Guild ID, subscription owner user ID, Polar subscription ID, Polar customer ID, plan tier (`0` Free, `1` Plus, `2` Pro), subscription status, and billing period timestamps.
- Payment card and checkout details are processed directly by **Polar** (`lucentbot.app/premium`) and are not stored in Lucent's database.

### E. Transient Discord Event and Message Processing
- **Mention Commands & Content Features:** Lucent requests Discord's Message Content intent (`message_content=True`) to process `@Lucent` mention commands, content-based AutoMod/workflow rules, and server event logging.
- **Server Event Logging (`guild_logs`):** When server logging is enabled, events such as message edits/deletions (including message content where available in Discord's cache/event), bulk deletes, member joins/leaves/bans, role/channel/emoji/sticker/invite updates, voice state changes, and AutoMod actions are formatted and sent to the server's configured Discord log channel. General chat message content is **not** permanently archived in Lucent's database.
- **Ticket Transcripts:** When a ticket transcript is exported (via `chat-exporter`), messages in that ticket thread are compiled into an HTML transcript file and posted/delivered within Discord.

---

## 2. How We Use Information

We use the data described above solely to:

- Provide, configure, and execute Discord server management, moderation, protection, ticketing, logging, and workflow automation features;
- Enforce server subscription entitlements and tier quotas;
- Maintain operational reliability, prevent abuse, and troubleshoot errors; and
- Comply with applicable legal obligations and enforce our [Terms of Service](./TERMS_OF_SERVICE.md).

We do **not** sell your personal data, and we do **not** use Discord message content or server data to train AI models.

---

## 3. Third-Party Services and Sharing

We do not share your data with third parties except as necessary to operate the Service or as required by law:

- **Discord:** All bot interactions, messages, and log outputs occur through Discord's API and are subject to Discord's Privacy Policy.
- **Polar:** Handles paid subscription checkout and billing for `lucentbot.app/premium`.
- **Infrastructure Providers:** [HOSTING / DATABASE PROVIDER(S) — COMPLETE MANUALLY IF REQUIRED]
- **Legal Compliance:** We may disclose information if required to comply with valid legal process or protect the rights, safety, and security of users or the Service.

---

## 4. Data Retention

- **Configuration, Cases, Tags, Menus, and Tickets:** Retained while the server uses the Service or until deleted by server administrators or via a deletion request.
- **Workflow Execution History (`workflow_runs`):** Automatically pruned after a configurable retention period (default: **90 days**, controlled by `WORKFLOW_HISTORY_RETENTION_DAYS`).
- **Billing Records (`subscriptions`):** Retained as needed to manage active/expired entitlements and comply with financial or legal recordkeeping obligations.

---

## 5. Your Rights and Data Deletion

Depending on your jurisdiction, you may have rights to access, correct, or delete personal data associated with your Discord user ID or server.

- **Requesting Deletion or Access:** Contact us at **[CONTACT EMAIL — COMPLETE MANUALLY]** or open a support request in our Discord support server (<https://discord.gg/WhNVDTF>).
- **Verification:** We may ask you to verify ownership of the relevant Discord user ID or server before fulfilling a request.
- Note that Discord log messages or ticket transcripts already posted into a Discord server's channels are controlled by that server's administrators within Discord.

---

## 6. Children's Privacy

The Service is not intended for individuals under the minimum age required by Discord's Terms of Service or applicable local law. We do not knowingly collect data from children below that age.

---

## 7. Updates to This Policy

We may update this Privacy Policy from time to time. We will post the updated version here with a revised "Last Updated" date. Continued use of the Service after changes take effect indicates acceptance of the updated Policy.

---

## 8. Contact

- **Operator / Data Controller:** [OPERATOR / LEGAL ENTITY NAME — COMPLETE MANUALLY]
- **Email:** [CONTACT EMAIL — COMPLETE MANUALLY]
- **Address:** [BUSINESS / MAILING ADDRESS — COMPLETE MANUALLY IF REQUIRED]
- **Discord Support Server:** <https://discord.gg/WhNVDTF>

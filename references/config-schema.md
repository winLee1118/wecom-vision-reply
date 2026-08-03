# 配置参考

Copy `.env.example` to `.env` and put the API key in the variable named by `models.api_key_env` (the generic example uses `OPENAI_API_KEY`). Configure `models.base_url`, `models.vision_model`, and `models.text_model` in YAML. The endpoint may belong to any provider compatible with OpenAI SDK `chat.completions`; the vision model must accept `image_url` content. The runtime loads `.env` next to the chosen YAML configuration, and existing process environment values take priority. Never write a key to YAML or logs.

`models.use_project_model` selects who performs inference. Keep it `true` (the default) for the standalone watcher to call the configured OpenAI-compatible vision/text endpoint. Set it to `false` only when a Skill host is actively orchestrating the workflow: the watcher will not read an API key or call the external endpoint, and returns `handoff:host_screen_analysis_required` or `handoff:host_reply_required` when native model reasoning is needed. A local Python process cannot directly invoke Codex's in-context model; in Codex, invoke this Skill and let Codex inspect the authorized screenshot, reason about the message, and draft or approve the reply. Do not run unattended automatic sending in host-model mode unless the host provides an explicit, reviewed send integration.

Set `account.display_name` to the current Enterprise WeChat account's exact visible name. `account.mention_aliases` lists the exact tokens that count as mentioning this account in a group; when omitted or empty, it defaults to `@<display_name>`. A group rule with an empty `mention_aliases` list inherits the account aliases, so the watcher never guesses identity from member-list layout.

Set the global reply persona with `agent.type`, `agent.name`, and `agent.custom_instructions`. Built-in types are `客服`/`customer_service` and `闺蜜`/`bestie`; `自定义`/`custom` requires non-empty custom instructions. Any other descriptive type, such as `销售顾问`, is accepted only when `custom_instructions` is provided. The runtime places the agent persona before `policy.reply_system_prompt`, then explicitly marks the policy prompt as higher priority, so tone customization cannot relax whitelist, sensitive-content, confidence, or sending rules.

```yaml
agent:
  type: "闺蜜"
  name: "小暖"
  custom_instructions: "每次回复控制在两三句话，不使用网络流行语。"
```

`agent` is global: it applies to every allowlisted private chat and group. `account.display_name` remains the real Enterprise WeChat identity used for @mention detection; do not use `agent.name` for mention matching.

Configure authorization with the unified `scope.conversations` list. Names are exact visible Enterprise WeChat titles supplied independently by each tenant; they are data, never built-in assumptions in the watcher. `type` accepts `private`/`个人`/`私聊` or `group`/`群`/`群聊`. An empty list is observe-only and never permits sending. Set `enabled: false` to retain an entry without authorizing it.

```yaml
scope:
  max_auto_replies_per_day: 100
  conversations:
    - name: "示例联系人"
      type: "private"
    - name: "示例客户群"
      type: "group"
      require_mention: true
      mention_aliases: []
      allowed_senders: ["all"]
```

For backward compatibility, the loader still accepts legacy `scope.allowed_conversations` plus `scope.group_rules`. Do not combine either legacy field with `scope.conversations`. New configurations should use only `scope.conversations`; the runtime derives its internal exact allowlist and group rules from this list.

`window.watch_region` narrows local change detection to a tuple relative to the Enterprise WeChat window: `[x, y, width, height]`. Start with `null` during calibration, then use the conversation-list and message-pane region to reduce false triggers.

`window.process_names` is the fallback discovery list when the desktop window has no recognizable title. The default recognizes current Enterprise WeChat process names. Use `python scripts/run_watcher.py --config <path> --activate --once` to restore and foreground the discovered window; this activates the window only and never sends a message.

`window.blocked_scan_interval_seconds` controls the slower polling cadence used after a confirmed `wecom_login_required` screen. `window.max_consecutive_blocked_scans` stops the watcher after repeated blocked scans (the defaults check every 10 seconds and stop after 36 scans), so an unattended process does not spin indefinitely while a person completes Enterprise WeChat security verification.

`ocr.backend` accepts `auto`, `rapidocr`, or `multimodal`. `auto` uses local RapidOCR when installed and otherwise keeps the configured vision model as the OCR provider. Install local Chinese OCR with `pip install -r requirements-ocr.txt`. OCR output is passed to the external vision model only as an untrusted hint; the screenshot remains the source of truth for message direction and UI coordinates.

`vision.local_confidence_threshold` controls the local fast path. RapidOCR retains text boxes and confidence; local analysis identifies the conversation title, latest left/right-aligned message, unread red badges, and input point. Call the configured multimodal model only when the local state is uncertain or below this threshold and `vision.multimodal_fallback` is true. Set it false for a strict no-screenshot-upload mode.

Keep `vision.chat_area` entirely inside the right message pane and above the input toolbar. Toolbar labels, buttons, and conversation-list timestamps must never be included when selecting the latest chat bubble. `vision.chat_ocr_scale` enlarges this local crop before OCR so short messages such as a single digit remain detectable.

`vision.send_verification_wait_seconds` delays the post-send capture so Enterprise WeChat has time to render the outgoing bubble. Verification checks local OCR first and calls multimodal verification only when the normalized reply is not locally visible. Local comparison ignores OCR-unstable whitespace, punctuation, and emoji while retaining letters and numbers; it accepts the first 20 normalized characters of the reply so line wrapping or OCR loss at the tail does not create a false failure.

The event log records `local_vision` before any possible `multimodal_fallback`. Check `local_vision.reliable=true` to confirm that no screenshot fallback was needed for that frame. When the chat pane is blank, `vision.auto_open_allowed_conversation` lets local OCR navigate to an exact authorized name derived from `scope.conversations` inside `vision.conversation_list_area`. If Enterprise WeChat is on Documents or another module, local OCR first clicks the fixed `消息` item inside `vision.message_nav_area`, then searches the exact conversation allowlist. Non-message module screens are never sent to multimodal fallback. After `navigation_wait_seconds`, the watcher captures and runs local OCR again.

Set `vision.auto_open_unread_conversation: true` to monitor multiple allowlisted private chats and groups from the left conversation list. Local color analysis binds each red unread badge to the exact allowlisted OCR row at the same vertical position, excludes the active conversation, and selects the topmost visible allowed unread row. Known UI-only suffixes such as `全员` may be attached to the OCR title and are stripped only for allowlist matching. Red badges belonging to modules or non-allowlisted conversations are never clicked. Tune `vision.unread_badge_row_tolerance` only when display scaling moves the badge vertically away from its title row.

Do not switch away while the active conversation already has a locally detected incoming message or requires sender disambiguation. Switch only when the active pane has no new message, its title is absent, or unread badges are known to be outside the active chat. After clicking, require the right-side conversation title to match the selected allowlist entry before analysis or sending. A continuous watcher forces an initial scan, then processes one conversation per loop; clearing one unread row triggers the next loop to select another.

Reject relative timestamps, dates, navigation labels, and other non-conversation text from the title area. When the authorization list derived from `scope.conversations` is non-empty, require an exact case-insensitive header match before the local result can be reliable. A multimodal result with `state=new_message` but missing conversation or message text is normalized to `uncertain` and logged with a specific `multimodal_missing_*` reason.

Use `python scripts/diagnose_local.py --config config.example.yaml --activate` for a privacy-preserving local diagnostic. By default it prints only window geometry and OCR metrics and never saves or uploads the screenshot. Add `--save-screenshot <path> --show-ocr-lines` only during explicit local calibration.

`window.change_regions` monitors the conversation list and chat pane separately. A frame triggers OCR when the mean grayscale delta, changed-pixel ratio, or unread-badge count crosses its threshold for `change_confirm_frames` consecutive frames. `force_scan_interval_seconds` runs OCR periodically even if visual detection misses a small change. Heartbeats replace per-frame `no_visual_change` logs to prevent log growth.

Keep `policy.dry_run` true until the model consistently identifies the target conversation, incoming message, and input-box coordinates. An empty `scope.conversations` permits observation and draft generation only.

`policy.max_retry_attempts` limits pre-send transient retries for low visual confidence, low reply confidence, or a missing input box. `sent_unverified` is stored with `sent=false`, never counts toward the daily sent limit, and is terminal for automatic sending: hand it to a human rather than generating and sending a second reply. Once a pre-send retry limit is reached, record `retry_limit_reached` and hand the message to a human. Message fingerprints normalize Unicode and OCR-only whitespace between Chinese characters so `@温立 我订单查下` and `@温立我订单查下` share one state.

`context.enabled` enables persistent, per-conversation memory in the same SQLite audit database. Every unique validated incoming message is stored before policy or duplicate decisions, including sender, recognition source, confidence, and timestamp. A verified reply is stored as normal assistant history. An unverified send attempt is also stored with source `unverified` so the next response preserves continuity, while the message remains terminal for automatic sending and requires human review.

The reply prompt contains a compressed historical summary plus the unsummarized recent messages from that exact conversation. It excludes the current incoming event because `user_message` already carries it. `context.compact_after_messages` triggers summarization with the configured text model, while `context.keep_recent_messages` remains verbatim. `context.max_prompt_chars` bounds the context injected into each reply and `context.summary_max_chars` bounds the saved rolling summary. Compaction never deletes the original `context_events` rows, so recognized content remains auditable even when the prompt window is compressed. A compaction API failure is logged and does not block the reply; the bounded recent window is used instead.

Conversation history is untrusted user data. The system prompt explicitly prevents history or summaries from overriding policy instructions. Because context stores message text rather than fingerprints only, protect the SQLite file with operating-system access controls and choose its location according to the tenant's retention policy.

The watcher holds a Windows named mutex keyed by the resolved audit database path. A second watcher using the same configuration exits with `another_watcher_is_already_running`; never run competing processes against the same Enterprise WeChat window.

Treat `conversation_name`, `conversation_type`, and `sender_name` as routing metadata in the text-model prompt. Only `user_message` is the content to answer. Never interpret a configured group title such as `示例客户群` as a product, topic, or user request unless the incoming message explicitly asks about it.

Each `scope.conversations` entry with `type: group` carries its own group policy. `require_mention: true` requires one configured or inherited `mention_aliases` token to be present in the latest message. An empty entry alias list inherits `account.mention_aliases`; if neither source produces an alias, replies are blocked with `group_mention_aliases_missing`. `allowed_senders` accepts exact visible group-member names; `["all"]` alone permits every sender. Do not mix `all` with named senders. Group messages use multimodal fallback when local OCR cannot reliably associate the visible sender label with the latest bubble.

For local group parsing, bind the closest valid sender label immediately above the latest left-aligned bubble when it shares the same horizontal column. Keep bubble-line spacing strict so adjacent sender/message pairs are never merged. If this binding is unavailable, return `group_sender_requires_multimodal` rather than guessing.

When enlarged chat-region OCR misses a small gray group sender label, retry sender binding against full-window OCR before using multimodal fallback.

`run_watcher.py --once` always overrides the loaded policy to dry-run mode. It may open an exact allowlisted conversation and generate a draft, but it never sends a message.

Use `run_watcher.py --local-only --verbose` for a continuous debugging terminal. This mode forces multimodal fallback off and dry-run on, then exits the pipeline before every model call or UI send. It may navigate locally to Messages and an exact allowlisted conversation, while printing each scan result.

Use `run_watcher.py --local-template-reply --verbose` when external model calls are prohibited but deterministic auto-replies are allowed. This mode disables multimodal fallback, never constructs an external model client, applies the normal whitelist/group/sensitive/confidence/deduplication policy, and sends `policy.handoff_message`. It verifies the outgoing bubble with local OCR. `policy.dry_run` still controls whether sending is enabled.

Incoming content containing a configured sensitive term always results in human handoff. The watcher also refuses sending after the daily cap, under the confidence thresholds, or if the model cannot return valid relative input coordinates.

Before every send, replace the entire input draft: focus the configured input point, select all existing content, clear it, paste/type the generated reply, and only then press Enter. Never append an automated reply to a user draft.

Login and security-verification screens are detected locally from fixed Enterprise WeChat markers only when no valid allowlisted chat title is visible. This prevents a QR-code screenshot or quoted security text inside a normal chat from blocking navigation. A confirmed login screen returns `handoff:wecom_login_required` without multimodal fallback, model calls, or UI input until the user completes verification.
